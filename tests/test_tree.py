"""Recursive move (mv -r) and delete (rm -r) of a directory of tracked files."""

import asyncio
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from chronon.api.operations import ChrononRepository, init_repository
from chronon.cli import app
from chronon.core.errors import (
    FileError,
    InvalidArgument,
    PreconditionRequired,
    ResourceAlreadyTracked,
    ResourceNotTracked,
)
from chronon.mcp_server import mcp

runner = CliRunner()

FILES = {
    "docs/a.yml": "a: 1\n",
    "docs/b.md": "# b\n",
    "docs/sub/c.json": '{"c": 1}\n',
}


def _write(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


@pytest.fixture
def repository(tmp_path: Path) -> ChrononRepository:
    init_repository(tmp_path)
    repo = ChrononRepository(tmp_path)
    for relative, content in FILES.items():
        _write(tmp_path, relative, content)
        repo.add(relative)
        revision = repo.status(relative)["working_revision"]
        repo.commit(relative, "initial", expected_revision=revision)
    _write(tmp_path, "keep.yml", "k: 1\n")
    repo.add("keep.yml")
    repo.commit(
        "keep.yml",
        "initial",
        expected_revision=repo.status("keep.yml")["working_revision"],
    )
    return repo


def _ids(repo: ChrononRepository) -> dict[str, str]:
    return {name: repo.status(name)["id"] for name in FILES}


def _tracked(repo: ChrononRepository) -> list[str]:
    return [item["resource"] for item in repo.list_resources()["resources"]]


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and "locks" not in path.parts
    }


# ── mv -r ────────────────────────────────────────────────────────────────


def test_move_tree_with_message_moves_every_file_with_its_history(
    repository: ChrononRepository,
) -> None:
    ids = _ids(repository)

    result = repository.move_tree("docs", "guides/docs", "reorganize")

    assert result["moved"] is True
    assert result["recursive"] is True
    assert (result["from"], result["to"]) == ("docs", "guides/docs")
    assert result["committed"] is True
    assert result["count"] == 3
    assert {item["to"] for item in result["items"]} == {
        "guides/docs/a.yml",
        "guides/docs/b.md",
        "guides/docs/sub/c.json",
    }
    assert not (repository.root / "docs").exists()
    for relative, content in FILES.items():
        moved = relative.replace("docs/", "guides/docs/", 1)
        assert (repository.root / moved).read_text() == content
        status = repository.status(moved)
        assert status["state"] == "clean"
        assert status["id"] == ids[relative]
        commits = repository.history(moved)["commits"]
        assert [c["message"] for c in commits] == ["reorganize", "initial"]
    assert sorted(_tracked(repository)) == [
        "guides/docs/a.yml",
        "guides/docs/b.md",
        "guides/docs/sub/c.json",
        "keep.yml",
    ]
    assert not (repository.root / ".chronon/resources/docs").exists()


def test_move_tree_without_message_leaves_pending_renames(
    repository: ChrononRepository,
) -> None:
    result = repository.move_tree("docs", "notes")

    assert result["committed"] is False
    for item in result["items"]:
        status = repository.status(item["to"])
        assert status["state"] == "dirty"
        assert status["pending_rename"] == {"from": item["from"], "to": item["to"]}

    # moving them on with a message commits the renames
    committed = repository.move_tree("notes", "guides", "settle")
    assert committed["committed"] is True
    assert repository.status("guides/a.yml")["state"] == "clean"
    assert repository.history("guides/a.yml")["commits"][0]["message"] == "settle"


def test_move_tree_back_to_the_committed_path_ends_clean(
    repository: ChrononRepository,
) -> None:
    repository.move_tree("docs", "notes")

    result = repository.move_tree("notes", "docs", "undo")

    assert result["committed"] is False
    assert {item["reason"] for item in result["items"]} == {"back_at_committed_path"}
    for relative in FILES:
        status = repository.status(relative)
        assert status["state"] == "clean"
        assert status["history_count"] == 1


def test_move_tree_into_an_empty_existing_directory(
    repository: ChrononRepository,
) -> None:
    (repository.root / "empty").mkdir()
    repository.move_tree("docs", "empty", "move in")
    assert (repository.root / "empty/sub/c.json").is_file()


def test_move_tree_refuses_a_non_empty_destination(
    repository: ChrononRepository,
) -> None:
    _write(repository.root, "other/x.txt", "x")
    before = _snapshot_tree(repository.root)

    with pytest.raises(FileError, match="already exists"):
        repository.move_tree("docs", "other", "merge")
    with pytest.raises(FileError, match="already exists"):
        repository.move_tree("docs", "keep.yml", "onto a file")

    assert _snapshot_tree(repository.root) == before


