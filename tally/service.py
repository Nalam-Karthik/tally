"""Use cases on top of the engine: ingest files, run reconciliation, and the break workflow.

Every mutation writes an audit row in the same transaction as the change it records.
"""

import hashlib
from collections import defaultdict
from datetime import UTC, date, datetime

from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from tally.config import settings
from tally.domain import Break, Channel, Direction, Item, Leg, Rule, Source
from tally.ingest.camt053 import parse_camt053
from tally.ingest.csvs import parse_ledger, parse_psp_report
from tally.matching.config import MatchConfig
from tally.matching.engine import reconcile
from tally.tables import AuditLog, BreakItem, BreakRow, ItemRow, MatchItem, MatchRow, Run, SourceFile

RUN_LOCK_KEY = 0x7A11  # pg advisory lock id: one reconciliation run at a time
PARSERS = {
    "bank": lambda data: [i for stmt in parse_camt053(data) for i in stmt.items],
    "psp": parse_psp_report,
    "ledger": parse_ledger,
}


class ConflictError(Exception):
    pass


class NotFoundError(Exception):
    pass


class ValidationError(Exception):
    pass


def _audit(session: Session, actor: str, action: str, entity: str, entity_id, detail: dict) -> None:
    session.add(AuditLog(actor=actor, action=action, entity=entity, entity_id=str(entity_id), detail=detail))


# --- ingestion -------------------------------------------------------------------------------


def ingest(session: Session, kind: str, filename: str, data: bytes, actor: str) -> dict:
    """Idempotent at two levels: the identical file is rejected by its hash, and rows are
    keyed by their natural id, so an overlapping re-sent statement only adds the new rows."""
    digest = hashlib.sha256(data).hexdigest()
    existing = session.scalar(select(SourceFile).where(SourceFile.sha256 == digest))
    if existing is not None:
        raise ConflictError(f"file already ingested as #{existing.id} ({existing.filename})")
    items = PARSERS[kind](data)
    seen: set[str] = set()
    repeated = sorted({i.id for i in items if i.id in seen or seen.add(i.id)})
    if repeated:
        raise ValidationError(f"ids repeated within the file: {repeated[:10]}")
    src = SourceFile(kind=kind, filename=filename[:255], sha256=digest, rows=len(items), new_rows=0)
    session.add(src)
    session.flush()
    new_rows = _copy_items(session, items, src.id)
    src.new_rows = new_rows
    _audit(session, actor, "ingest", "file", src.id, {"kind": kind, "rows": len(items), "new_rows": new_rows})
    return {"file_id": src.id, "rows": len(items), "new_rows": new_rows, "duplicates_skipped": len(items) - new_rows}


ITEM_COLUMNS = (
    "id",
    "source",
    "file_id",
    "amount",
    "fee",
    "currency",
    "direction",
    "value_date",
    "reference",
    "narration",
    "group_key",
    "channel",
)


def _copy_items(session: Session, items: list[Item], file_id: int) -> int:
    """COPY into a temp table, then one INSERT ... ON CONFLICT DO NOTHING. About 10x faster
    than multi-row INSERTs, and the conflict clause keeps row-level idempotency."""
    cols = ", ".join(ITEM_COLUMNS)
    session.execute(text("CREATE TEMP TABLE items_stage (LIKE items INCLUDING DEFAULTS) ON COMMIT DROP"))
    cursor = session.connection().connection.driver_connection.cursor()
    with cursor.copy(f"COPY items_stage ({cols}) FROM STDIN") as copy:
        for i in items:
            copy.write_row(
                (
                    i.id,
                    i.source.value,
                    file_id,
                    i.amount,
                    i.fee,
                    i.currency,
                    i.direction.value,
                    i.value_date,
                    i.reference,
                    i.narration,
                    i.group_key,
                    i.channel.value,
                )
            )
    inserted = session.execute(
        text(f"INSERT INTO items ({cols}) SELECT {cols} FROM items_stage ON CONFLICT (id) DO NOTHING RETURNING 1")
    )
    return len(inserted.all())


def _item(r: ItemRow) -> Item:
    return Item(
        r.id,
        Source(r.source),
        r.amount,
        r.currency,
        Direction(r.direction),
        r.value_date,
        r.reference,
        r.narration,
        r.group_key,
        Channel(r.channel),
        r.fee,
    )


# --- reconciliation run ---------------------------------------------------------------------


def fingerprint(kind: str, items) -> str:
    return hashlib.sha256((kind + "|" + "|".join(sorted(items))).encode()).hexdigest()


def _matched_legs(session: Session) -> dict[str, frozenset[Leg]]:
    legs: dict[str, set[Leg]] = defaultdict(set)
    for item_id, leg in session.execute(select(MatchItem.item_id, MatchItem.leg)):
        legs[item_id].add(Leg(leg))
    return {k: frozenset(v) for k, v in legs.items()}


