"""Fence destructive desktop reconciliation to one complete server snapshot."""

import hashlib
import json
import re


def seal(generation, keys):
    digest = hashlib.sha256(json.dumps([generation, sorted(keys)], separators=(",", ":")).encode())
    return digest.hexdigest()


def can_prune(state, manifest, published):
    epoch = state.get("generation")
    keys = manifest.get("keys")
    return (
        isinstance(epoch, str)
        and bool(re.fullmatch("[0-9a-f]{32}", epoch))
        and manifest.get("generation") == epoch
        and state.get("warming") is False
        and manifest.get("warming") is False
        and isinstance(keys, list)
        and all(isinstance(k, str) and re.fullmatch("[0-9a-f]{64}", k) for k in keys)
        and len(keys) == len(set(keys))
        and published.get("cleanup") == seal(epoch, keys)
    )


def reconcile(db, state, manifest, published):
    """Never treat the reader's availability list as a deletion manifest."""
    if not can_prune(state, manifest, published):
        return False
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "DELETE FROM context WHERE id NOT IN (SELECT value FROM json_each(?))",
            (json.dumps(manifest["keys"]),),
        )
        db.execute("DELETE FROM consumed WHERE id NOT IN (SELECT id FROM context)")
        db.commit()
    return True
