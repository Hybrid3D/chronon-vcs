import asyncio
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from chronon.api.operations import ChrononRepository, init_repository
from chronon.cli import app
from chronon.core.errors import (
    FileError,
    ForeignChange,
    InvalidArgument,
    NothingToCommit,
    PreconditionRequired,
    ResourceAlreadyTracked,
    ResourceDeleted,
    RevisionConflict,
)
from chronon.core.snapshot import Commit
from chronon.mcp_server import mcp

runner = CliRunner()

CONTENT = "servers:\n  web:\n    port: 8080\n"


@pytest.fixture
def repository(tmp_path: Path) -> ChrononRepository:
    init_repository(tmp_path)
    (tmp_path / "conf").mkdir()
    (tmp_path / "conf/web.yml").write_text(CONTENT, encoding="utf-8", newline="\n")
    repo = ChrononRepository(tmp_path)
    repo.add("conf/web.yml")
    revision = repo.read("conf/web.yml")["working_revision"]
    repo.commit("conf/web.yml", "initial", expected_revision=revision)
    return repo


def _revision(repo: ChrononRepository, resource: str = "conf/web.yml") -> str:
    return repo.status(resource)["working_revision"]


def _index(repo: ChrononRepository, resource: str = "conf/web.yml") -> list[dict]:
    index = repo.root / ".chronon/resources" / resource / "index.jsonl"
    return [json.loads(line) for line in index.read_text().splitlines()]


# ── committed deletion ───────────────────────────────────────────────────


def test_delete_with_message_records_a_deletion_revision(
    repository: ChrononRepository,
) -> None:
    resource_id = repository.status("conf/web.yml")["id"]

    result = repository.delete(
        "conf/web.yml", "retire web config", expected_revision=_revision(repository)
    )

    assert result["deleted"] is True
    assert result["committed"] is True
    assert result["commit"]["seq"] == 2
    assert result["commit"]["deleted"] is True
    assert "content_hash" not in result["commit"]
    assert result["state"] == "deleted"
    assert not (repository.root / "conf/web.yml").exists()
    # git removes directories a deletion leaves empty
    assert not (repository.root / "conf").exists()

    status = repository.status("conf/web.yml")
    assert status["state"] == "deleted"
    assert status["id"] == resource_id
    assert status["history_count"] == 2
    assert status["working_revision"].endswith(":deleted")

    commits = repository.history("conf/web.yml")["commits"]
    assert [c["message"] for c in commits] == ["retire web config", "initial"]
    assert commits[0]["deleted"] is True
    assert commits[0]["path"] == "conf/web.yml"
    assert "deleted" not in commits[1]
    assert _index(repository)[-1] == {k: v for k, v in commits[0].items()}
    # the snapshot of the deleted content stays in history
    snapshots = sorted(
        p.name for p in (repository.root / ".chronon/resources/conf/web.yml").iterdir()
    )
    assert snapshots == ["0001.yml", "index.jsonl", "resource.json", "state.json"]


def test_deleted_resource_is_hidden_from_listings_unless_asked(
    repository: ChrononRepository,
) -> None:
    repository.delete("conf/web.yml", "retire")

    assert repository.list_resources()["resources"] == []
    listed = repository.list_resources(include_deleted=True)["resources"]
    assert [(r["resource"], r["state"]) for r in listed] == [
        ("conf/web.yml", "deleted")
    ]

    assert repository.list_directory(".")["entries"] == []
    assert repository.list_directory(".", include_deleted=True)["entries"] == [
        {"name": "conf", "path": "conf", "type": "directory"}
    ]
    entries = repository.list_directory(
        "conf", include_status=True, include_deleted=True
    )["entries"]
    assert [(e["name"], e["state"]) for e in entries] == [("web.yml", "deleted")]


def test_reading_a_deleted_resource_points_at_earlier_revisions(
    repository: ChrononRepository,
) -> None:
    repository.delete("conf/web.yml", "retire")

    with pytest.raises(ResourceDeleted) as working:
        repository.read("conf/web.yml")
    assert "latest~1" in working.value.details["hint"]
    with pytest.raises(ResourceDeleted):
        repository.read("conf/web.yml", at="latest")
    assert repository.read("conf/web.yml", at="latest~1")["content"] == CONTENT
    with pytest.raises(ResourceDeleted):
        repository.validate("conf/web.yml")