def test_move_tree_refuses_untracked_files_and_lists_them(
    repository: ChrononRepository,
) -> None:
    _write(repository.root, "docs/sub/stray.txt", "stray")
    before = _snapshot_tree(repository.root)

    with pytest.raises(PreconditionRequired) as error:
        repository.move_tree("docs", "guides", "reorganize")

    assert error.value.details["untracked"] == ["docs/sub/stray.txt"]
    assert _snapshot_tree(repository.root) == before


def test_move_tree_with_message_refuses_uncommitted_content(
    repository: ChrononRepository,
) -> None:
    revision = repository.status("docs/a.yml")["working_revision"]
    repository.write("docs/a.yml", "a: 2\n", expected_revision=revision)
    before = _snapshot_tree(repository.root)

    with pytest.raises(PreconditionRequired) as error:
        repository.move_tree("docs", "guides", "reorganize")

    blocked = error.value.details["blocked"]
    assert [entry["resource"] for entry in blocked] == ["docs/a.yml"]
    assert blocked[0]["state"] == "dirty"
    assert _snapshot_tree(repository.root) == before

    # a scratch move carries the uncommitted change along
    repository.move_tree("docs", "guides")
    assert (repository.root / "guides/a.yml").read_text() == "a: 2\n"


def test_move_tree_refuses_a_destination_holding_deleted_history(
    repository: ChrononRepository,
) -> None:
    repository.move("keep.yml", "guides/a.yml", "park")
    repository.delete("guides/a.yml", "drop")
    before = _snapshot_tree(repository.root)

    with pytest.raises(ResourceAlreadyTracked):
        repository.move_tree("docs", "guides", "reorganize")

    assert _snapshot_tree(repository.root) == before


def test_move_tree_leaves_committed_deletions_behind(
    repository: ChrononRepository,
) -> None:
    repository.delete("docs/b.md", "drop b")

    result = repository.move_tree("docs", "guides", "reorganize")

    assert {item["from"] for item in result["items"]} == {
        "docs/a.yml",
        "docs/sub/c.json",
    }
    assert repository.status("docs/b.md")["state"] == "deleted"


def test_move_tree_argument_errors(repository: ChrononRepository) -> None:
    with pytest.raises(InvalidArgument, match="into itself"):
        repository.move_tree("docs", "docs/inner", "x")
    with pytest.raises(InvalidArgument, match="same path"):
        repository.move_tree("docs", "docs/", "x")
    with pytest.raises(InvalidArgument, match="not a directory"):
        repository.move_tree("keep.yml", "moved", "x")
    with pytest.raises(InvalidArgument, match="root"):
        repository.move_tree(".", "moved", "x")
    with pytest.raises(ResourceNotTracked):
        repository.move_tree("nothing", "moved", "x")
    with pytest.raises(InvalidArgument, match="empty"):
        repository.move_tree("docs", "moved", "  ")


