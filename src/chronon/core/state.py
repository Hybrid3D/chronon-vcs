from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from .errors import FileError
from .snapshot import Commit, read_index
from .store import Store, atomic_write_json, content_hash
from .text import read_working_text


def read_state_file(store: Store, resource: str) -> dict[str, Any] | None:
    path = store.resource_dir(resource) / "state.json"
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FileError("cannot read resource state", resource=resource) from exc
    if not isinstance(value, dict):
        raise FileError("resource state is malformed", resource=resource)
    return value


def update_state(
    store: Store, resource: str, content: str | None, last_seq: int
) -> dict[str, Any]:
    """Record what Chronon last wrote; ``content=None`` records a deletion."""
    now = datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    previous = read_state_file(store, resource) or {}
    previous_generation = previous.get("working_generation", 0)
    if (
        not isinstance(previous_generation, int)
        or isinstance(previous_generation, bool)
        or previous_generation < 0
    ):
        raise FileError("resource state is malformed", resource=resource)
    generation = previous_generation + 1
    value = {
        "last_written_hash": None if content is None else content_hash(content),
        "last_written_at": now,
        "last_seq": last_seq,
        "working_generation": generation,
    }
    atomic_write_json(
        store.resource_dir(resource) / "state.json",
        value,
    )
    return value


def working_revision(generation: int, working_hash: str) -> str:
    """Build an opaque compare-and-swap token for a working copy."""
    return f"w{generation}:{working_hash}"


DELETED_HASH = "deleted"


def resource_state(
    store: Store, resource: str, commits: list[Commit] | None = None
) -> dict[str, Any]:
    """Classify the working copy against the latest commit.

    A missing working file is ``deleted`` when the latest commit records the
    deletion, ``dirty`` with ``pending_delete`` when Chronon removed it but the
    deletion is not committed yet, and ``missing`` when it vanished outside
    Chronon. The first two get a ``working_revision`` so a later commit,
    discard or recreation can still compare-and-swap against them.

    ``commits`` lets a caller that already read the history index pass it in
    instead of having it read a second time.
    """
    resource = store.require_tracked(resource)
    resource_id = store.ensure_resource_id(resource)
    working = store.working_path(resource)
    if commits is None:
        commits = read_index(store, resource)
    state_file = read_state_file(store, resource)
    generation = (state_file or {}).get("working_generation", 0)
    if (
        not isinstance(generation, int)
        or isinstance(generation, bool)
        or generation < 0
    ):
        raise FileError("resource state is malformed", resource=resource)
    latest_hash = commits[-1].content_hash if commits else None
    if not working.is_file():
        latest_deleted = bool(commits) and commits[-1].deleted
        pending_delete = (
            bool(commits)
            and not latest_deleted
            and state_file is not None
            and "last_written_hash" in state_file
            and state_file["last_written_hash"] is None
        )
        if latest_deleted:
            state = "deleted"
        elif pending_delete:
            state = "dirty"
        else:
            state = "missing"
        revision = (
            working_revision(generation, DELETED_HASH) if state != "missing" else None
        )
        return {
            "resource": resource,
            "id": resource_id,
            "binary": store.is_binary(resource),
            "state": state,
            "pending_delete": pending_delete,
            "working_hash": None,
            "working_generation": generation,
            "working_revision": revision,
            "latest_hash": latest_hash,
            "latest_seq": commits[-1].seq if commits else None,
            "history_count": len(commits),
            "latest_commit_at": commits[-1].timestamp if commits else None,
            "mtime": None,
        }
    try:
        content = read_working_text(working)
    except OSError as exc:
        raise FileError("working copy is not readable", resource=resource) from exc
    working_hash = content_hash(content)
    if not commits:
        state = "untracked"
    elif working_hash == latest_hash:
        state = "clean"
    elif state_file and working_hash == state_file.get("last_written_hash"):
        state = "dirty"
    else:
        state = "foreign"
    latest_path = commits[-1].path if commits else None
    pending_rename = None
    if latest_path is not None and latest_path != resource:
        pending_rename = {"from": latest_path, "to": resource}
        if state == "clean":
            state = "dirty"
    return {
        "resource": resource,
        "id": resource_id,
        "binary": store.is_binary(resource),
        "state": state,
        "working_hash": working_hash,
        "working_generation": generation,
        "working_revision": working_revision(generation, working_hash),
        "latest_hash": latest_hash,
        "latest_seq": commits[-1].seq if commits else None,
        "history_count": len(commits),
        "latest_commit_at": commits[-1].timestamp if commits else None,
        "mtime": working.stat().st_mtime,
        "pending_rename": pending_rename,
        "pending_delete": False,
    }