@pytest.mark.parametrize(
    "action",
    [
        lambda r: r.write("conf/web.yml", "x: 1\n", "rewrite"),
        lambda r: r.set_value("conf/web.yml", "servers.web.port", "1", "int", "set"),
        lambda r: r.unset_value("conf/web.yml", "servers", "unset"),
        lambda r: r.edit(
            "conf/web.yml",
            [{"old_text": "8080", "new_text": "9090"}],
            "edit",
            expected_revision=_revision(r),
        ),
    ],
)
def test_updates_to_a_deleted_resource_are_refused(
    repository: ChrononRepository, action
) -> None:
    repository.delete("conf/web.yml", "retire")

    with pytest.raises(ResourceDeleted):
        action(repository)
    assert not (repository.root / "conf/web.yml").exists()
    assert repository.status("conf/web.yml")["state"] == "deleted"


def test_rollback_restores_a_deleted_resource_as_a_new_revision(
    repository: ChrononRepository,
) -> None:
    repository.delete("conf/web.yml", "retire")

    result = repository.rollback("conf/web.yml", "latest~1", "bring it back")

    assert result["commit"]["seq"] == 3
    assert result["restored_from"]["seq"] == 1
    assert result["state"] == "clean"
    assert (repository.root / "conf/web.yml").read_text() == CONTENT
    assert [c["message"] for c in repository.history("conf/web.yml")["commits"]] == [
        "bring it back",
        "retire",
        "initial",
    ]


def test_rollback_to_a_deletion_revision_is_refused(
    repository: ChrononRepository,
) -> None:
    repository.delete("conf/web.yml", "retire")
    repository.rollback("conf/web.yml", "1", "restore")

    with pytest.raises(InvalidArgument, match="deletion"):
        repository.rollback("conf/web.yml", "2", "delete again via rollback")
    assert repository.status("conf/web.yml")["state"] == "clean"


def test_create_on_a_deleted_path_continues_its_history(
    repository: ChrononRepository,
) -> None:
    resource_id = repository.status("conf/web.yml")["id"]
    repository.delete("conf/web.yml", "retire")

    created = repository.create("conf/web.yml", "fresh: true\n", "start over")

    assert created["created"] is True
    assert created["recreated"] is True
    assert created["commit"]["seq"] == 3
    assert created["state"] == "clean"
    status = repository.status("conf/web.yml")
    assert status["id"] == resource_id
    assert [c["message"] for c in repository.history("conf/web.yml")["commits"]] == [
        "start over",
        "retire",
        "initial",
    ]


def test_create_without_message_on_a_deleted_path_is_dirty_and_discardable(
    repository: ChrononRepository,
) -> None:
    repository.delete("conf/web.yml", "retire")

    created = repository.create("conf/web.yml", "fresh: true\n")
    assert created["state"] == "dirty"

    # the latest commit is the deletion, so discarding removes the file again
    discarded = repository.discard(
        "conf/web.yml", expected_revision=created["working_revision"]
    )
    assert discarded["state"] == "deleted"
    assert not (repository.root / "conf/web.yml").exists()

    with pytest.raises(NothingToCommit):
        repository.discard("conf/web.yml")


def test_put_on_a_deleted_path_recreates_it(repository: ChrononRepository) -> None:
    repository.delete("conf/web.yml", "retire")

    result = repository.put("conf/web.yml", "fresh: true\n", "start over")

    assert result["recreated"] is True
    assert result["commit"]["seq"] == 3


def test_a_file_reappearing_outside_chronon_is_foreign(
    repository: ChrononRepository,
) -> None:
    repository.delete("conf/web.yml", "retire")
    (repository.root / "conf").mkdir()
    (repository.root / "conf/web.yml").write_text(
        "hand: made\n", encoding="utf-8", newline="\n"
    )

    assert repository.status("conf/web.yml")["state"] == "foreign"
    committed = repository.commit("conf/web.yml", "adopt the hand-made file")
    assert committed["commit"]["seq"] == 3
    assert repository.status("conf/web.yml")["state"] == "clean"