def run_reconciliation(session: Session, as_of: date, actor: str) -> dict:
    session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": RUN_LOCK_KEY})
    run = Run(as_of=as_of)
    session.add(run)
    session.flush()

    matched = _matched_legs(session)
    items = [_item(r) for r in session.scalars(select(ItemRow))]
    cfg = MatchConfig(as_of=as_of, date_window_days=settings.date_window_days, mdr_bps=settings.mdr_bps)
    result = reconcile(items, cfg, matched)

    _insert_matches(session, run.id, result.matches)

    opened, cleared = _sync_breaks(session, run.id, result.breaks)
    stats = {
        "items": len(items),
        "new_matches": len(result.matches),
        "matches_by_rule": _count(m.rule.value for m in result.matches),
        "breaks_opened": opened,
        "breaks_auto_cleared": cleared,
        "pending": len(result.pending),
    }
    run.stats = stats
    run.finished_at = datetime.now(UTC)
    _audit(session, actor, "run", "run", run.id, stats)
    return {"run_id": run.id, **stats}


BATCH = 5_000


def _insert_matches(session: Session, run_id: int, matches) -> None:
    for start in range(0, len(matches), BATCH):
        chunk = matches[start : start + BATCH]
        ids = session.scalars(
            insert(MatchRow).returning(MatchRow.id, sort_by_parameter_order=True),
            [
                {
                    "run_id": run_id,
                    "leg": m.leg.value,
                    "rule": m.rule.value,
                    "score": m.score,
                    "explanation": m.explanation,
                }
                for m in chunk
            ],
        ).all()
        members = [
            {"match_id": mid, "item_id": i, "leg": m.leg.value, "side": side}
            for mid, m in zip(ids, chunk, strict=True)
            for side, side_ids in (("left", m.left), ("right", m.right))
            for i in side_ids
        ]
        session.execute(insert(MatchItem), members)


def _count(values) -> dict:
    out: dict[str, int] = defaultdict(int)
    for v in values:
        out[v] += 1
    return dict(out)


def _sync_breaks(session: Session, run_id: int, breaks: tuple[Break, ...]) -> tuple[int, int]:
    """The engine re-derives every break from scratch; this diff keeps the queue stable.
    New problems open a break, problems that vanished (a late bank entry finally matched)
    are auto-cleared, and anything a person already resolved is never re-raised."""
    current = {fingerprint(b.kind.value, b.items): b for b in breaks}
    known = dict(session.execute(select(BreakRow.fingerprint, BreakRow.status)).all())
    new = [(fp, b) for fp, b in current.items() if fp not in known]
    for start in range(0, len(new), BATCH):
        chunk = new[start : start + BATCH]
        ids = session.scalars(
            insert(BreakRow).returning(BreakRow.id, sort_by_parameter_order=True),
            [
                {
                    "run_id": run_id,
                    "kind": b.kind.value,
                    "fingerprint": fp,
                    "amount": b.amount,
                    "currency": b.currency,
                    "detail": b.detail,
                }
                for fp, b in chunk
            ],
        ).all()
        session.execute(
            insert(BreakItem),
            [{"break_id": bid, "item_id": i} for bid, (_, b) in zip(ids, chunk, strict=True) for i in b.items],
        )
    opened = len(new)
    stale = session.scalars(select(BreakRow).where(BreakRow.status == "open")).all()
    cleared = 0
    for row in stale:
        if row.fingerprint not in current:
            row.status, row.resolution = "resolved", "auto_cleared"
            row.resolved_at, row.resolved_by = datetime.now(UTC), "engine"
            cleared += 1
    return opened, cleared


# --- break workflow --------------------------------------------------------------------------


def _break(session: Session, break_id: int, lock: bool = True) -> BreakRow:
    stmt = select(BreakRow).where(BreakRow.id == break_id)
    row = session.scalar(stmt.with_for_update() if lock else stmt)
    if row is None:
        raise NotFoundError(f"break {break_id} not found")
    return row


def resolve_break(session: Session, break_id: int, resolution: str, actor: str, note: str) -> BreakRow:
    row = _break(session, break_id)
    if row.status != "open":
        raise ConflictError(f"break {break_id} is {row.status}")
    if resolution == "write_off" and row.amount > settings.write_off_approval_limit:
        row.status, row.requested_by, row.note = "pending_approval", actor, note
        _audit(session, actor, "request_write_off", "break", row.id, {"amount": row.amount, "note": note})
        return row
    row.status, row.resolution, row.note = "resolved", resolution, note
    row.resolved_at, row.resolved_by = datetime.now(UTC), actor
    _audit(session, actor, "resolve", "break", row.id, {"resolution": resolution, "note": note})
    return row


