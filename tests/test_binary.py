import asyncio
import base64
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from chronon.api.operations import ChrononRepository, init_repository
from chronon.cli import app
from chronon.core.errors import BinaryResource, FileError, PreconditionRequired
from chronon.core.filetype import is_binary_path
from chronon.mcp_server import mcp

runner = CliRunner()

PNG_V1 = b"\x89PNG\r\n\x1a\n" + bytes(range(256))
PNG_V2 = b"\x89PNG\r\n\x1a\n" + bytes(reversed(range(256))) + b"\x00\xff"


@pytest.fixture
def repository(tmp_path: Path) -> ChrononRepository:
    init_repository(tmp_path)
    (tmp_path / "img").mkdir()
    (tmp_path / "img" / "logo.png").write_bytes(PNG_V1)
    repo = ChrononRepository(tmp_path)
    repo.add("img/logo.png")
    revision = repo.status("img/logo.png")["working_revision"]
    repo.commit("img/logo.png", "first logo", expected_revision=revision)
    return repo


def _bytes_at(repo: ChrononRepository, at: str = "working") -> bytes:
    result = repo.read("img/logo.png", at, "base64")
    assert result["encoding"] == "base64"
    return base64.b64decode(result["content"])


def test_extension_decides_text_or_binary() -> None:
    for text in ("a.md", "b.YAML", "c.json", "d.py", "Makefile", ".gitignore", "e.svg"):
        assert not is_binary_path(text), text
    for binary in ("a.png", "b.PDF", "c.zip", "d.tar.gz", "e.unknownext"):
        assert is_binary_path(binary), binary


def test_config_overrides_extension_lists() -> None:
    config = {
        "files": {"text_extensions": ["tex2", ".Foo"], "binary_extensions": [".svg"]}
    }
    assert not is_binary_path("a.tex2", config)
    assert not is_binary_path("a.foo", config)
    assert is_binary_path("a.svg", config)
    with pytest.raises(FileError):
        is_binary_path("a.png", {"files": {"text_extensions": ".tex"}})


def test_vault_config_is_honoured(tmp_path: Path) -> None:
    init_repository(tmp_path)
    config = tmp_path / ".chronon" / "config.toml"
    config.write_text(config.read_text() + '\n[files]\ntext_extensions = [".notes"]\n')
    (tmp_path / "a.notes").write_text("hello\n", newline="\n")
    repo = ChrononRepository(tmp_path)
    repo.add("a.notes")
    assert repo.read("a.notes")["content"] == "hello\n"
    assert repo.status("a.notes")["binary"] is False


def test_raw_read_of_binary_returns_metadata_only(repository) -> None:
    result = repository.read("img/logo.png")
    assert result["binary"] is True
    assert result["content"] is None
    assert result["size"] == len(PNG_V1)
    assert result["content_hash"].startswith("sha256:")
    assert result["working_revision"]
    assert _bytes_at(repository) == PNG_V1
    assert _bytes_at(repository, "1") == PNG_V1


def test_outside_change_is_committed_and_diffed_without_text(repository) -> None:
    path = repository.root / "img" / "logo.png"
    path.write_bytes(PNG_V2)
    status = repository.status("img/logo.png")
    assert status["state"] == "foreign"
    assert status["binary"] is True
    assert status["diff"] is None

    diff = repository.diff("img/logo.png")
    assert diff["binary"] is True
    assert diff["changed"] is True
    assert diff["size"] == {"from": len(PNG_V1), "to": len(PNG_V2)}
    assert "text" not in diff and "changes" not in diff

    commit = repository.commit("img/logo.png", "new logo")
    assert commit["commit"]["seq"] == 2
    assert repository.diff("img/logo.png")["changed"] is False
    assert repository.diff("img/logo.png", "1", "2")["changed"] is True
    assert _bytes_at(repository, "1") == PNG_V1
    assert _bytes_at(repository, "2") == PNG_V2


def test_rollback_restores_exact_bytes(repository) -> None:
    status = repository.status("img/logo.png")
    repository.write(
        "img/logo.png",
        PNG_V2,
        "v2",
        expected_revision=status["working_revision"],
    )
    repository.rollback("img/logo.png", "1", "back to v1")
    assert (repository.root / "img" / "logo.png").read_bytes() == PNG_V1
    assert len(repository.history("img/logo.png")["commits"]) == 3


def test_binary_takes_bytes_not_text(repository) -> None:
    revision = repository.status("img/logo.png")["working_revision"]
    with pytest.raises(BinaryResource):
        repository.write("img/logo.png", "not bytes", "x", expected_revision=revision)
    with pytest.raises(BinaryResource):
        repository.create("img/new.png", "text")
    created = repository.create("img/new.png", PNG_V2, "add icon")
    assert created["committed"] is True
    assert (repository.root / "img" / "new.png").read_bytes() == PNG_V2