def test_diff_shows_the_deletion_as_removing_everything(
    repository: ChrononRepository,
) -> None:
    repository.delete("conf/web.yml", "retire")

    removal = repository.diff("conf/web.yml", "latest~1", "latest")
    assert removal["to"]["deleted"] is True
    assert "deleted" not in removal["from"]
    assert [(c["op"], c["path"]) for c in removal["changes"]] == [
        ("removed", "servers")
    ]

    # the working copy agrees with the committed deletion
    assert repository.diff("conf/web.yml")["changes"] == []


def test_path_history_reports_the_value_removed_by_a_deletion(
    repository: ChrononRepository,
) -> None:
    repository.delete("conf/web.yml", "retire")
    repository.create("conf/web.yml", CONTENT, "start over")

    events = repository.path_history("conf/web.yml", "servers.web.port")["events"]
    assert [(e["seq"], e["op"]) for e in events] == [
        (1, "added"),
        (2, "removed"),
        (3, "added"),
    ]


# ── pending (scratch) deletion ───────────────────────────────────────────


def test_delete_without_message_is_pending_until_committed(
    repository: ChrononRepository,
) -> None:
    result = repository.delete("conf/web.yml")

    assert result["deleted"] is True
    assert result["committed"] is False
    assert result["state"] == "dirty"
    assert not (repository.root / "conf/web.yml").exists()
    status = repository.status("conf/web.yml")
    assert status["pending_delete"] is True
    assert status["history_count"] == 1
    # still listed: an uncommitted deletion is work in progress
    assert len(repository.list_resources()["resources"]) == 1

    pending = repository.diff("conf/web.yml")
    assert pending["to"]["deleted"] is True
    assert pending["changes"]

    with pytest.raises(PreconditionRequired):
        repository.commit("conf/web.yml", "retire")
    committed = repository.commit(
        "conf/web.yml", "retire", expected_revision=status["working_revision"]
    )
    assert committed["deleted"] is True
    assert committed["commit"]["seq"] == 2
    assert committed["state"] == "deleted"


def test_discard_undoes_a_pending_deletion(repository: ChrononRepository) -> None:
    pending = repository.delete("conf/web.yml")

    restored = repository.discard(
        "conf/web.yml", expected_revision=pending["working_revision"]
    )

    assert restored["state"] == "clean"
    assert (repository.root / "conf/web.yml").read_text() == CONTENT
    assert repository.status("conf/web.yml")["history_count"] == 1


def test_a_pending_deletion_blocks_writes_and_creation(
    repository: ChrononRepository,
) -> None:
    pending = repository.delete("conf/web.yml")

    with pytest.raises(ResourceDeleted, match="uncommitted deletion"):
        repository.write(
            "conf/web.yml", "x: 1\n", expected_revision=pending["working_revision"]
        )
    with pytest.raises(ResourceAlreadyTracked):
        repository.create("conf/web.yml", "x: 1\n")
    with pytest.raises(ResourceDeleted, match="uncommitted deletion"):
        repository.delete("conf/web.yml", "again")


# ── files removed outside chronon ────────────────────────────────────────


def test_committing_an_external_removal_records_a_deletion(
    repository: ChrononRepository,
) -> None:
    (repository.root / "conf/web.yml").unlink()
    assert repository.status("conf/web.yml")["state"] == "missing"

    committed = repository.commit("conf/web.yml", "removed by hand")

    assert committed["deleted"] is True
    assert repository.status("conf/web.yml")["state"] == "deleted"


def test_delete_accepts_a_file_already_removed_outside_chronon(
    repository: ChrononRepository,
) -> None:
    (repository.root / "conf/web.yml").unlink()

    result = repository.delete("conf/web.yml", "record removal")

    assert result["commit"]["deleted"] is True
    assert result["state"] == "deleted"


# ── preconditions: everything deleted stays restorable ───────────────────


def test_delete_refuses_uncommitted_changes(repository: ChrononRepository) -> None:
    repository.write(
        "conf/web.yml", "servers: {}\n", expected_revision=_revision(repository)
    )

    with pytest.raises(PreconditionRequired, match="uncommitted"):
        repository.delete(
            "conf/web.yml", "retire", expected_revision=_revision(repository)
        )
    assert (repository.root / "conf/web.yml").read_text() == "servers: {}\n"


def test_delete_refuses_a_foreign_change(repository: ChrononRepository) -> None:
    (repository.root / "conf/web.yml").write_text(
        "edited: 1\n", encoding="utf-8", newline="\n"
    )

    with pytest.raises(ForeignChange):
        repository.delete("conf/web.yml", "retire")
    assert (repository.root / "conf/web.yml").exists()


