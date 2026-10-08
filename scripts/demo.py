"""End-to-end demo through the HTTP API: upload a synthetic month, reconcile, work the queue.

make up && make demo
"""

import json

from fastapi.testclient import TestClient
from sqlalchemy import text

from tally.api import app
from tally.db import engine
from tally.synth import generate

OPS, CHECKER = {"X-Actor": "ops.priya"}, {"X-Actor": "lead.arjun"}


def show(title: str, payload) -> None:
    print(f"\n== {title}\n{json.dumps(payload, indent=2, default=str)[:1500]}")


def main() -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE audit_log, break_items, breaks, match_items, matches, runs, items, "
                "source_files RESTART IDENTITY CASCADE"
            )
        )
    client = TestClient(app)
    ds = generate(n_orders=2000, n_payouts=600, seed=21)
    for kind, data, name in (
        ("ledger", ds.ledger_csv, "ledger_sep.csv"),
        ("psp", ds.psp_csv, "paygate_sep.csv"),
        ("bank", ds.camt053, "hdfc_sep.camt053.xml"),
    ):
        show(f"upload {name}", client.post(f"/files/{kind}", files={"file": (name, data)}, headers=OPS).json())
    show(
        "re-upload the same statement (rejected by hash)",
        client.post("/files/bank", files={"file": ("again.xml", ds.camt053)}, headers=OPS).json(),
    )
    show("reconciliation run", client.post("/runs", json={"as_of": ds.as_of.isoformat()}, headers=OPS).json())
    show("second run (idempotent)", client.post("/runs", json={"as_of": ds.as_of.isoformat()}, headers=OPS).json())
    show("summary", client.get("/summary").json())

    review = client.get("/breaks", params={"kind": "needs_review", "limit": 1}).json()
    if review:
        show("an ambiguous group the engine refused to guess", review[0])
        show("accept its suggestion", client.post(f"/breaks/{review[0]['id']}/accept-suggestion", headers=OPS).json())

    biggest = client.get("/breaks", params={"kind": "missing_in_bank", "limit": 1}).json()
    if biggest:
        bid = biggest[0]["id"]
        body = {"resolution": "write_off", "note": "beneficiary bank confirmed return; ticket FIN-1182"}
        show(
            "write-off request (over limit -> needs a checker)",
            client.post(f"/breaks/{bid}/resolve", json=body, headers=OPS).json(),
        )
        show("maker tries to approve own request", client.post(f"/breaks/{bid}/approve", headers=OPS).json())
        show("checker approves", client.post(f"/breaks/{bid}/approve", headers=CHECKER).json())
    show("audit trail (latest)", client.get("/audit", params={"limit": 5}).json())


if __name__ == "__main__":
    main()