def approve_write_off(session: Session, break_id: int, actor: str) -> BreakRow:
    row = _break(session, break_id)
    if row.status != "pending_approval":
        raise ConflictError(f"break {break_id} is {row.status}, not pending approval")
    if actor == row.requested_by:
        raise ConflictError("maker-checker: the person who requested a write-off cannot approve it")
    row.status, row.resolution = "resolved", "write_off"
    row.resolved_at, row.resolved_by = datetime.now(UTC), actor
    _audit(session, actor, "approve_write_off", "break", row.id, {"requested_by": row.requested_by})
    return row


def manual_match(session: Session, leg: Leg, left: list[str], right: list[str], actor: str, note: str) -> int:
    if not left or not right:
        raise ValidationError("both sides need at least one item")
    rows = {r.id: r for r in session.scalars(select(ItemRow).where(ItemRow.id.in_(left + right)).with_for_update())}
    missing = sorted(set(left + right) - set(rows))
    if missing:
        raise NotFoundError(f"unknown items: {missing}")
    taken = session.scalars(
        select(MatchItem.item_id).where(MatchItem.item_id.in_(left + right), MatchItem.leg == leg.value)
    ).all()
    if taken:
        raise ConflictError(f"already matched on {leg.value}: {sorted(taken)}")
    if len({rows[i].currency for i in left + right}) != 1:
        raise ValidationError("items are in different currencies")
    net = leg is Leg.PSP_BANK  # a settlement credit equals payments minus gateway fees
    left_total = sum(rows[i].amount - (rows[i].fee if net else 0) for i in left)
    right_total = sum(rows[i].amount for i in right)
    if left_total != right_total:
        raise ValidationError(f"sides do not balance: {left_total} vs {right_total}")
    match = MatchRow(leg=leg.value, rule=Rule.MANUAL.value, score=1.0, explanation={"note": note}, created_by=actor)
    session.add(match)
    session.flush()
    session.execute(
        insert(MatchItem).values(
            [{"match_id": match.id, "item_id": i, "leg": leg.value, "side": "left"} for i in left]
            + [{"match_id": match.id, "item_id": i, "leg": leg.value, "side": "right"} for i in right]
        )
    )
    _close_breaks_for(session, left + right, actor, "manual_match")
    _audit(session, actor, "manual_match", "match", match.id, {"leg": leg.value, "left": left, "right": right})
    return match.id


def _close_breaks_for(session: Session, item_ids: list[str], actor: str, resolution: str) -> None:
    ids = select(BreakItem.break_id).where(BreakItem.item_id.in_(item_ids))
    for row in session.scalars(select(BreakRow).where(BreakRow.id.in_(ids), BreakRow.status != "resolved")):
        row.status, row.resolution = "resolved", resolution
        row.resolved_at, row.resolved_by = datetime.now(UTC), actor


def unmatch(session: Session, match_id: int, actor: str, reason: str) -> None:
    match = session.get(MatchRow, match_id, with_for_update=True)
    if match is None:
        raise NotFoundError(f"match {match_id} not found")
    members = session.execute(select(MatchItem.item_id, MatchItem.side).where(MatchItem.match_id == match_id)).all()
    session.execute(delete(MatchRow).where(MatchRow.id == match_id))
    _audit(
        session,
        actor,
        "unmatch",
        "match",
        match_id,
        {"reason": reason, "rule": match.rule, "leg": match.leg, "items": [list(m) for m in members]},
    )


def accept_suggestion(session: Session, break_id: int, actor: str) -> list[int]:
    row = _break(session, break_id)
    if row.kind != "needs_review" or row.status != "open":
        raise ConflictError("only open needs_review breaks carry suggestions")
    leg = Leg(row.detail["leg"])
    ids = [
        manual_match(session, leg, [left], [right], actor, f"accepted suggestion from break {break_id}")
        for left, right, _score in row.detail["suggested"]
    ]
    row.status, row.resolution = "resolved", "accepted_suggestion"
    row.resolved_at, row.resolved_by = datetime.now(UTC), actor
    return ids


def summary(session: Session, today: date) -> dict:
    total = session.scalar(select(func.count()).select_from(ItemRow))
    matched = session.scalar(select(func.count(func.distinct(MatchItem.item_id))))
    by_kind = session.execute(
        select(BreakRow.kind, BreakRow.status, func.count(), func.sum(BreakRow.amount)).group_by(
            BreakRow.kind, BreakRow.status
        )
    ).all()
    age = func.date_part("day", func.cast(today, BreakRow.opened_at.type) - BreakRow.opened_at)
    buckets = session.execute(
        select(
            func.count().filter(age <= 2),
            func.count().filter(age.between(3, 7)),
            func.count().filter(age.between(8, 30)),
            func.count().filter(age > 30),
        ).where(BreakRow.status != "resolved")
    ).one()
    return {
        "items": total,
        "items_matched": matched,
        "match_rate": round(matched / total, 4) if total else None,
        "breaks": [{"kind": k, "status": s, "count": c, "amount_minor": int(a or 0)} for k, s, c, a in by_kind],
        "open_aging_days": dict(zip(("0-2", "3-7", "8-30", "30+"), buckets, strict=True)),
    }
