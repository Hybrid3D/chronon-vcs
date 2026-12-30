from __future__ import annotations

import base64
import copy
import getpass
import json
import os
import shutil
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from chronon.core.diff import binary_comparison, compare_content
from chronon.core.errors import (
    BinaryResource,
    ChrononError,
    EditMismatch,
    FileError,
    ForeignChange,
    InvalidArgument,
    InvalidRevspec,
    NothingToCommit,
    PathError,
    PreconditionRequired,
    ResourceAlreadyTracked,
    ResourceDeleted,
    ResourceNotTracked,
    RevisionConflict,
    ValidationFailed,
)
from chronon.core.lock import resource_operation_lock
from chronon.core.path import get_value
from chronon.core.path import set_value as set_document_value
from chronon.core.path import unset_value as unset_document_value
from chronon.core.revspec import parse_time_filter, resolve_revision
from chronon.core.snapshot import (
    Commit,
    create_deletion,
    create_snapshot,
    read_index,
    read_snapshot,
)
from chronon.core.state import resource_state, update_state
from chronon.core.store import (
    Store,
    atomic_write,
    atomic_write_json,
    content_hash,
    init_store,
    new_resource_id,
    now_iso,
)
from chronon.core.text import (
    WORKING_TEXT_ERRORS,
    encode_working_text,
    has_lone_surrogates,
    read_working_text,
)
from chronon.harness.base import parse_content, validate_content

MISSING = object()


def init_repository(
    directory: str | Path = ".",
    mode: str = "manual",
    register_vault: str | None = None,
) -> dict[str, Any]:
    result = init_store(directory, mode)
    if register_vault:
        from chronon.core.vaults import add_vault

        result["vault"] = add_vault(register_vault, result["root"])
    return result


def list_vaults() -> dict[str, Any]:
    """List registered vault names without exposing their storage paths."""
    from chronon.core.vaults import list_vaults as _list_vaults

    return {"vaults": [{"name": name} for name in sorted(_list_vaults())]}


def admin_vault_path(name: str) -> dict[str, str]:
    """Return a registered path for human administration, even if it is offline.

    This is a CLI-only administration operation, not an authorization boundary.
    """
    from chronon.core.vaults import list_vaults as _list_vaults

    vaults = _list_vaults()
    if name not in vaults:
        raise InvalidArgument(
            "no such vault", name=name, hint="call list_vaults to see valid names"
        )
    return {"name": name, "path": vaults[name]}


def admin_set_vault_path(name: str, path: str | Path) -> dict[str, Any]:
    """Change an existing registration for human administration, without moving files.

    This is a CLI-only administration operation, not an authorization boundary.
    """
    from chronon.core.vaults import set_vault_path

    return set_vault_path(name, path)


def add_vault(name: str, path: str | Path) -> dict[str, Any]:
    from chronon.core.vaults import add_vault as _add_vault

    return _add_vault(name, path)


def remove_vault(name: str) -> dict[str, Any]:
    from chronon.core.vaults import remove_vault as _remove_vault

    return _remove_vault(name)


def set_vault(name: str, directory: str | Path = ".") -> dict[str, Any]:
    from chronon.core.vaults import set_vault as _set_vault

    return _set_vault(name, directory)


def unset_vault(directory: str | Path = ".") -> dict[str, Any]:
    from chronon.core.vaults import unset_vault as _unset_vault

    return _unset_vault(directory)


def write_agent_instructions(
    directory: str | Path = ".",
    vault: str | None = None,
    filename: str = "CHRONON.md",
    link: bool = True,
    link_targets: Sequence[str] | None = None,
    permissions: bool = False,
) -> dict[str, Any]:
    """Write AI guidance outside a vault, optionally specialized for one vault.

    Unless ``link`` is false, the guide is also referenced from the instruction
    files the AI clients in this workspace load on their own, so no manual
    wiring step is left for the user. ``link_targets`` overrides the detected
    files with an explicit list. ``permissions`` additionally allowlists the
    recoverable Chronon commands in Claude Code's local settings.
    """
    from chronon.core.docs import (
        detect_link_targets,
        ensure_agent_link,
        ensure_agents_md,
    )
    from chronon.core.vaults import resolve_vault

    if vault:
        resolve_vault(vault)
    result = ensure_agents_md(Path(directory), filename, vault=vault)
    if not link:
        return result
    targets = (
        list(link_targets)
        if link_targets is not None
        else detect_link_targets(Path(directory), exclude=filename)
    )
    result["links"] = [
        ensure_agent_link(Path(directory), target, filename, vault=vault)
        for target in targets
    ]
    if permissions:
        from chronon.core.permissions import ensure_permissions

        result["permissions"] = ensure_permissions(Path(directory), vault=vault)
    return result


def check_agent_instructions(
    directory: str | Path = ".",
    vault: str | None = None,
    filename: str = "CHRONON.md",
    link: bool = True,
    link_targets: Sequence[str] | None = None,
    permissions: bool = False,
) -> dict[str, Any]:
    """Report whether the generated guidance and its pointers are up to date.

    Writes nothing. ``current`` is false when re-running the generator would
    change anything, which is the signal after a Chronon upgrade or when someone
    has edited a generated block by hand.
    """
    from chronon.core.docs import (
        check_agent_link,
        check_agents_md,
        detect_link_targets,
    )
    from chronon.core.vaults import resolve_vault

    if vault:
        resolve_vault(vault)
    result = check_agents_md(Path(directory), filename, vault=vault)
    result["checked"] = True
    if link:
        targets = (
            list(link_targets)
            if link_targets is not None
            else detect_link_targets(Path(directory), exclude=filename)
        )
        result["links"] = [
            check_agent_link(Path(directory), target, filename, vault=vault)
            for target in targets
        ]
    if permissions:
        from chronon.core.permissions import check_permissions

        result["permissions"] = check_permissions(Path(directory), vault=vault)
    dependents = [*result.get("links", [])]
    if "permissions" in result:
        dependents.append(result["permissions"])
    result["current"] = result["current"] and all(
        entry["current"] for entry in dependents
    )
    return result


def get_agent_instructions(
    vault: str | None = None,
    *,
    allow_scratch: bool = False,
) -> str:
    """Return the Chronon usage guide for AI agents as plain text.

    Unlike `write_agent_instructions`, this writes nothing: the text is meant
    to be returned directly by a CLI command or an MCP tool call and pasted
    into the caller's own instructions on the spot. `allow_scratch` controls
    whether the guidance documents uncommitted scratch writes as an available
    action for this agent; it defaults to off, since a one-shot commit is the
    safer default for an agent that fetches its own instructions on demand.
    """
    from chronon.core.docs import render_section, render_vault_section
    from chronon.core.vaults import resolve_vault

    if vault:
        resolve_vault(vault)
        return render_vault_section(vault, allow_scratch=allow_scratch)
    return render_section(allow_scratch=allow_scratch)


def _missing_dirs(path: Path) -> list[Path]:
    """Directories that do not exist yet on the way to ``path``, deepest first."""
    missing: list[Path] = []
    while not path.exists() and path != path.parent:
        missing.append(path)
        path = path.parent
    return missing


def _remove_dirs(directories: list[Path]) -> None:
    for directory in directories:
        with suppress(OSError):
            directory.rmdir()


def _read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _restore_bytes(path: Path, data: bytes | None) -> None:
    if data is None:
        path.unlink(missing_ok=True)
    else:
        path.write_bytes(data)


class _Batch:
    """Undo and finalize steps gathered across several per-file operations.

    A recursive move or delete runs one per-file step after another. Each step
    still undoes itself when it fails, but once it succeeds it hands its undo
    steps here, so a later failure can roll back the whole tree; steps that
    destroy what an undo needs (pruning directories, dropping backups) wait in
    ``finalize`` until every file has succeeded.
    """

    def __init__(self) -> None:
        self.undo: list[Callable[[], None]] = []
        self.finalize: list[Callable[[], None]] = []

    def rollback(self) -> None:
        for step in reversed(self.undo):
            with suppress(OSError):
                step()

    def complete(self) -> None:
        for step in self.finalize:
            with suppress(OSError):
                step()


def _blocker(
    resource: str, status: dict[str, Any], reason: ChrononError | str
) -> dict[str, Any]:
    """One entry of the ``blocked`` list a refused tree operation reports."""
    entry: dict[str, Any] = {"resource": resource, "state": status["state"]}
    if isinstance(reason, ChrononError):
        entry["error"] = reason.code
        entry["message"] = reason.message
    else:
        entry["message"] = reason
    return entry


def _author(author: str | None) -> str:
    return author or os.environ.get("CHRONON_AUTHOR") or getpass.getuser() or "unknown"