def test_text_only_operations_reject_binary(repository) -> None:
    revision = repository.status("img/logo.png")["working_revision"]
    edit = [{"old_text": "PNG", "new_text": "GIF"}]
    with pytest.raises(BinaryResource):
        repository.edit("img/logo.png", edit, "x", expected_revision=revision)
    with pytest.raises(BinaryResource):
        repository.edit("img/logo.png", edit, "x")  # binary check comes first
    with pytest.raises(BinaryResource):
        repository.read("img/logo.png", start_line=1, end_line=2)
    with pytest.raises(BinaryResource):
        repository.read("img/logo.png", format="parsed")
    with pytest.raises(BinaryResource):
        repository.set_value("img/logo.png", "a", "1")
    with pytest.raises(BinaryResource):
        repository.unset_value("img/logo.png", "a")
    with pytest.raises(BinaryResource):
        repository.path_history("img/logo.png", "a")
    with pytest.raises(BinaryResource):
        repository.register_schema("img/logo.png", {"type": "object"})
    assert repository.validate("img/logo.png") == {
        "resource": "img/logo.png",
        "valid": True,
        "issues": [],
        "binary": True,
    }


def test_text_resources_still_accept_bytes_and_base64_reads(tmp_path: Path) -> None:
    init_repository(tmp_path)
    repo = ChrononRepository(tmp_path)
    repo.create("note.md", b"# hi\n", "start")
    assert repo.read("note.md")["content"] == "# hi\n"
    assert repo.read("note.md")["encoding"] == "utf-8"
    encoded = repo.read("note.md", format="base64")
    assert base64.b64decode(encoded["content"]) == b"# hi\n"
    assert encoded["binary"] is False
    with pytest.raises(PreconditionRequired):
        repo.edit("note.md", [{"old_text": "hi", "new_text": "yo"}], "x")


def test_mcp_round_trips_binary_as_base64(tmp_path: Path, monkeypatch) -> None:
    init_repository(tmp_path)
    monkeypatch.chdir(tmp_path)
    payload = base64.b64encode(PNG_V1).decode()

    _, created = asyncio.run(
        mcp.call_tool(
            "create_resource",
            {"resource": "a.png", "content_base64": payload, "message": "add"},
        )
    )
    assert created["committed"] is True, created

    _, read = asyncio.run(mcp.call_tool("read_resource", {"resource": "a.png"}))
    assert read["content"] is None and read["size"] == len(PNG_V1)
    _, read = asyncio.run(
        mcp.call_tool("read_resource", {"resource": "a.png", "format": "base64"})
    )
    assert base64.b64decode(read["content"]) == PNG_V1

    _, written = asyncio.run(
        mcp.call_tool(
            "write_resource",
            {
                "resource": "a.png",
                "content_base64": base64.b64encode(PNG_V2).decode(),
                "message": "update",
                "expected_revision": read["working_revision"],
            },
        )
    )
    assert written["committed"] is True, written
    assert (tmp_path / "a.png").read_bytes() == PNG_V2

    _, text = asyncio.run(
        mcp.call_tool("write_resource", {"resource": "a.png", "content": "x"})
    )
    assert text["error"] == "binary_resource"
    _, both = asyncio.run(
        mcp.call_tool(
            "create_resource",
            {"resource": "b.png", "content": "x", "content_base64": payload},
        )
    )
    assert both["error"] == "invalid_argument"
    _, neither = asyncio.run(mcp.call_tool("create_resource", {"resource": "b.png"}))
    assert neither["error"] == "invalid_argument"
    _, bad = asyncio.run(
        mcp.call_tool("create_resource", {"resource": "b.png", "content_base64": "@@"})
    )
    assert bad["error"] == "invalid_argument"


def test_cli_reads_writes_and_diffs_binary(
    repository, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.chdir(repository.root)
    source = tmp_path / "v2.png"
    source.write_bytes(PNG_V2)

    written = runner.invoke(
        app, ["write", "img/logo.png", "--file", str(source), "-m", "v2"]
    )
    assert written.exit_code == 0, written.output

    out = tmp_path / "old.png"
    shown = runner.invoke(app, ["show", "img/logo.png", "1", "-o", str(out)])
    assert shown.exit_code == 0, shown.output
    assert out.read_bytes() == PNG_V1
    assert f"Wrote {len(PNG_V1)} bytes" in shown.output

    piped = runner.invoke(app, ["read", "img/logo.png"])
    assert piped.exit_code == 0
    assert piped.stdout_bytes == PNG_V2

    as_json = runner.invoke(app, ["read", "img/logo.png", "--json"])
    assert json.loads(as_json.output)["content"] is None

    diff = runner.invoke(app, ["diff", "img/logo.png", "--from", "1", "--to", "2"])
    assert diff.exit_code == 0, diff.output
    assert (
        diff.output == f"Binary files differ ({len(PNG_V1)} -> {len(PNG_V2)} bytes)\n"
    )
    same = runner.invoke(app, ["diff", "img/logo.png"])
    assert same.output == "No changes\n"

    text = runner.invoke(app, ["write", "img/logo.png", "--content", "x", "-m", "bad"])
    assert text.exit_code == 4
    assert "binary" in text.output
