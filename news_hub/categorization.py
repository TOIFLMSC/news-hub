"""Owner settings for the active categorization rules."""

from importlib import import_module

from fastapi import HTTPException
from pydantic import BaseModel, Field

from . import store


class Rollback(BaseModel, extra="forbid"):
    expectedVersion: str = Field(strict=True, min_length=1, max_length=128, pattern=r"^\S+$")


def learning():
    # The settings can be installed before the learning stage is available.
    try:
        return import_module(".prompt_learning", __package__)
    except ModuleNotFoundError as exc:
        if exc.name != f"{__package__}.prompt_learning":
            raise
        raise HTTPException(503, "Categorization unavailable") from exc


def snapshot(db, cloud):
    module = learning()
    data = module.status(db, cloud)
    # The active rule can be older than the 30 most recent trials in history.
    active = module.active(db, cloud) if data.get("rollbackAllowed") else []
    data["rollbackVersion"] = active[-1]["baseline"] if active else None
    controls = module.prompt_controls.controls()[0]
    for entry in data["history"]:
        entry["examples"] = len(module.evidence(db, entry["id"]))
        # Scores are recalculated against the current control set.
        if entry["controls"] != controls:
            entry["scores"] = None
    return data


def register(app, path):
    @app.get("/api/settings/categorization")
    async def get_categorization():
        with store.transaction(path) as db:
            return snapshot(db, app.state.cloud)

    @app.post("/api/settings/categorization/rollback")
    async def rollback(change: Rollback):
        cloud = app.state.cloud
        with store.transaction(path) as db:
            learning().rollback(db, cloud, change.expectedVersion)
            return snapshot(db, cloud)