def test_delete_refuses_a_resource_without_commits(tmp_path: Path) -> None:
    init_repository(tmp_path)
    (tmp_path / "new.yml").write_text("a: 1\n", encoding="utf-8", newline="\n")
    repo = ChrononRepository(tmp_path)
    repo.add("new.yml")

    with pytest.raises(PreconditionRequired, match="no commits"):
        repo.delete("new.yml", "drop")
    assert (tmp_path / "new.yml").exists()


def test_delete_refuses_a_pending_rename(repository: ChrononRepository) -> None:
    repository.move("conf/web.yml", "conf/site.yml")

    with pytest.raises(PreconditionRequired):
        repository.delete(
            "conf/site.yml",
            "retire",
            expected_revision=_revision(repository, "conf/site.yml"),
        )
    assert (repository.root / "conf/site.yml").exists()


def test_delete_checks_the_expected_revision(repository: ChrononRepository) -> None:
    with pytest.raises(RevisionConflict):
        repository.delete("conf/web.yml", "retire", expected_revision="w9:stale")
    assert (repository.root / "conf/web.yml").exists()


def test_delete_twice_is_refused(repository: ChrononRepository) -> None:
    repository.delete("conf/web.yml", "retire")

    with pytest.raises(ResourceDeleted, match="is deleted"):
        repository.delete("conf/web.yml", "again")
    with pytest.raises(NothingToCommit):
        repository.commit("conf/web.yml", "again")


def test_empty_message_is_rejected(repository: ChrononRepository) -> None:
    with pytest.raises(InvalidArgument):
        repository.delete("conf/web.yml", "  ")
    assert (repository.root / "conf/web.yml").exists()


# ── move and copy around deleted paths ───────────────────────────────────


def test_move_and_copy_cannot_use_a_deleted_path(
    repository: ChrononRepository,
) -> None:
    (repository.root / "other.yml").write_text("o: 1\n", encoding="utf-8", newline="\n")
    repository.add("other.yml")
    repository.commit(
        "other.yml", "other", expected_revision=_revision(repository, "other.yml")
    )
    repository.delete("conf/web.yml", "retire")

    with pytest.raises(ResourceAlreadyTracked, match="deleted resource"):
        repository.move("other.yml", "conf/web.yml", "take the path")
    with pytest.raises(ResourceAlreadyTracked, match="deleted resource"):
        repository.copy("other.yml", "conf/web.yml")
    with pytest.raises(ResourceDeleted):
        repository.move("conf/web.yml", "revived.yml", "revive")
    with pytest.raises(ResourceDeleted):
        repository.copy("conf/web.yml", "revived.yml")