def test_move_tree_is_atomic(
    repository: ChrononRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chronon.api import operations

    repository.register_schema("docs/sub/c.json", {"type": "object"})
    before = _snapshot_tree(repository.root)
    real = operations.create_snapshot
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 3:
            raise FileError("boom")
        return real(*args, **kwargs)

    monkeypatch.setattr(operations, "create_snapshot", flaky)

    with pytest.raises(FileError, match="boom"):
        repository.move_tree("docs", "guides/docs", "reorganize")

    assert _snapshot_tree(repository.root) == before
    assert not (repository.root / "guides").exists()
    assert not (repository.root / ".chronon/resources/guides").exists()
    assert not (repository.root / ".chronon/schemas/guides").exists()
    for relative in FILES:
        status = repository.status(relative)
        assert status["state"] == "clean"
        assert status["history_count"] == 1


# ── rm -r ────────────────────────────────────────────────────────────────


def test_delete_tree_with_message_records_a_deletion_for_each_file(
    repository: ChrononRepository,
) -> None:
    result = repository.delete_tree("docs", "retire docs")

    assert result["deleted"] is True
    assert result["recursive"] is True
    assert result["directory"] == "docs"
    assert result["committed"] is True
    assert result["count"] == 3
    assert all(item["commit"]["deleted"] for item in result["items"])
    assert not (repository.root / "docs").exists()
    assert (repository.root / "keep.yml").exists()
    for relative in FILES:
        status = repository.status(relative)
        assert status["state"] == "deleted"
        assert status["history_count"] == 2
    assert _tracked(repository) == ["keep.yml"]

    # each file comes back with a rollback
    repository.rollback("docs/sub/c.json", "latest~1", "restore c")
    assert (repository.root / "docs/sub/c.json").read_text() == FILES["docs/sub/c.json"]


def test_delete_tree_without_message_is_pending(
    repository: ChrononRepository,
) -> None:
    result = repository.delete_tree("docs")

    assert result["committed"] is False
    for relative in FILES:
        status = repository.status(relative)
        assert status["state"] == "dirty"
        assert status["pending_delete"] is True
    revision = repository.status("docs/a.yml")["working_revision"]
    repository.discard("docs/a.yml", expected_revision=revision)
    assert (repository.root / "docs/a.yml").read_text() == FILES["docs/a.yml"]


def test_delete_tree_refuses_untracked_files(repository: ChrononRepository) -> None:
    _write(repository.root, "docs/notes.txt", "mine")
    before = _snapshot_tree(repository.root)

    with pytest.raises(PreconditionRequired) as error:
        repository.delete_tree("docs", "retire")

    assert error.value.details["untracked"] == ["docs/notes.txt"]
    assert _snapshot_tree(repository.root) == before


def test_delete_tree_refuses_files_that_cannot_be_deleted(
    repository: ChrononRepository,
) -> None:
    revision = repository.status("docs/b.md")["working_revision"]
    repository.write("docs/b.md", "# changed\n", expected_revision=revision)
    (repository.root / "docs/sub/c.json").write_text("{}\n")
    before = _snapshot_tree(repository.root)

    with pytest.raises(PreconditionRequired) as error:
        repository.delete_tree("docs", "retire")

    blocked = {entry["resource"]: entry for entry in error.value.details["blocked"]}
    assert set(blocked) == {"docs/b.md", "docs/sub/c.json"}
    assert blocked["docs/b.md"]["state"] == "dirty"
    assert blocked["docs/sub/c.json"]["error"] == "foreign_change"
    assert _snapshot_tree(repository.root) == before


def test_delete_tree_skips_files_already_deleted(
    repository: ChrononRepository,
) -> None:
    repository.delete("docs/b.md", "drop b")

    result = repository.delete_tree("docs", "retire")

    assert {item["resource"] for item in result["items"]} == {
        "docs/a.yml",
        "docs/sub/c.json",
    }
    assert repository.status("docs/b.md")["history_count"] == 2

    with pytest.raises(ResourceNotTracked):
        repository.delete_tree("docs", "again")


def test_delete_tree_is_atomic(
    repository: ChrononRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chronon.api import operations

    before = _snapshot_tree(repository.root)
    real = operations.create_deletion
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 3:
            raise FileError("boom")
        return real(*args, **kwargs)

    monkeypatch.setattr(operations, "create_deletion", flaky)

    with pytest.raises(FileError, match="boom"):
        repository.delete_tree("docs", "retire")

    assert _snapshot_tree(repository.root) == before
    for relative in FILES:
        status = repository.status(relative)
        assert status["state"] == "clean"
        assert status["history_count"] == 1


# ── CLI and MCP ──────────────────────────────────────────────────────────


def test_cli_mv_and_rm_recursive(
    repository: ChrononRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repository.root)

    file_flag = runner.invoke(app, ["mv", "keep.yml", "x", "-r", "-m", "m"])
    assert file_flag.exit_code != 0

    if_match = runner.invoke(
        app, ["mv", "docs", "guides", "-r", "-m", "m", "--if-match", "x"]
    )
    assert if_match.exit_code != 0

    moved = runner.invoke(app, ["mv", "-r", "docs", "guides", "-m", "reorganize"])
    assert moved.exit_code == 0, moved.output
    assert "Renamed docs/sub/c.json -> guides/sub/c.json (revision 2)" in moved.output
    assert "Moved docs/ -> guides/ (3 files)" in moved.output

    removed = runner.invoke(app, ["rm", "-r", "guides", "--scratch", "--json"])
    assert removed.exit_code == 0, removed.output
    payload = json.loads(removed.output)
    assert payload["count"] == 3
    assert payload["committed"] is False

    for item in payload["items"]:
        revision = runner.invoke(app, ["status", item["resource"], "--json"])
        assert json.loads(revision.output)["pending_delete"] is True


def test_mcp_recursive_move_and_delete(
    repository: ChrononRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repository.root)

    def call(name: str, arguments: dict) -> dict:
        result = asyncio.run(mcp.call_tool(name, arguments))
        content = result[0] if isinstance(result, tuple) else result
        return json.loads(content[0].text)

    moved = call(
        "move_resource",
        {
            "source": "docs",
            "destination": "guides",
            "message": "reorganize",
            "recursive": True,
        },
    )
    assert moved["count"] == 3, moved

    refused = call(
        "delete_resource",
        {
            "resource": "guides",
            "message": "x",
            "recursive": True,
            "expected_revision": "r",
        },
    )
    assert refused["error"] == "invalid_argument"

    deleted = call(
        "delete_resource",
        {"resource": "guides", "message": "retire", "recursive": True},
    )
    assert deleted["count"] == 3, deleted
    assert not (repository.root / "guides").exists()
