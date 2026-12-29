"""Monthly production allowance shared by the UI and the server's pre-call reservation."""

from datetime import UTC, datetime

from fastapi import HTTPException
from pydantic import BaseModel, Field

from . import store
from .vision_meter import DOLLAR

CENT = DOLLAR // 100


class Change(BaseModel, extra="forbid"):
    cents: int = Field(strict=True, ge=0, le=999999)
    revision: int = Field(strict=True, ge=0, lt=2**53)


def setting(db):
    row = db.execute("SELECT cents,revision FROM feed_budget WHERE id=1").fetchone()
    if not row or not isinstance(row[0], int) or not 0 <= row[0] <= 999999:
        raise RuntimeError("Missing or invalid budget")
    return row


def limit(db):
    return setting(db)[0] * CENT


def period(db):
    return datetime.now(UTC).strftime("%Y-%m"), setting(db)[1]


def status(db):
    cents, revision = setting(db)
    month = datetime.now(UTC).strftime("%Y-%m")
    spent, reserved = db.execute(
        """SELECT coalesce(sum(cost),0),coalesce(sum(CASE WHEN cost IS NULL THEN reserved END),0)
        FROM calls WHERE kind='feed' AND month=?""",
        (month,),
    ).fetchone()
    return {
        "month": month,
        "cents": cents,
        "revision": revision,
        "spent": spent / DOLLAR,
        "reserved": reserved / DOLLAR,
        "remaining": max(0, cents * CENT - spent - reserved) / DOLLAR,
    }


def register(app, path):
    @app.get("/api/settings/budget")
    async def get_budget():
        with store.transaction(path) as db:
            return status(db)

    @app.post("/api/settings/budget")
    async def set_budget(change: Change):
        with store.transaction(path) as db:
            if not db.execute(
                """UPDATE feed_budget SET cents=?,revision=revision+1
                WHERE id=1 AND revision=?""",
                (change.cents, change.revision),
            ).rowcount:
                raise HTTPException(409, "Budget changed")
            return status(db)