# ── atomicity ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("failing", ["create_deletion", "update_state"])
def test_delete_with_message_is_atomic(
    repository: ChrononRepository, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    from chronon.api import operations

    before_index = _index(repository)
    monkeypatch.setattr(
        operations,
        failing,
        lambda *a, **k: (_ for _ in ()).throw(FileError("boom")),
    )

    with pytest.raises(FileError, match="boom"):
        repository.delete("conf/web.yml", "retire")

    assert (repository.root / "conf/web.yml").read_text() == CONTENT
    status = repository.status("conf/web.yml")
    assert status["state"] == "clean"
    assert status["pending_delete"] is False
    assert _index(repository) == before_index
    names = sorted(
        p.name for p in (repository.root / ".chronon/resources/conf/web.yml").iterdir()
    )
    assert names == ["0001.yml", "index.jsonl", "resource.json", "state.json"]


# ── index format ─────────────────────────────────────────────────────────


def test_deletion_commit_round_trips_and_rejects_a_snapshot() -> None:
    value = {
        "seq": 2,
        "timestamp": "2026-12-09T00:00:00.000000Z",
        "author": "a",
        "message": "gone",
        "path": "x.yml",
        "deleted": True,
    }
    assert Commit.from_dict(value).as_dict() == value

    with pytest.raises(ValueError):
        Commit.from_dict({**value, "content_hash": "sha256:" + "0" * 64})
    with pytest.raises(ValueError):
        Commit.from_dict({**value, "deleted": "yes"})


# ── CLI and MCP ──────────────────────────────────────────────────────────


def test_cli_rm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert runner.invoke(app, ["init", "."]).exit_code == 0
    (tmp_path / "a.yml").write_text("k: 1\n", encoding="utf-8", newline="\n")
    assert runner.invoke(app, ["add", "a.yml"]).exit_code == 0
    revision = json.loads(runner.invoke(app, ["status", "a.yml", "--json"]).output)[
        "working_revision"
    ]
    committed = runner.invoke(
        app, ["commit", "a.yml", "-m", "init", "--if-match", revision]
    )
    assert committed.exit_code == 0, committed.output

    bare = runner.invoke(app, ["rm", "a.yml"])
    assert bare.exit_code != 0
    assert (tmp_path / "a.yml").exists()

    pending = runner.invoke(app, ["rm", "a.yml", "--scratch"])
    assert pending.exit_code == 0, pending.output
    assert "Deleted a.yml (uncommitted)" in pending.output
    status = json.loads(runner.invoke(app, ["status", "a.yml", "--json"]).output)
    assert status["pending_delete"] is True
    assert (
        runner.invoke(
            app, ["discard", "a.yml", "--if-match", status["working_revision"]]
        ).exit_code
        == 0
    )

    removed = runner.invoke(app, ["rm", "a.yml", "-m", "drop a"])
    assert removed.exit_code == 0, removed.output
    assert "[a.yml 2] drop a" in removed.output
    assert not (tmp_path / "a.yml").exists()

    log = runner.invoke(app, ["log", "a.yml"])
    assert "(deleted)" in log.output.splitlines()[0]

    assert runner.invoke(app, ["ls"]).output.strip() == ""
    assert "a.yml" in runner.invoke(app, ["ls", "--all"]).output
    assert "No tracked resources" in runner.invoke(app, ["list"]).output
    assert "deleted" in runner.invoke(app, ["list", "--all"]).output

    read = runner.invoke(app, ["read", "a.yml", "--json"])
    assert read.exit_code == 8
    assert json.loads(read.stderr)["error"] == "resource_deleted"

    again = runner.invoke(app, ["rm", "a.yml", "-m", "again"])
    assert again.exit_code == 8

    restored = runner.invoke(app, ["rollback", "a.yml", "latest~1", "-m", "restore"])
    assert restored.exit_code == 0, restored.output
    assert (tmp_path / "a.yml").read_text() == "k: 1\n"


def test_mcp_delete_resource(repository: ChrononRepository, monkeypatch) -> None:
    monkeypatch.chdir(repository.root)
    tools = {tool.name for tool in asyncio.run(mcp.list_tools())}
    assert "delete_resource" in tools

    _, result = asyncio.run(
        mcp.call_tool(
            "delete_resource",
            {
                "resource": "conf/web.yml",
                "message": "retire",
                "expected_revision": _revision(repository),
            },
        )
    )
    assert result["committed"] is True
    assert result["state"] == "deleted"

    _, listed = asyncio.run(mcp.call_tool("list_resources", {}))
    assert listed["resources"] == []
    _, listed = asyncio.run(mcp.call_tool("list_resources", {"include_deleted": True}))
    assert listed["resources"][0]["state"] == "deleted"

    _, again = asyncio.run(
        mcp.call_tool("delete_resource", {"resource": "conf/web.yml", "message": "x"})
    )
    assert again["error"] == "resource_deleted"


def test_a_binary_file_is_deleted_and_restored_byte_for_byte(tmp_path: Path) -> None:
    init_repository(tmp_path)
    repo = ChrononRepository(tmp_path)
    data = bytes(range(256))
    repo.create("img/logo.png", data, "add logo")

    deleted = repo.delete("img/logo.png", "drop logo")
    assert deleted["state"] == "deleted"
    assert not (tmp_path / "img").exists()

    removal = repo.diff("img/logo.png", "latest~1", "latest")
    assert removal["changed"] is True
    assert removal["size"] == {"from": 256, "to": 0}
    assert removal["to"]["deleted"] is True
    with pytest.raises(ResourceDeleted):
        repo.read("img/logo.png", format="base64")

    restored = repo.rollback("img/logo.png", "latest~1", "restore logo")
    assert restored["state"] == "clean"
    assert (tmp_path / "img/logo.png").read_bytes() == data
    assert repo.status("img/logo.png")["binary"] is True