def _commit_ref(ref: str, commit: Commit | None) -> dict[str, Any]:
    if commit is None:
        return {
            "ref": ref,
            "seq": None,
            "timestamp": None,
            "message": None,
            "author": None,
        }
    return {
        "ref": ref,
        "seq": commit.seq,
        "timestamp": commit.timestamp,
        "message": commit.message,
        "author": commit.author,
    }


def _line_window(
    content: str, start_line: int | None, end_line: int | None, resource: str
) -> tuple[str, dict[str, int]]:
    """Cut 1-based, inclusive lines out of ``content``, line endings intact.

    Only ``\n`` ends a line (a ``\r`` stays on its line), matching how editors
    and ``old_text`` see the file.
    """
    lines = content.split("\n")
    total = len(lines) - (1 if lines[-1] == "" else 0)
    start = 1 if start_line is None else start_line
    if start < 1:
        raise InvalidArgument("start_line must be 1 or greater", start_line=start)
    if end_line is not None and end_line < start:
        raise InvalidArgument(
            "end_line must not be before start_line",
            start_line=start,
            end_line=end_line,
        )
    if start > total:
        raise InvalidArgument(
            "start_line is past the end of the file",
            resource=resource,
            start_line=start,
            total_lines=total,
        )
    end = total if end_line is None else min(end_line, total)
    # Every piece but the last was followed by "\n" in the original.
    window = "\n".join(lines[start - 1 : end]) + ("\n" if end < len(lines) else "")
    return window, {"start_line": start, "end_line": end, "total_lines": total}


def _count_matches(content: str, needle: str) -> int:
    """Count occurrences of ``needle``, overlapping ones included, so that an
    edit anchored on text like ``"aa"`` inside ``"aaa"`` is reported as
    ambiguous rather than silently applied to the first match."""
    count = 0
    start = content.find(needle)
    while start != -1:
        count += 1
        start = content.find(needle, start + 1)
    return count


def _apply_text_edits(
    content: str, edits: Sequence[Mapping[str, Any]], resource: str
) -> tuple[str, list[int]]:
    """Apply exact-text replacements in order, all or nothing.

    Each edit sees the content left by the edits before it. Nothing is written
    here, so a failing edit leaves the working copy untouched.
    """
    if isinstance(edits, (str, bytes, Mapping)) or not edits:
        raise InvalidArgument("edits must be a non-empty list", resource=resource)
    replacements: list[int] = []
    for index, edit in enumerate(edits):
        if not isinstance(edit, Mapping):
            raise InvalidArgument(
                "each edit must be an object", resource=resource, edit_index=index
            )
        old = edit.get("old_text")
        new = edit.get("new_text")
        replace_all = edit.get("replace_all", False)
        if not isinstance(old, str) or not isinstance(new, str):
            raise InvalidArgument(
                "each edit needs old_text and new_text strings",
                resource=resource,
                edit_index=index,
            )
        if not isinstance(replace_all, bool):
            raise InvalidArgument(
                "replace_all must be a boolean", resource=resource, edit_index=index
            )
        if not old:
            raise InvalidArgument(
                "old_text must not be empty",
                resource=resource,
                edit_index=index,
                hint="to rewrite the whole file use write_resource",
            )
        if old == new:
            raise InvalidArgument(
                "old_text and new_text are identical",
                resource=resource,
                edit_index=index,
            )
        matches = _count_matches(content, old)
        if matches == 0:
            raise EditMismatch(
                "old_text does not occur in the working copy",
                resource=resource,
                edit_index=index,
                matches=0,
                hint="old_text must match the current content exactly, including "
                "whitespace and line breaks; re-read the resource",
            )
        if replace_all:
            replacements.append(content.count(old))
            content = content.replace(old, new)
        elif matches > 1:
            raise EditMismatch(
                "old_text occurs more than once in the working copy",
                resource=resource,
                edit_index=index,
                matches=matches,
                hint="include more surrounding text so old_text is unique, or set "
                "replace_all to change every occurrence",
            )
        else:
            replacements.append(1)
            content = content.replace(old, new, 1)
    return content, replacements


