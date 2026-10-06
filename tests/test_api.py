import threading
from datetime import date, timedelta

from tally.ingest.camt053_writer import Entry, write_camt053
from tally.synth import generate

H = {"X-Actor": "maker"}
D = date(2026, 9, 7)
LEDGER_HEADER = b"entry_id,reference,amount,currency,direction,value_date,channel,narration\n"


def upload(client, kind, data, name="f", actor="maker"):
    return client.post(f"/files/{kind}", files={"file": (name, data)}, headers={"X-Actor": actor})


def run(client, as_of="2026-10-30"):
    r = client.post("/runs", json={"as_of": as_of}, headers=H)
    assert r.status_code == 201, r.text
    return r.json()


def load_synthetic(client, **kw):
    ds = generate(**kw)
    for kind, data in (("ledger", ds.ledger_csv), ("psp", ds.psp_csv), ("bank", ds.camt053)):
        assert upload(client, kind, data).status_code == 201
    return ds


def test_full_month_reconciles_and_rerun_is_idempotent(client):
    ds = load_synthetic(client, n_orders=400, n_payouts=120, seed=3)
    first = run(client, ds.as_of.isoformat())
    assert first["new_matches"] > 400 and first["breaks_opened"] > 0
    second = run(client, ds.as_of.isoformat())
    assert (second["new_matches"], second["breaks_opened"], second["breaks_auto_cleared"]) == (0, 0, 0)
    summary = client.get("/summary").json()
    assert summary["match_rate"] > 0.9


def test_same_file_twice_is_rejected_and_overlapping_rows_are_skipped(client):
    data = LEDGER_HEADER + b"e1,PO1,100.00,INR,DBIT,2026-09-07,bank,Payout Acme\n"
    assert upload(client, "ledger", data).status_code == 201
    assert upload(client, "ledger", data).status_code == 409
    resent = upload(client, "ledger", data + b"e2,PO2,50.00,INR,DBIT,2026-09-07,bank,Payout Beta\n").json()
    assert (resent["rows"], resent["new_rows"], resent["duplicates_skipped"]) == (2, 1, 1)


def test_id_repeated_inside_one_file_is_rejected_not_silently_dropped(client):
    r = upload(
        client,
        "ledger",
        LEDGER_HEADER + b"e1,PO1,1.00,INR,DBIT,2026-09-07,bank,x\ne1,PO2,2.00,INR,DBIT,2026-09-07,bank,y\n",
    )
    assert r.status_code == 422 and "repeated" in r.json()["detail"]


def test_bad_file_is_rejected_whole_with_line_numbers(client):
    r = upload(client, "ledger", LEDGER_HEADER + b"e1,PO1,1.001,INR,DBIT,2026-09-07,bank,x\n")
    assert r.status_code == 422 and "line 2" in r.json()["detail"]
    assert client.get("/summary").json()["items"] == 0


def test_mutations_require_an_actor(client):
    r = client.post("/files/ledger", files={"file": ("f", LEDGER_HEADER)})
    assert r.status_code == 422


def test_late_bank_entry_auto_clears_the_break(client):
    upload(client, "ledger", LEDGER_HEADER + b"e1,PO1,100.00,INR,DBIT,2026-09-07,bank,Payout Acme\n")
    run(client, "2026-09-30")
    [brk] = client.get("/breaks").json()
    assert brk["kind"] == "missing_in_bank"
    late = write_camt053("S1", "IN12", "INR", [Entry("R1", 10000, "INR", "DBIT", D + timedelta(days=1), "PO1")])
    upload(client, "bank", late)
    second = run(client, "2026-09-30")
    assert (second["new_matches"], second["breaks_auto_cleared"]) == (1, 1)
    assert client.get("/breaks").json() == []
    assert client.get(f"/breaks/{brk['id']}").json()["resolution"] == "auto_cleared"


def big_break(client):
    upload(client, "ledger", LEDGER_HEADER + b"e1,PO1,50000.00,INR,DBIT,2026-09-07,bank,Payout Acme\n")
    run(client, "2026-09-30")
    return client.get("/breaks").json()[0]["id"]


def test_large_write_off_needs_a_second_person(client):
    bid = big_break(client)
    r = client.post(f"/breaks/{bid}/resolve", json={"resolution": "write_off", "note": "vendor confirmed"}, headers=H)
    assert r.json()["status"] == "pending_approval"
    assert client.post(f"/breaks/{bid}/approve", headers=H).status_code == 409  # maker cannot check
    r = client.post(f"/breaks/{bid}/approve", headers={"X-Actor": "checker"})
    assert (r.json()["status"], r.json()["resolved_by"]) == ("resolved", "checker")
    # A resolved break is not re-raised by the next run.
    assert run(client, "2026-09-30")["breaks_opened"] == 0
    actions = [a["action"] for a in client.get("/audit", params={"entity": "break"}).json()]
    assert actions == ["approve_write_off", "request_write_off"]


def test_manual_match_must_balance_and_can_be_undone(client):
    upload(
        client,
        "ledger",
        LEDGER_HEADER + b"e1,,100.00,INR,DBIT,2026-09-07,bank,Payout\ne2,,50.00,INR,DBIT,2026-09-07,bank,Payout\n",
    )
    upload(client, "bank", write_camt053("S", "IN12", "INR", [Entry("R1", 15000, "INR", "DBIT", D, None, "BULK")]))
    body = {"leg": "ledger_bank", "left": ["ledger:e1"], "right": ["IN12:R1"], "note": "split payment"}
    assert client.post("/matches", json=body, headers=H).status_code == 422
    body["left"] = ["ledger:e1", "ledger:e2"]
    match_id = client.post("/matches", json=body, headers=H).json()["match_id"]
    assert client.post("/matches", json=body, headers=H).status_code == 409  # never matched twice
    assert client.post(f"/matches/{match_id}/unmatch", json={"reason": "wrong vendor"}, headers=H).status_code == 200
    assert client.get(f"/matches/{match_id}").status_code == 404


def test_accepting_a_review_suggestion_creates_the_matches(client):
    upload(
        client,
        "ledger",
        LEDGER_HEADER + b"e1,,10000.00,INR,DBIT,2026-09-07,bank,Rent\ne2,,10000.00,INR,DBIT,2026-09-07,bank,Rent\n",
    )
    upload(
        client,
        "bank",
        write_camt053(
            "S",
            "IN12",
            "INR",
            [
                Entry("R1", 1000000, "INR", "DBIT", D, None, "BULK NEFT FILE"),
                Entry("R2", 1000000, "INR", "DBIT", D, None, "BULK NEFT FILE"),
            ],
        ),
    )
    run(client, "2026-09-30")
    [review] = client.get("/breaks", params={"kind": "needs_review"}).json()
    r = client.post(f"/breaks/{review['id']}/accept-suggestion", headers={"X-Actor": "ops"})
    assert len(r.json()["match_ids"]) == 2
    assert client.get("/breaks").json() == []


def test_concurrent_runs_never_double_match(client):
    load_synthetic(client, n_orders=300, n_payouts=100, seed=9)
    results, errors = [], []

    def go():
        try:
            results.append(run(client))
        except Exception as exc:  # surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=go) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    created = sorted(r["new_matches"] for r in results)
    assert created[:3] == [0, 0, 0] and created[3] > 0  # the advisory lock serialised them
