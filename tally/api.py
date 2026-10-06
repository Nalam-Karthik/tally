"""HTTP API. The acting user comes from the X-Actor header; in production that identity would
come from the SSO / API gateway, and this service would trust only that."""

from datetime import date
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from tally import service
from tally.config import settings
from tally.db import SessionLocal
from tally.domain import Leg
from tally.ingest.camt053 import StatementError
from tally.ingest.csvs import CsvError
from tally.money import MoneyError
from tally.tables import AuditLog, BreakItem, BreakRow, MatchItem, MatchRow, Run

app = FastAPI(title="tally", version="0.1.0", description="Payment reconciliation: ledger <-> gateway <-> bank")

Actor = Annotated[str, Header(alias="X-Actor", min_length=1, max_length=64, pattern=r"^[\w.@-]+$")]


def get_session():
    with SessionLocal() as session, session.begin():
        yield session


DB = Annotated[Session, Depends(get_session)]


def _translate(exc: Exception) -> HTTPException:
    if isinstance(exc, service.NotFoundError):
        return HTTPException(404, str(exc))
    if isinstance(exc, service.ConflictError):
        return HTTPException(409, str(exc))
    return HTTPException(422, str(exc))


DOMAIN_ERRORS = (
    service.NotFoundError,
    service.ConflictError,
    service.ValidationError,
    StatementError,
    CsvError,
    MoneyError,
)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/files/{kind}", status_code=201)
async def upload(kind: Literal["bank", "psp", "ledger"], file: UploadFile, actor: Actor, db: DB) -> dict:
    data = await file.read(settings.max_upload_bytes + 1)
    if len(data) > settings.max_upload_bytes:
        raise HTTPException(413, f"file larger than {settings.max_upload_bytes} bytes")
    try:
        return service.ingest(db, kind, file.filename or kind, data, actor)
    except DOMAIN_ERRORS as exc:
        raise _translate(exc) from exc


class RunRequest(BaseModel):
    as_of: date = Field(default_factory=date.today)


@app.post("/runs", status_code=201)
def run(body: RunRequest, actor: Actor, db: DB) -> dict:
    return service.run_reconciliation(db, body.as_of, actor)


@app.get("/runs/{run_id}")
def get_run(run_id: int, db: DB) -> dict:
    row = db.get(Run, run_id)
    if row is None:
        raise HTTPException(404, "run not found")
    return {
        "id": row.id,
        "as_of": row.as_of,
        "started_at": row.started_at,
        "finished_at": row.finished_at,
        "stats": row.stats,
    }


def _break_out(row: BreakRow, items: list[str] | None = None) -> dict:
    out = {
        "id": row.id,
        "kind": row.kind,
        "status": row.status,
        "amount_minor": row.amount,
        "currency": row.currency,
        "detail": row.detail,
        "opened_at": row.opened_at,
        "resolution": row.resolution,
        "resolved_by": row.resolved_by,
        "note": row.note,
    }
    if items is not None:
        out["items"] = items
    return out


@app.get("/breaks")
def list_breaks(
    db: DB,
    status: Literal["open", "pending_approval", "resolved"] | None = "open",
    kind: str | None = None,
    limit: int = Query(100, le=1000),
    offset: int = Query(0, ge=0),
) -> list[dict]:
    stmt = select(BreakRow).order_by(BreakRow.amount.desc(), BreakRow.id).limit(limit).offset(offset)
    if status:
        stmt = stmt.where(BreakRow.status == status)
    if kind:
        stmt = stmt.where(BreakRow.kind == kind)
    return [_break_out(r) for r in db.scalars(stmt)]


@app.get("/breaks/{break_id}")
def get_break(break_id: int, db: DB) -> dict:
    row = db.get(BreakRow, break_id)
    if row is None:
        raise HTTPException(404, "break not found")
    items = db.scalars(select(BreakItem.item_id).where(BreakItem.break_id == break_id)).all()
    return _break_out(row, list(items))


class Resolve(BaseModel):
    resolution: Literal["write_off", "timing_difference", "corrected_at_source", "not_a_break"]
    note: str = Field(min_length=3, max_length=2000)


@app.post("/breaks/{break_id}/resolve")
def resolve(break_id: int, body: Resolve, actor: Actor, db: DB) -> dict:
    try:
        return _break_out(service.resolve_break(db, break_id, body.resolution, actor, body.note))
    except DOMAIN_ERRORS as exc:
        raise _translate(exc) from exc


@app.post("/breaks/{break_id}/approve")
def approve(break_id: int, actor: Actor, db: DB) -> dict:
    try:
        return _break_out(service.approve_write_off(db, break_id, actor))
    except DOMAIN_ERRORS as exc:
        raise _translate(exc) from exc


@app.post("/breaks/{break_id}/accept-suggestion")
def accept(break_id: int, actor: Actor, db: DB) -> dict:
    try:
        return {"match_ids": service.accept_suggestion(db, break_id, actor)}
    except DOMAIN_ERRORS as exc:
        raise _translate(exc) from exc


class ManualMatch(BaseModel):
    leg: Leg
    left: list[str] = Field(min_length=1, max_length=500)
    right: list[str] = Field(min_length=1, max_length=500)
    note: str = Field(min_length=3, max_length=2000)


@app.post("/matches", status_code=201)
def create_match(body: ManualMatch, actor: Actor, db: DB) -> dict:
    try:
        return {"match_id": service.manual_match(db, body.leg, body.left, body.right, actor, body.note)}
    except DOMAIN_ERRORS as exc:
        raise _translate(exc) from exc


@app.get("/matches/{match_id}")
def get_match(match_id: int, db: DB) -> dict:
    row = db.get(MatchRow, match_id)
    if row is None:
        raise HTTPException(404, "match not found")
    members = db.execute(select(MatchItem.item_id, MatchItem.side).where(MatchItem.match_id == match_id)).all()
    return {
        "id": row.id,
        "leg": row.leg,
        "rule": row.rule,
        "score": row.score,
        "explanation": row.explanation,
        "created_by": row.created_by,
        "left": [i for i, s in members if s == "left"],
        "right": [i for i, s in members if s == "right"],
    }


class Unmatch(BaseModel):
    reason: str = Field(min_length=3, max_length=2000)


@app.post("/matches/{match_id}/unmatch")
def unmatch(match_id: int, body: Unmatch, actor: Actor, db: DB) -> dict:
    try:
        service.unmatch(db, match_id, actor, body.reason)
    except DOMAIN_ERRORS as exc:
        raise _translate(exc) from exc
    return {"unmatched": match_id}


@app.get("/summary")
def summary(db: DB) -> dict:
    return service.summary(db, date.today())


@app.get("/audit")
def audit(
    db: DB, entity: str | None = None, entity_id: str | None = None, limit: int = Query(100, le=1000)
) -> list[dict]:
    stmt = select(AuditLog).order_by(AuditLog.id.desc()).limit(limit)
    if entity:
        stmt = stmt.where(AuditLog.entity == entity)
    if entity_id:
        stmt = stmt.where(AuditLog.entity_id == entity_id)
    return [
        {
            "id": a.id,
            "at": a.at,
            "actor": a.actor,
            "action": a.action,
            "entity": a.entity,
            "entity_id": a.entity_id,
            "detail": a.detail,
        }
        for a in db.scalars(stmt)
    ]