class ChrononRepository:
    def __init__(
        self, root: str | Path | None = None, vault: str | None = None
    ) -> None:
        self._root = root
        self._vault = vault
        self._store: Store | None = None

    @property
    def store(self) -> Store:
        """The active `Store`, built lazily.

        A `chronon://` resource URI must get a chance to pick (or override) the
        vault *before* a `Store` is ever constructed — otherwise a workspace with
        no cwd-discoverable vault and no `--vault`/`vault=` would fail to resolve
        before `_select`/`_select_pair` can read the resource. Every method that
        takes a resource calls one of those first, so by the time this property
        is read, `_vault` (and thus the root this resolves to) is already final.
        """
        if self._store is None:
            self._store = Store(self._root, vault=self._vault)
        return self._store

    def _select(self, resource: str | Path) -> str:
        """Strip a `chronon://<vault>/<path>` URI's vault from `resource`.

        Switches this repository to that vault when it differs from the one
        currently in use, so a resource reference can carry its own vault inline
        instead of requiring a separate `vault=`/`--vault`. Returns the plain
        resource path either way. Callers must assign the result before reading
        `self.store` — `self.store.method(self._select(x))` would evaluate
        `self.store` first and defeat this.
        """
        from chronon.core.vaults import split_vault_uri

        text = resource if isinstance(resource, str) else str(resource)
        vault, plain = split_vault_uri(text, self._vault)
        if self._store is None or vault != self._vault:
            self._vault = vault
            self._store = Store(self._root, vault=vault)
        return plain

    def _select_pair(
        self, source: str | Path, destination: str | Path
    ) -> tuple[str, str]:
        """Like `_select`, but for a source/destination pair that must agree on
        one vault — `move`/`copy` cannot cross vaults, so a conflicting URI on
        either side raises rather than silently picking one.
        """
        from chronon.core.vaults import split_vault_uri

        source_text = source if isinstance(source, str) else str(source)
        destination_text = (
            destination if isinstance(destination, str) else str(destination)
        )
        vault, source_plain = split_vault_uri(source_text, self._vault)
        vault, destination_plain = split_vault_uri(destination_text, vault)
        if self._store is None or vault != self._vault:
            self._vault = vault
            self._store = Store(self._root, vault=vault)
        return source_plain, destination_plain

    @property
    def root(self) -> Path:
        return self.store.root

    def _schema_path(self, resource: str) -> Path:
        return self.store.metadata / "schemas" / Path(resource + ".schema.json")

    def _schema(self, resource: str) -> dict[str, Any] | None:
        path = self._schema_path(resource)
        if not path.exists():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise FileError("registered schema is invalid", resource=resource) from exc
        if not isinstance(value, dict):
            raise FileError(
                "registered schema must be a JSON object", resource=resource
            )
        try:
            self._validate_schema_json(value)
        except FileError as exc:
            raise FileError(
                "registered schema is invalid",
                resource=resource,
                **exc.details,
            ) from exc
        return value

    def _working_content(self, resource: str) -> str:
        path = self.store.working_path(resource)
        try:
            return read_working_text(path)
        except FileNotFoundError as exc:
            if self.store.is_tracked(resource):
                self._reject_deleted(resource, resource_state(self.store, resource))
            raise FileError("working copy does not exist", resource=resource) from exc
        except OSError as exc:
            raise FileError("working copy is not readable", resource=resource) from exc

    @staticmethod
    def _reject_deleted(resource: str, status: dict[str, Any]) -> None:
        """Fail an operation that needs content when the file is (being) deleted."""
        if status["state"] == "deleted":
            raise ResourceDeleted(
                "resource is deleted",
                resource=resource,
                latest_seq=status["latest_seq"],
                hint="read an earlier revision (at latest~1), restore it with "
                "rollback, or recreate the path with create_resource",
            )
        if status.get("pending_delete"):
            raise ResourceDeleted(
                "resource has an uncommitted deletion",
                resource=resource,
                hint="commit the deletion, or discard it to restore the file",
            )

    def _is_deleted(self, resource: str) -> bool:
        """Cheap check for a committed deletion, without hashing the working copy."""
        if self.store.working_path(resource).is_file():
            return False
        commits = read_index(self.store, resource)
        return bool(commits) and commits[-1].deleted

    @staticmethod
    def _empty_content(resource: str) -> str:
        """Baseline that a file compares against when it does not exist."""
        return (
            "{}\n"
            if Path(resource).suffix.lower() in {".yaml", ".yml", ".json"}
            else ""
        )

    def _committed_content(self, resource: str, commit: Commit) -> str:
        if commit.deleted:
            return self._empty_content(resource)
        return read_snapshot(self.store, resource, commit)

    def _reject_binary(self, resource: str, action: str) -> None:
        """Fail a text-only operation on a resource that is versioned as binary."""
        if self.store.is_binary(resource):
            raise BinaryResource(
                f"{action} needs a text file, and this resource is binary",
                resource=resource,
                hint="a binary file is read as base64 and replaced as a whole; it "
                "has no line ranges, partial edits, value paths or schemas",
            )

    def _content_argument(self, resource: str, content: str | bytes) -> str:
        """Turn write input into the internal string form.

        Bytes are accepted for any resource and kept exactly. Text is refused for
        a binary resource, where it is almost certainly not the intended bytes.
        """
        if isinstance(content, (bytes, bytearray)):
            return bytes(content).decode("utf-8", WORKING_TEXT_ERRORS)
        if not isinstance(content, str):
            raise InvalidArgument("content must be text or bytes", resource=resource)
        if self.store.is_binary(resource):
            raise BinaryResource(
                "a binary resource takes its content as bytes, not text",
                resource=resource,
                hint="supply the file's bytes: base64-encoded content (content_base64)"
                " over MCP, or a file or stdin on the command line",
            )
        return content

    def _validate(self, resource: str, content: str) -> None:
        if self.store.is_binary(resource):
            return
        issues = validate_content(content, resource, self._schema(resource))
        if issues:
            raise ValidationFailed(
                "resource validation failed",
                resource=resource,
                issues=[issue.as_dict() for issue in issues],
            )

    @staticmethod
    def _check_working_revision(
        resource: str, status: dict[str, Any], expected_revision: str | None
    ) -> None:
        actual = status["working_revision"]
        if expected_revision is None:
            if status["state"] in {"dirty", "untracked"}:
                raise PreconditionRequired(
                    "working copy contains uncommitted scratch changes",
                    resource=resource,
                    state=status["state"],
                    actual_revision=actual,
                    hint="read the working copy and retry with its working_revision as "
                    "expected_revision",
                )
            return
        if expected_revision != actual:
            raise RevisionConflict(
                "working copy changed since it was read",
                resource=resource,
                expected_revision=expected_revision,
                actual_revision=actual,
                state=status["state"],
                hint="read the working copy again before retrying",
            )

    def _with_working_state(
        self, result: dict[str, Any], resource: str
    ) -> dict[str, Any]:
        status = resource_state(self.store, resource)
        result.update(
            {
                "state": status["state"],
                "working_revision": status["working_revision"],
                "working_hash": status["working_hash"],
                "base_seq": status["latest_seq"],
            }
        )
        return result

    def add(self, resource: str | Path) -> dict[str, Any]:
        resource = self._select(resource)
        relative = self.store.normalize_resource(resource)
        content = self._working_content(relative)
        self._validate(relative, content)
        result = self.store.add(relative)
        if not result["created"]:
            result["state"] = resource_state(self.store, relative)["state"]
        return result

    def status(self, resource: str | Path) -> dict[str, Any]:
        resource = self._select(resource)
        relative = self.store.require_tracked(resource)
        commits = read_index(self.store, relative)
        result = resource_state(self.store, relative, commits)
        if result["working_hash"] is None or result["binary"]:
            result["diff"] = None
            result["validation_issues"] = []
            return result
        if commits and result["state"] != "clean":
            latest = self._committed_content(relative, commits[-1])
            working = self._working_content(relative)
            issues = validate_content(working, relative, self._schema(relative))
            result["validation_issues"] = [issue.as_dict() for issue in issues]
            if issues:
                result["diff"] = None
            else:
                result["diff"] = compare_content(latest, working, relative).get(
                    "summary"
                )
        else:
            result["diff"] = None
            result["validation_issues"] = []
        return result

    def list_resources(self, include_deleted: bool = False) -> dict[str, Any]:
        """Status of every tracked resource; committed deletions only on request."""
        resources = [
            status
            for status in (
                self.status(resource) for resource in self.store.tracked_resources()
            )
            if include_deleted or status["state"] != "deleted"
        ]
        return {"root": str(self.root), "resources": resources}

    def list_directory(
        self,
        directory: str | Path = ".",
        include_status: bool = False,
        include_deleted: bool = False,
    ) -> dict[str, Any]:
        """List the immediate tracked children of a repository directory.

        Directories are virtual entries: they are included when at least one tracked
        resource exists below them, even though Chronon itself tracks only files.
        Resources whose deletion is committed are left out unless
        ``include_deleted`` is set.
        """
        directory = self._select(directory)
        relative_directory = self.store.normalize_directory(directory)
        directory_parts = (
            () if relative_directory == "." else tuple(Path(relative_directory).parts)
        )
        entries: dict[str, dict[str, str]] = {}
        for resource in self.store.tracked_resources():
            resource_parts = tuple(Path(resource).parts)
            if resource_parts[: len(directory_parts)] != directory_parts:
                continue
            remainder = resource_parts[len(directory_parts) :]
            if not remainder:
                continue
            if not include_deleted and self._is_deleted(resource):
                continue
            name = remainder[0]
            entry_path = "/".join((*directory_parts, name))
            if len(remainder) == 1:
                entry = {
                    "name": name,
                    "path": entry_path,
                    "type": "file",
                }
                if include_status:
                    status = self.status(resource)
                    entry.update(
                        {
                            "state": status["state"],
                            "working_revision": status["working_revision"],
                            "history_count": status["history_count"],
                            "latest_commit_at": status["latest_commit_at"],
                        }
                    )
                entries[name] = entry
            else:
                entries[name] = {
                    "name": name,
                    "path": entry_path,
                    "type": "directory",
                }
        return {
            "root": str(self.root),
            "directory": relative_directory,
            "entries": [entries[name] for name in sorted(entries)],
        }

    @contextmanager
    def _lock_pair(self, first: str, second: str) -> Iterator[None]:
        """Lock two resources in a stable order so move/copy cannot deadlock."""
        with ExitStack() as stack:
            for relative in sorted({first, second}):
                stack.enter_context(resource_operation_lock(self.store, relative))
            yield

    def _move_schema(self, source: str, destination: str) -> bool:
        origin = self._schema_path(source)
        if not origin.is_file():
            return False
        target = self._schema_path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        os.rename(origin, target)
        return True

    def _copy_schema(self, source: str, destination: str) -> bool:
        origin = self._schema_path(source)
        if not origin.is_file():
            return False
        target = self._schema_path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(origin, target)
        return True

    @staticmethod
    def _prune_empty_parents(start: Path, stop: Path) -> None:
        current = start
        while current != stop and current.is_dir() and not any(current.iterdir()):
            current.rmdir()
            current = current.parent

    def _check_destination_free(self, destination: str) -> None:
        if self.store.is_tracked(destination) and self._is_deleted(destination):
            raise ResourceAlreadyTracked(
                "destination holds the history of a deleted resource",
                resource=destination,
                hint="choose another path, or recreate this one with create_resource",
            )
        if self.store.is_tracked(destination):
            raise ResourceAlreadyTracked(
                "destination is already tracked by chronon", resource=destination
            )
        if (self.store.root / destination).exists():
            raise FileError(
                "destination path already exists",
                resource=destination,
                hint="move/copy will not overwrite an existing file",
            )
        meta = self.store.resource_dir(destination)
        if meta.exists() and any(meta.iterdir()):
            raise FileError(
                "leftover chronon metadata exists at the destination",
                resource=destination,
            )

    def _path_log(
        self, relative: str, descriptor: dict[str, Any] | None = None
    ) -> list[dict[str, str]]:
        """The resource's ``[{path, since}]`` timeline, oldest first.

        Pre-``path_log`` descriptors are synthesized from the first commit's
        timestamp so historical diffs still resolve a path.
        """
        descriptor = descriptor or self.store.read_descriptor(relative)
        log = descriptor.get("path_log")
        if isinstance(log, list) and log:
            return [dict(entry) for entry in log]
        commits = read_index(self.store, relative)
        since = commits[0].timestamp if commits else "0000-00-00T00:00:00.000000Z"
        return [{"path": descriptor.get("resource", relative), "since": since}]

    @staticmethod
    def _path_at(path_log: list[dict[str, str]], when: str | None) -> str:
        """Path in effect at ISO timestamp ``when`` (``None`` → the latest path)."""
        if not path_log:
            return ""
        if when is None:
            return path_log[-1]["path"]
        chosen = path_log[0]["path"]
        for entry in path_log:
            if entry["since"] <= when:
                chosen = entry["path"]
            else:
                break
        return chosen

    def move(
        self,
        source: str | Path,
        destination: str | Path,
        message: str | None = None,
        author: str | None = None,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        """Rename a tracked file, carrying its full history and id along.

        With a ``message`` the rename is committed as a revision in the same
        step (any uncommitted content change is committed with it); the move and
        the commit succeed or fail together. Without one the rename is saved as
        an uncommitted scratch change: the resource shows as ``dirty`` with a
        ``pending_rename`` until it is committed (or discarded).
        """
        if message is not None and not message.strip():
            raise InvalidArgument("commit message must not be empty")
        source, destination = self._select_pair(source, destination)
        origin = self.store.require_tracked(source)
        target = self.store.normalize_resource(destination)
        if origin == target:
            raise InvalidArgument(
                "source and destination are the same path", resource=origin
            )
        with self._lock_pair(origin, target):
            if not (self.store.root / origin).is_file():
                self._reject_deleted(origin, resource_state(self.store, origin))
                raise FileError("working copy does not exist", resource=origin)
            self._check_destination_free(target)

            has_history = bool(read_index(self.store, origin))
            commit_now = message is not None and has_history
            if commit_now or expected_revision is not None:
                status = resource_state(self.store, origin)
                self._check_working_revision(origin, status, expected_revision)
            if commit_now:
                self._validate(origin, self._working_content(origin))

            moved = self._relocate(
                origin, target, message if commit_now else None, author
            )
            result: dict[str, Any] = {
                "moved": True,
                "id": moved["id"],
                "from": origin,
                "to": target,
                "path_log": moved["path_log"],
                "committed": moved["commit"] is not None,
            }
            if moved["commit"] is not None:
                result["commit"] = moved["commit"].as_dict()
            elif message is not None:
                result["reason"] = "no_history"
            result["history_count"] = len(read_index(self.store, target))
            return self._with_working_state(result, target)

    @contextmanager
    def _lock_many(self, resources: Sequence[str]) -> Iterator[None]:
        """Lock many resources in a stable order so trees cannot deadlock."""
        with ExitStack() as stack:
            for relative in sorted(set(resources)):
                stack.enter_context(resource_operation_lock(self.store, relative))
            yield

    def _tree_members(self, directory: str) -> tuple[str, list[str]]:
        """A directory's repository path and the live tracked files below it."""
        relative = self.store.normalize_directory(directory)
        if relative == ".":
            raise InvalidArgument(
                "the repository root cannot be moved or deleted recursively"
            )
        if self.store.is_tracked(relative) or (self.store.root / relative).is_file():
            raise InvalidArgument(
                "path is a file, not a directory",
                resource=relative,
                hint="leave out recursive (-r) to move or delete a single file",
            )
        prefix = f"{relative}/"
        members = [
            resource
            for resource in self.store.tracked_resources()
            if resource.startswith(prefix) and not self._is_deleted(resource)
        ]
        if not members:
            raise ResourceNotTracked(
                "no tracked files below the directory",
                resource=relative,
                hint="list it with list_directory to see what chronon tracks there",
            )
        return relative, members

    def _reject_untracked_files(
        self, directory: str, members: Sequence[str], action: str
    ) -> None:
        """Refuse a tree operation when the directory holds files Chronon does
        not track: moving them would act on unversioned data, and leaving them
        behind would split the directory."""
        base = self.store.root / directory
        if not base.is_dir():
            return
        known = set(members)
        untracked: list[str] = []
        for current, dirs, files in os.walk(base):
            dirs.sort()
            names = sorted(files) + [
                name for name in dirs if os.path.islink(os.path.join(current, name))
            ]
            for name in names:
                path = (Path(current) / name).relative_to(self.store.root).as_posix()
                if path not in known:
                    untracked.append(path)
        if untracked:
            raise PreconditionRequired(
                "directory holds files chronon does not track",
                resource=directory,
                untracked=sorted(untracked),
                hint=f"add and commit them, or take them out of the directory, "
                f"before {action} it; nothing was changed",
            )

    @staticmethod
    def _prune_empty_tree(directory: Path) -> None:
        """Remove ``directory`` and every directory below it that is empty."""
        if not directory.is_dir() or directory.is_symlink():
            return
        for current, _dirs, _files in os.walk(directory, topdown=False):
            with suppress(OSError):
                os.rmdir(current)

    def move_tree(
        self,
        source: str | Path,
        destination: str | Path,
        message: str | None = None,
        author: str | None = None,
    ) -> dict[str, Any]:
        """Move a directory, renaming every tracked file below it like ``move``.

        Each file keeps its id and history and gets its own rename revision
        (with a ``message``) or a pending rename (without one). Every check runs
        before anything moves, and a failure part way through moves the files
        already renamed back, so the tree moves as one.

        Refused when the directory holds untracked files, when the destination
        exists and is not an empty directory (there is no merge), or, with a
        ``message``, when a file has uncommitted content or a foreign change.
        Files whose deletion is committed keep their history at the old path.
        """
        if message is not None and not message.strip():
            raise InvalidArgument("commit message must not be empty")
        source, destination = self._select_pair(source, destination)
        origin_dir, members = self._tree_members(source)
        target_dir = self.store.normalize_directory(destination)
        if target_dir == ".":
            raise InvalidArgument("destination cannot be the repository root")
        if target_dir == origin_dir:
            raise InvalidArgument(
                "source and destination are the same path", resource=origin_dir
            )
        if target_dir.startswith(f"{origin_dir}/"):
            raise InvalidArgument(
                "cannot move a directory into itself",
                resource=origin_dir,
                destination=target_dir,
            )
        target_path = self.store.root / target_dir
        if target_path.is_symlink() or (
            target_path.exists()
            and not (target_path.is_dir() and not any(target_path.iterdir()))
        ):
            raise FileError(
                "destination path already exists",
                resource=target_dir,
                hint="a recursive move does not merge into an existing directory; "
                "choose a new path",
            )
        pairs = [
            (member, f"{target_dir}{member[len(origin_dir) :]}") for member in members
        ]
        with self._lock_many([path for pair in pairs for path in pair]):
            self._reject_untracked_files(origin_dir, members, "moving")
            blocked: list[dict[str, Any]] = []
            plans: list[tuple[str, str, bool]] = []
            for origin, target in pairs:
                status = resource_state(self.store, origin)
                commits = read_index(self.store, origin)
                # A pending rename moved back to its committed path has nothing
                # left to record: it simply ends up clean.
                commit_now = (
                    message is not None
                    and bool(commits)
                    and commits[-1].path not in (None, target)
                )
                if status["working_hash"] is None:
                    blocked.append(
                        _blocker(origin, status, "working copy does not exist")
                    )
                    continue
                if commit_now and (
                    status["state"] == "foreign"
                    or status["working_hash"] != status["latest_hash"]
                ):
                    blocked.append(
                        _blocker(
                            origin,
                            status,
                            "uncommitted content change; commit or discard it first",
                        )
                    )
                    continue
                self._check_destination_free(target)
                if commit_now:
                    self._validate(origin, self._working_content(origin))
                plans.append((origin, target, commit_now))
            if blocked:
                raise PreconditionRequired(
                    "some files below the directory cannot be moved",
                    resource=origin_dir,
                    blocked=blocked,
                    hint="nothing was moved",
                )
            batch = _Batch()
            items: list[dict[str, Any]] = []
            try:
                for origin, target, commit_now in plans:
                    moved = self._relocate(
                        origin,
                        target,
                        message if commit_now else None,
                        author,
                        batch,
                    )
                    item: dict[str, Any] = {
                        "id": moved["id"],
                        "from": origin,
                        "to": target,
                        "committed": moved["commit"] is not None,
                    }
                    if moved["commit"] is not None:
                        item["commit"] = moved["commit"].as_dict()
                    elif message is not None:
                        item["reason"] = (
                            "no_history"
                            if not read_index(self.store, target)
                            else "back_at_committed_path"
                        )
                    items.append(item)
            except BaseException:
                batch.rollback()
                raise
            batch.complete()
            self._prune_empty_tree(self.store.root / origin_dir)
        return {
            "moved": True,
            "recursive": True,
            "from": origin_dir,
            "to": target_dir,
            "committed": any(item["committed"] for item in items),
            "count": len(items),
            "items": items,
        }

    def _relocate(
        self,
        origin: str,
        target: str,
        message: str | None,
        author: str | None,
        batch: _Batch | None = None,
    ) -> dict[str, Any]:
        """Rename ``origin`` to ``target`` (and commit it, given a ``message``).

        The caller holds both resource locks and has checked preconditions. Every
        step is undone if a later one fails, so the rename and its commit land
        together or not at all. With a ``batch`` the undo steps are handed to it
        on success, and pruning waits for ``batch.complete``.
        """
        origin_file = self.store.root / origin
        target_file = self.store.root / target
        origin_meta = self.store.resource_dir(origin)
        target_meta = self.store.resource_dir(target)
        descriptor = self.store.read_descriptor(origin)
        original_descriptor = copy.deepcopy(descriptor)
        resource_id = descriptor.get("id") or new_resource_id()
        prior_log = self._path_log(origin, descriptor)
        commit: Commit | None = None
        undo: list[Callable[[], None]] = []
        created_dirs = [
            directory
            for parent in (
                target_meta.parent,
                target_file.parent,
                self._schema_path(target).parent,
            )
            for directory in _missing_dirs(parent)
        ]
        undo.append(lambda: _remove_dirs(created_dirs))
        try:
            target_meta.parent.mkdir(parents=True, exist_ok=True)
            target_file.parent.mkdir(parents=True, exist_ok=True)
            if target_meta.exists():
                target_meta.rmdir()
            os.rename(origin_meta, target_meta)
            undo.append(lambda: os.rename(target_meta, origin_meta))
            if self._move_schema(origin, target):
                undo.append(lambda: self._move_schema(target, origin))
            try:
                os.rename(origin_file, target_file)
            except OSError as exc:
                raise FileError("cannot move working copy", resource=target) from exc
            undo.append(lambda: os.rename(target_file, origin_file))

            descriptor["id"] = resource_id
            descriptor["resource"] = target
            descriptor["path_log"] = [
                *prior_log,
                {"path": target, "since": now_iso()},
            ]
            descriptor.pop("previous_paths", None)
            atomic_write_json(self.store.descriptor_path(target), descriptor)
            undo.append(
                lambda: atomic_write_json(
                    self.store.descriptor_path(target), original_descriptor
                )
            )

            if message is not None:
                index_path = target_meta / "index.jsonl"
                state_path = target_meta / "state.json"
                prior_index = _read_bytes(index_path)
                prior_state = _read_bytes(state_path)
                prior_names = set(os.listdir(target_meta))

                def undo_commit() -> None:
                    for name in set(os.listdir(target_meta)) - prior_names:
                        (target_meta / name).unlink(missing_ok=True)
                    _restore_bytes(index_path, prior_index)
                    _restore_bytes(state_path, prior_state)

                undo.append(undo_commit)
                content = self._working_content(target)
                commit = create_snapshot(
                    self.store, target, content, message, _author(author)
                )
                update_state(self.store, target, content, commit.seq)
        except BaseException:
            for step in reversed(undo):
                with suppress(OSError):
                    step()
            raise
        finally:
            self.store.forget_id_cache(origin)
            self.store.forget_id_cache(target)
        resources_dir = self.store.metadata / "resources"
        if batch is None:
            self._prune_empty_parents(origin_meta.parent, resources_dir)
        else:
            batch.undo.extend(undo)
            batch.undo.append(lambda: self.store.forget_id_cache(origin))
            batch.undo.append(lambda: self.store.forget_id_cache(target))
            batch.finalize.append(
                lambda: self._prune_empty_parents(origin_meta.parent, resources_dir)
            )
        return {
            "id": resource_id,
            "path_log": descriptor["path_log"],
            "commit": commit,
        }

    def copy(self, source: str | Path, destination: str | Path) -> dict[str, Any]:
        """Copy a tracked file to a new path as an independent resource.

        The copy is a fresh resource: new id, history starting at revision 0
        (no snapshots are branched). Its descriptor's ``copied_from`` records
        the source's id and the exact source revision the bytes came from, so
        the lineage is recoverable without linking the two histories.
        """
        source, destination = self._select_pair(source, destination)
        origin = self.store.require_tracked(source)
        target = self.store.normalize_resource(destination)
        if origin == target:
            raise InvalidArgument(
                "source and destination are the same path", resource=origin
            )
        with self._lock_pair(origin, target):
            origin_file = self.store.root / origin
            target_file = self.store.root / target
            if not origin_file.is_file():
                self._reject_deleted(origin, resource_state(self.store, origin))
                raise FileError("working copy does not exist", resource=origin)
            self._check_destination_free(target)

            target_meta = self.store.resource_dir(target)
            origin_descriptor = self.store.read_descriptor(origin)
            source_id = origin_descriptor.get("id") or new_resource_id()
            new_id = new_resource_id()
            source_status = resource_state(self.store, origin)

            try:
                content = read_working_text(origin_file)
            except OSError as exc:
                raise FileError(
                    "working copy is not readable", resource=origin
                ) from exc

            now = now_iso()
            copied_from = {
                "id": source_id,
                "path": origin,
                "revision": source_status["working_revision"],
                "seq": source_status["latest_seq"],
                "state": source_status["state"],
                "content_hash": content_hash(content),
                "at": now,
            }
            descriptor: dict[str, Any] = {
                "resource": target,
                "id": new_id,
                "path_log": [{"path": target, "since": now}],
                "copied_from": copied_from,
            }

            target_meta.mkdir(parents=True, exist_ok=True)
            atomic_write_json(target_meta / "resource.json", descriptor)
            atomic_write_json(
                target_meta / "state.json",
                {
                    "last_written_hash": content_hash(content),
                    "last_written_at": None,
                    "last_seq": 0,
                    "working_generation": 0,
                },
            )
            target_file.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(target_file, content)
            self._copy_schema(origin, target)

            if origin_descriptor.get("id") != source_id:
                origin_descriptor["id"] = source_id
                atomic_write_json(self.store.descriptor_path(origin), origin_descriptor)
            self.store.forget_id_cache(target)

            return {
                "copied": True,
                "id": new_id,
                "source_id": source_id,
                "source_revision": source_status["working_revision"],
                "from": origin,
                "to": target,
                "history_count": 0,
            }

    def commit(
        self,
        resource: str | Path,
        message: str,
        author: str | None = None,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        resource = self._select(resource)
        relative = self.store.require_tracked(resource)
        if not message.strip():
            raise InvalidArgument("commit message must not be empty", resource=relative)
        with resource_operation_lock(self.store, relative):
            status = resource_state(self.store, relative)
            self._check_working_revision(relative, status, expected_revision)
            return self._commit_current(relative, message, author, status)

    def _commit_current(
        self,
        relative: str,
        message: str,
        author: str | None,
        status: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        status = status or resource_state(self.store, relative)
        if status["state"] in {"clean", "deleted"}:
            raise NothingToCommit(
                "nothing to commit",
                resource=relative,
                state=status["state"],
                latest_seq=status["latest_seq"],
            )
        if status["working_hash"] is None:
            # The working file is gone, through delete --scratch or from outside
            # Chronon: committing records the deletion, as `git commit -a` would.
            return self._commit_deletion(relative, message, author)
        content = self._working_content(relative)
        self._validate(relative, content)
        commit = create_snapshot(
            self.store, relative, content, message, _author(author)
        )
        update_state(self.store, relative, content, commit.seq)
        return self._with_working_state(
            {
                "resource": relative,
                "committed": True,
                "commit": commit.as_dict(),
            },
            relative,
        )

    def _commit_deletion(
        self, relative: str, message: str, author: str | None
    ) -> dict[str, Any]:
        """Record the absent working file as a deletion revision."""
        meta = self.store.resource_dir(relative)
        index_path = meta / "index.jsonl"
        state_path = meta / "state.json"
        prior_index = _read_bytes(index_path)
        prior_state = _read_bytes(state_path)
        try:
            commit = create_deletion(self.store, relative, message, _author(author))
            update_state(self.store, relative, None, commit.seq)
        except BaseException:
            with suppress(OSError):
                _restore_bytes(index_path, prior_index)
                _restore_bytes(state_path, prior_state)
            raise
        return self._with_working_state(
            {
                "resource": relative,
                "committed": True,
                "deleted": True,
                "commit": commit.as_dict(),
            },
            relative,
        )

    def delete(
        self,
        resource: str | Path,
        message: str | None = None,
        author: str | None = None,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        """Delete a tracked file, keeping its history, like ``git rm``.

        With a ``message`` the working file is removed and the deletion is
        committed as a revision in one step; both happen or neither does.
        Without one the file is removed and the deletion is pending: the
        resource is ``dirty`` with ``pending_delete`` until it is committed, and
        ``discard`` restores the file.

        Only a ``clean`` resource can be deleted, so everything deleted is in
        history and a rollback can always bring it back. There is no force:
        commit or discard uncommitted changes first. A file already removed
        outside Chronon (``missing``) can also be deleted, which records it.
        """
        resource = self._select(resource)
        relative = self.store.require_tracked(resource)
        if message is not None and not message.strip():
            raise InvalidArgument("commit message must not be empty", resource=relative)
        with resource_operation_lock(self.store, relative):
            status = resource_state(self.store, relative)
            self._check_deletable(relative, status)
            self._check_working_revision(relative, status, expected_revision)
            return self._delete_locked(relative, message, author)

    def _check_deletable(self, relative: str, status: dict[str, Any]) -> None:
        """Refuse to delete anything that history could not bring back."""
        state = status["state"]
        if state == "deleted" or status.get("pending_delete"):
            self._reject_deleted(relative, status)
        if state == "foreign":
            raise ForeignChange(
                "working copy was modified outside chronon",
                resource=relative,
                hint="commit or discard the external change before deleting",
            )
        if state == "untracked" or (state == "missing" and not status["latest_seq"]):
            raise PreconditionRequired(
                "resource has no commits, so its deletion could not be undone",
                resource=relative,
                state=state,
                hint="commit it first; a deletion only removes committed content",
            )
        if state == "dirty":
            raise PreconditionRequired(
                "resource has uncommitted changes",
                resource=relative,
                state=state,
                pending_rename=status.get("pending_rename"),
                hint="commit or discard them first; a deletion only removes "
                "committed content",
            )

    def delete_tree(
        self,
        directory: str | Path,
        message: str | None = None,
        author: str | None = None,
    ) -> dict[str, Any]:
        """Delete every tracked file below ``directory``, like ``git rm -r``.

        Each file gets its own deletion revision (or a pending deletion without
        a ``message``), exactly as ``delete`` would record it. The checks run on
        every file before anything is removed, and a failure part way through
        restores the files already deleted, so the tree goes or stays as one.

        Refused when any file below ``directory`` is not tracked (it has no
        history to restore it from) or any tracked file could not be deleted on
        its own (uncommitted, foreign or never committed). Files whose deletion
        is already committed are left as they are.
        """
        if message is not None and not message.strip():
            raise InvalidArgument("commit message must not be empty")
        directory = self._select(directory)
        relative, members = self._tree_members(directory)
        with self._lock_many(members):
            self._reject_untracked_files(relative, members, "deleting")
            blocked: list[dict[str, Any]] = []
            for member in members:
                status = resource_state(self.store, member)
                try:
                    self._check_deletable(member, status)
                except ChrononError as exc:
                    blocked.append(_blocker(member, status, exc))
            if blocked:
                raise PreconditionRequired(
                    "some files below the directory cannot be deleted",
                    resource=relative,
                    blocked=blocked,
                    hint="commit or discard their changes first; nothing was deleted",
                )
            batch = _Batch()
            items: list[dict[str, Any]] = []
            try:
                for member in members:
                    result = self._delete_locked(member, message, author, batch)
                    item: dict[str, Any] = {
                        "resource": member,
                        "committed": result["committed"],
                    }
                    if "commit" in result:
                        item["commit"] = result["commit"]
                    items.append(item)
            except BaseException:
                batch.rollback()
                raise
            batch.complete()
        return {
            "deleted": True,
            "recursive": True,
            "directory": relative,
            "committed": message is not None,
            "count": len(items),
            "items": items,
        }

    def _delete_locked(
        self,
        relative: str,
        message: str | None,
        author: str | None,
        batch: _Batch | None = None,
    ) -> dict[str, Any]:
        """Remove the working file and record (or stage) its deletion.

        With a ``batch`` the undo steps are handed to it on success, and the
        backup of the working file is kept until ``batch.complete``.
        """
        working = self.store.working_path(relative)
        meta = self.store.resource_dir(relative)
        state_path = meta / "state.json"
        index_path = meta / "index.jsonl"
        prior_state = _read_bytes(state_path)
        prior_index = _read_bytes(index_path)
        backup: Path | None = None
        if working.is_file():
            backup = meta / f".deleting.{new_resource_id()}"
            os.rename(working, backup)
        try:
            if message is not None:
                result = self._commit_deletion(relative, message, author)
            else:
                update_state(
                    self.store, relative, None, len(read_index(self.store, relative))
                )
                result = self._with_working_state(
                    {"resource": relative, "committed": False, "deleted": True},
                    relative,
                )
        except BaseException:
            with suppress(OSError):
                _restore_bytes(state_path, prior_state)
                if backup is not None:
                    os.rename(backup, working)
            raise

        def finish() -> None:
            if backup is not None:
                backup.unlink(missing_ok=True)
                with suppress(OSError):
                    self._prune_empty_parents(working.parent, self.store.root)

        if batch is None:
            finish()
        else:

            def undo() -> None:
                _restore_bytes(index_path, prior_index)
                _restore_bytes(state_path, prior_state)
                if backup is not None:
                    working.parent.mkdir(parents=True, exist_ok=True)
                    os.rename(backup, working)

            batch.undo.append(undo)
            batch.finalize.append(finish)
        return result

    def _content_at(self, resource: str, ref: str | int) -> tuple[str, Commit | None]:
        commits = read_index(self.store, resource)
        resolved = resolve_revision(ref, commits, resource)
        if resolved.kind == "working":
            return self._working_content(resource), None
        if resolved.commit is None:  # defensive: resolve_revision owns this invariant
            raise FileError(
                "resolved revision is missing its commit",
                resource=resource,
                ref=str(ref),
            )
        return read_snapshot(self.store, resource, resolved.commit), resolved.commit

    def read(
        self,
        resource: str | Path,
        at: str | int = "working",
        format: str = "raw",
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> dict[str, Any]:
        """Read content, optionally only lines ``start_line``..``end_line``.

        A line range needs ``raw`` format. The ``working_revision`` of a ranged
        read still identifies the whole working copy, so it is a valid
        ``expected_revision`` for a later write or edit.

        ``base64`` format returns the exact bytes, base64-encoded. A binary
        resource is read that way; a ``raw`` read of one returns its size and
        hash with ``content`` set to null.
        """
        resource = self._select(resource)
        relative = self.store.require_tracked(resource)
        if format not in {"raw", "parsed", "base64"}:
            raise InvalidArgument(
                "read format must be raw, parsed or base64", format=format
            )
        ranged = start_line is not None or end_line is not None
        if ranged and format != "raw":
            raise InvalidArgument("a line range needs raw format", format=format)
        binary = self.store.is_binary(relative)
        if binary and ranged:
            self._reject_binary(relative, "a line range")
        if binary and format == "parsed":
            self._reject_binary(relative, "a parsed read")
        content, commit = self._content_at(relative, at)
        lines: dict[str, int] | None = None
        if ranged:
            content, lines = _line_window(content, start_line, end_line, relative)
        result: dict[str, Any] = {
            "resource": relative,
            "revision": _commit_ref(str(at), commit),
        }
        if format == "base64" or binary:
            data = encode_working_text(content)
            if format == "base64":
                result["content"] = base64.b64encode(data).decode("ascii")
                result["encoding"] = "base64"
            else:
                result["content"] = None
                result["hint"] = "binary file: read it with format base64"
            result["binary"] = binary
            result["size"] = len(data)
            result["content_hash"] = content_hash(data)
        else:
            value = content if format == "raw" else parse_content(content, relative)
            result["content"] = value
            if isinstance(value, str):
                result["encoding"] = "utf-8"
                result["lossy"] = has_lone_surrogates(value)
        if lines is not None:
            result["lines"] = lines
        if commit is None:
            self._with_working_state(result, relative)
        return result

    def diff(
        self,
        resource: str | Path,
        from_ref: str | int = "latest",
        to_ref: str | int = "working",
        format: str = "auto",
    ) -> dict[str, Any]:
        resource = self._select(resource)
        relative = self.store.require_tracked(resource)
        commits = read_index(self.store, relative)
        if not commits and str(from_ref) == "latest":
            old, from_commit, from_deleted = self._empty_content(relative), None, False
        else:
            old, from_commit, from_deleted = self._diff_side(
                relative, from_ref, commits
            )
        new, to_commit, to_deleted = self._diff_side(relative, to_ref, commits)
        if self.store.is_binary(relative):
            if format not in {"auto", "structural", "text", "both"}:
                raise InvalidArgument(
                    "format must be auto, structural, text, or both", value=format
                )
            comparison = binary_comparison(old, new)
        else:
            try:
                comparison = compare_content(
                    old,
                    new,
                    relative,
                    format=format,
                    from_label=str(from_ref),
                    to_label=str(to_ref),
                )
            except ValueError as exc:
                raise InvalidArgument(str(exc), value=format) from exc

        path_log = self._path_log(relative)
        from_when = from_commit.timestamp if from_commit else None
        to_when = to_commit.timestamp if to_commit else None
        from_path = (
            from_commit.path
            if from_commit and from_commit.path
            else self._path_at(path_log, from_when)
        )
        to_path = (
            to_commit.path
            if to_commit and to_commit.path
            else self._path_at(path_log, to_when)
        )

        from_side = _commit_ref(str(from_ref), from_commit)
        to_side = _commit_ref(str(to_ref), to_commit)
        if from_deleted:
            from_side["deleted"] = True
        if to_deleted:
            to_side["deleted"] = True
        return {
            "resource": relative,
            "from": from_side,
            "to": to_side,
            "path_change": {
                "from": from_path,
                "to": to_path,
                "changed": from_path != to_path,
            },
            **comparison,
        }

    def _diff_side(
        self, relative: str, ref: str | int, commits: list[Commit]
    ) -> tuple[str, Commit | None, bool]:
        """Content for one side of a diff; a deleted file compares as empty."""
        resolved = resolve_revision(ref, commits, relative)
        if resolved.kind == "working":
            if not self.store.working_path(relative).is_file():
                return self._empty_content(relative), None, True
            return self._working_content(relative), None, False
        commit = resolved.commit
        if commit is None:  # defensive: resolve_revision owns this invariant
            raise FileError(
                "resolved revision is missing its commit",
                resource=relative,
                ref=str(ref),
            )
        return self._committed_content(relative, commit), commit, commit.deleted

    def history(
        self,
        resource: str | Path,
        limit: int | None = None,
        since: str | None = None,
        until: str | None = None,
        author: str | None = None,
    ) -> dict[str, Any]:
        resource = self._select(resource)
        relative = self.store.require_tracked(resource)
        commits = read_index(self.store, relative)
        since_time = parse_time_filter(since)
        until_time = parse_time_filter(until)

        def commit_time(commit: Commit) -> datetime:
            return datetime.fromisoformat(commit.timestamp)

        filtered = [
            commit
            for commit in commits
            if (since_time is None or commit_time(commit) >= since_time)
            and (until_time is None or commit_time(commit) <= until_time)
            and (author is None or commit.author == author)
        ]
        filtered.reverse()
        if limit is not None:
            if limit < 0:
                raise InvalidArgument("limit must be non-negative", limit=limit)
            filtered = filtered[:limit]
        return {
            "resource": relative,
            "commits": [commit.as_dict() for commit in filtered],
        }

    def write(
        self,
        resource: str | Path,
        content: str | bytes,
        message: str | None = None,
        author: str | None = None,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        resource = self._select(resource)
        relative = self.store.require_tracked(resource)
        content = self._content_argument(relative, content)
        with resource_operation_lock(self.store, relative):
            return self._write_current(
                relative, content, message, author, expected_revision
            )

    def _write_current(
        self,
        relative: str,
        content: str,
        message: str | None,
        author: str | None,
        expected_revision: str | None,
    ) -> dict[str, Any]:
        status = resource_state(self.store, relative)
        self._reject_deleted(relative, status)
        self._reject_foreign(relative, status)
        self._check_working_revision(relative, status, expected_revision)
        self._validate(relative, content)
        atomic_write(self.store.working_path(relative), content)
        update_state(self.store, relative, content, status["latest_seq"] or 0)
        result: dict[str, Any] = {
            "resource": relative,
            "written": True,
            "committed": False,
        }
        if message is not None:
            try:
                committed = self._commit_current(relative, message, author)
                result.update(committed)
            except NothingToCommit:
                result["reason"] = "nothing_to_commit"
        return self._with_working_state(result, relative)

    @staticmethod
    def _reject_foreign(relative: str, status: dict[str, Any]) -> None:
        if status["state"] == "foreign":
            raise ForeignChange(
                "working copy was modified outside chronon",
                resource=relative,
                hint="commit it, accept it (accept_foreign), or discard it with force",
            )

    def edit(
        self,
        resource: str | Path,
        edits: Sequence[Mapping[str, Any]],
        message: str | None = None,
        author: str | None = None,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        """Replace exact text spans in an existing resource, all or nothing.

        Each edit is ``{"old_text", "new_text", "replace_all"=False}``. Unless
        ``replace_all`` is set, ``old_text`` must occur exactly once in the
        content left by the previous edits. A partial edit is always based on
        an earlier read, so ``expected_revision`` is mandatory even when the
        working copy is clean.
        """
        resource = self._select(resource)
        relative = self.store.require_tracked(resource)
        self._reject_binary(relative, "a partial edit")
        if expected_revision is None:
            raise PreconditionRequired(
                "a partial edit needs the working revision it was based on",
                resource=relative,
                hint="read the working copy and retry with its working_revision as "
                "expected_revision",
            )
        with resource_operation_lock(self.store, relative):
            status = resource_state(self.store, relative)
            self._reject_foreign(relative, status)
            self._check_working_revision(relative, status, expected_revision)
            content, replacements = _apply_text_edits(
                self._working_content(relative), edits, relative
            )
            result = self._write_current(
                relative, content, message, author, status["working_revision"]
            )
            result["replacements"] = replacements
            return result

    def put(
        self,
        resource: str | Path,
        content: str | bytes,
        message: str | None = None,
        author: str | None = None,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        """Create a tracked resource or update one that is already tracked."""
        resource = self._select(resource)
        relative = self.store.normalize_resource(resource)
        content = self._content_argument(relative, content)
        with resource_operation_lock(self.store, relative):
            if self.store.is_tracked(relative) and not self._is_deleted(relative):
                result = self._write_current(
                    relative, content, message, author, expected_revision
                )
                result["created"] = False
                return result

            return self._create_locked(
                relative, content, message, author, expected_revision
            )

    def create(
        self,
        resource: str | Path,
        content: str | bytes,
        message: str | None = None,
        author: str | None = None,
    ) -> dict[str, Any]:
        """Create and track a new resource; fail if it already exists.

        A path whose deletion is committed counts as free: the new content is
        written there as the next revision of that path's history, the way a
        file re-added at a deleted path continues ``git log -- <path>``.
        """
        resource = self._select(resource)
        relative = self.store.normalize_resource(resource)
        content = self._content_argument(relative, content)
        with resource_operation_lock(self.store, relative):
            if self.store.is_tracked(relative) and not self._is_deleted(relative):
                raise ResourceAlreadyTracked(
                    "resource already exists",
                    resource=relative,
                    hint="read it and update it with write_resource",
                )
            return self._create_locked(relative, content, message, author, None)

    def _create_locked(
        self,
        relative: str,
        content: str,
        message: str | None,
        author: str | None,
        expected_revision: str | None,
    ) -> dict[str, Any]:
        working = self.store.working_path(relative)
        if working.exists():
            raise FileError(
                "refusing to overwrite an untracked path",
                resource=relative,
                hint=f"file exists on disk but is untracked; add {relative} to track it",
            )
        if expected_revision is not None:
            raise RevisionConflict(
                "resource does not exist yet",
                resource=relative,
                expected_revision=expected_revision,
                actual_revision=None,
                hint="omit the expected revision when creating a new resource",
            )
        if message is not None and not message.strip():
            raise InvalidArgument("commit message must not be empty", resource=relative)

        self._validate(relative, content)
        recreated = self.store.is_tracked(relative)
        atomic_write(working, content)
        try:
            if recreated:
                update_state(
                    self.store, relative, content, len(read_index(self.store, relative))
                )
            else:
                self.store.add(relative)
        except BaseException:
            # This path did not exist before creation, so removing only this newly
            # created file is safe if tracking metadata could not be initialized.
            working.unlink(missing_ok=True)
            raise

        result: dict[str, Any] = {
            "resource": relative,
            "created": True,
            "written": True,
            "tracked": True,
            "committed": False,
        }
        if recreated:
            result["recreated"] = True
        if message is not None:
            result.update(self._commit_current(relative, message, author))
        return self._with_working_state(result, relative)

    def discard(
        self,
        resource: str | Path,
        force: bool = False,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        """Restore the latest committed content and, if a rename is pending,
        the latest committed path."""
        resource = self._select(resource)
        relative = self.store.require_tracked(resource)
        peeked = resource_state(self.store, relative).get("pending_rename")
        lock = (
            self._lock_pair(relative, peeked["from"])
            if peeked
            else resource_operation_lock(self.store, relative)
        )
        with lock:
            status = resource_state(self.store, relative)
            if status["state"] == "foreign" and not force:
                raise ForeignChange(
                    "refusing to discard a change made outside chronon",
                    resource=relative,
                    hint="pass force only if the external change may be lost",
                )
            if status["state"] != "foreign" or expected_revision is not None:
                self._check_working_revision(relative, status, expected_revision)
            commits = read_index(self.store, relative)
            if not commits:
                raise NothingToCommit(
                    "resource has no committed state to restore", resource=relative
                )
            if commits[-1].deleted:
                return self._discard_to_deleted(relative, status, commits[-1])
            pending = status.get("pending_rename")
            if (pending or {}).get("from") != (peeked or {}).get("from"):
                raise RevisionConflict(
                    "resource was renamed while discarding",
                    resource=relative,
                    hint="read the status again before retrying",
                )
            if pending:
                self._check_destination_free(pending["from"])
            latest = read_snapshot(self.store, relative, commits[-1])
            atomic_write(self.store.working_path(relative), latest)
            update_state(self.store, relative, latest, commits[-1].seq)
            final = relative
            if pending:
                self._relocate(relative, pending["from"], None, None)
                final = pending["from"]
            result: dict[str, Any] = {
                "resource": final,
                "discarded": True,
                "seq": commits[-1].seq,
            }
            if pending:
                result["restored_path"] = {"from": relative, "to": final}
            return self._with_working_state(result, final)

    def _discard_to_deleted(
        self, relative: str, status: dict[str, Any], latest: Commit
    ) -> dict[str, Any]:
        """Return a recreated file to its committed deletion by removing it."""
        if status["state"] == "deleted":
            raise NothingToCommit(
                "nothing to discard; the deletion is committed",
                resource=relative,
                latest_seq=latest.seq,
                hint="restore an earlier revision with rollback",
            )
        working = self.store.working_path(relative)
        working.unlink(missing_ok=True)
        update_state(self.store, relative, None, latest.seq)
        with suppress(OSError):
            self._prune_empty_parents(working.parent, self.store.root)
        return self._with_working_state(
            {"resource": relative, "discarded": True, "seq": latest.seq}, relative
        )

    def accept_foreign(
        self,
        resource: str | Path,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        resource = self._select(resource)
        relative = self.store.require_tracked(resource)
        with resource_operation_lock(self.store, relative):
            status = resource_state(self.store, relative)
            if expected_revision is not None:
                self._check_working_revision(relative, status, expected_revision)
            if status["state"] != "foreign":
                return self._with_working_state(
                    {
                        "resource": relative,
                        "accepted": False,
                        "reason": "not_foreign",
                    },
                    relative,
                )
            content = self._working_content(relative)
            self._validate(relative, content)
            update_state(self.store, relative, content, status["latest_seq"] or 0)
            return self._with_working_state(
                {"resource": relative, "accepted": True}, relative
            )

    def rollback(
        self,
        resource: str | Path,
        at: str | int,
        message: str,
        author: str | None = None,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        resource = self._select(resource)
        relative = self.store.require_tracked(resource)
        if not message.strip():
            raise InvalidArgument("commit message must not be empty", resource=relative)
        if str(at) == "working":
            raise InvalidRevspec("rollback target cannot be working", value="working")
        with resource_operation_lock(self.store, relative):
            status = resource_state(self.store, relative)
            if status["state"] == "foreign" and expected_revision is None:
                raise ForeignChange(
                    "refusing to overwrite a change made outside chronon",
                    resource=relative,
                    hint="read status and retry with expected_revision, or commit/accept "
                    "the external change",
                )
            self._check_working_revision(relative, status, expected_revision)
            commits = read_index(self.store, relative)
            resolved = resolve_revision(at, commits, relative)
            if resolved.commit is not None and resolved.commit.deleted:
                raise InvalidArgument(
                    "rollback target is a deletion revision",
                    resource=relative,
                    at=str(at),
                    hint="pick the revision before it to restore the file, or use "
                    "delete to remove it",
                )
            target, target_commit = self._content_at(relative, at)
            current = (
                None
                if status["working_hash"] is None
                else self._working_content(relative)
            )
            if (
                commits
                and target_commit
                and target_commit.content_hash == commits[-1].content_hash
            ):
                raise NothingToCommit(
                    "rollback target is identical to the latest commit",
                    resource=relative,
                    at=str(at),
                    latest_seq=commits[-1].seq,
                )
            if target == current:
                raise NothingToCommit(
                    "rollback target is already the working copy",
                    resource=relative,
                    at=str(at),
                )
            self._validate(relative, target)
            atomic_write(self.store.working_path(relative), target)
            commit = create_snapshot(
                self.store, relative, target, message, _author(author)
            )
            update_state(self.store, relative, target, commit.seq)
            result = {
                "resource": relative,
                "committed": True,
                "commit": commit.as_dict(),
                "restored_from": _commit_ref(str(at), target_commit),
            }
            return self._with_working_state(result, relative)

    def _dump(self, value: Any, resource: str) -> str:
        suffix = Path(resource).suffix.lower()
        if suffix == ".json":
            try:
                return json.dumps(value, ensure_ascii=False, indent=2) + "\n"
            except (TypeError, ValueError) as exc:
                raise InvalidArgument(
                    "value cannot be represented in JSON", resource=resource
                ) from exc
        if suffix in {".yaml", ".yml"}:
            return yaml.safe_dump(value, allow_unicode=True, sort_keys=False)
        if isinstance(value, str):
            return value
        raise FileError(
            "set/unset is supported only for YAML and JSON", resource=resource
        )

    def _typed_value(self, value: str, type_name: str | None) -> Any:
        try:
            if type_name is None:
                return yaml.safe_load(value)
            if type_name == "str":
                return value
            if type_name == "int":
                return int(value)
            if type_name == "float":
                return float(value)
            if type_name == "bool":
                lowered = value.lower()
                if lowered not in {"true", "false"}:
                    raise InvalidArgument(
                        "bool value must be true or false", value=value
                    )
                return lowered == "true"
            if type_name == "null":
                return None
            if type_name == "json":
                return json.loads(value)
        except (ValueError, json.JSONDecodeError, yaml.YAMLError) as exc:
            raise InvalidArgument(
                "value does not match the requested type", value=value, type=type_name
            ) from exc
        raise InvalidArgument("unknown value type", type=type_name)

    def set_value(
        self,
        resource: str | Path,
        path: str,
        value: str,
        type_name: str | None = None,
        message: str | None = None,
        author: str | None = None,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        resource = self._select(resource)
        relative = self.store.require_tracked(resource)
        self._reject_binary(relative, "a value path")
        with resource_operation_lock(self.store, relative):
            status = resource_state(self.store, relative)
            self._check_working_revision(relative, status, expected_revision)
            document = parse_content(self._working_content(relative), relative)
            updated = set_document_value(
                document, path, self._typed_value(value, type_name)
            )
            return self._write_current(
                relative,
                self._dump(updated, relative),
                message,
                author,
                status["working_revision"],
            )

    def unset_value(
        self,
        resource: str | Path,
        path: str,
        message: str | None = None,
        author: str | None = None,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        resource = self._select(resource)
        relative = self.store.require_tracked(resource)
        self._reject_binary(relative, "a value path")
        with resource_operation_lock(self.store, relative):
            status = resource_state(self.store, relative)
            self._check_working_revision(relative, status, expected_revision)
            document = parse_content(self._working_content(relative), relative)
            updated = unset_document_value(document, path)
            return self._write_current(
                relative,
                self._dump(updated, relative),
                message,
                author,
                status["working_revision"],
            )

    def path_history(
        self,
        resource: str | Path,
        path: str,
        since: str | None = None,
        until: str | None = None,
    ) -> dict[str, Any]:
        resource = self._select(resource)
        relative = self.store.require_tracked(resource)
        self._reject_binary(relative, "a value path")
        since_time = parse_time_filter(since)
        until_time = parse_time_filter(until)
        events: list[dict[str, Any]] = []
        previous: Any = MISSING
        for commit in read_index(self.store, relative):
            timestamp = datetime.fromisoformat(commit.timestamp)
            if until_time and timestamp > until_time:
                continue
            if commit.deleted:
                current = MISSING
            else:
                parsed = parse_content(
                    read_snapshot(self.store, relative, commit), relative
                )
                try:
                    current = get_value(parsed, path)
                except PathError:
                    current = MISSING
            if (
                previous is not MISSING
                and current is not MISSING
                and current == previous
            ):
                continue
            if previous is MISSING and current is MISSING:
                continue
            if previous is MISSING:
                operation = "added"
            elif current is MISSING:
                operation = "removed"
            else:
                operation = "modified"
            if since_time is None or timestamp >= since_time:
                event = {
                    "seq": commit.seq,
                    "timestamp": commit.timestamp,
                    "author": commit.author,
                    "message": commit.message,
                    "op": operation,
                }
                if current is not MISSING:
                    event["value"] = current
                events.append(event)
            previous = current
        return {"resource": relative, "path": path, "events": events}

    def validate(self, resource: str | Path) -> dict[str, Any]:
        resource = self._select(resource)
        relative = self.store.require_tracked(resource)
        if self.store.is_binary(relative):
            self._working_content(relative)  # still fail on a missing working copy
            return {"resource": relative, "valid": True, "issues": [], "binary": True}
        content = self._working_content(relative)
        issues = validate_content(content, relative, self._schema(relative))
        return {
            "resource": relative,
            "valid": not issues,
            "issues": [issue.as_dict() for issue in issues],
        }

    def register_schema(
        self, resource: str | Path, schema: dict[str, Any]
    ) -> dict[str, Any]:
        resource = self._select(resource)
        relative = self.store.require_tracked(resource)
        self._reject_binary(relative, "a schema")
        if not isinstance(schema, dict):
            raise FileError("schema must be a JSON object", resource=relative)
        content = json.dumps(schema, ensure_ascii=False, indent=2) + "\n"
        self._validate_schema_json(schema)
        with resource_operation_lock(self.store, relative):
            issues = validate_content(self._working_content(relative), relative, schema)
            if issues:
                raise ValidationFailed(
                    "current resource does not satisfy the schema",
                    resource=relative,
                    issues=[issue.as_dict() for issue in issues],
                )
            atomic_write(self._schema_path(relative), content)
        return {
            "resource": relative,
            "registered": True,
            "schema": str(self._schema_path(relative)),
        }

    @staticmethod
    def _validate_schema_json(schema: dict[str, Any]) -> None:
        from jsonschema import Draft202012Validator

        try:
            Draft202012Validator.check_schema(schema)
        except Exception as exc:
            raise FileError("invalid JSON Schema", detail=str(exc)) from exc
