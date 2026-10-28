import asyncio
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from chronon.api.operations import ChrononRepository, init_repository
from chronon.cli import app
from chronon.core.errors import (
    EditMismatch,
    ForeignChange,
    InvalidArgument,
    PreconditionRequired,
    RevisionConflict,
    ValidationFailed,
)
from chronon.mcp_server import mcp

NOTE = "# Plan\n\nThe pilot launches in October.\n\n## Risks\n\n- budget\n- budget\n"

runner = CliRunner()


@pytest.fixture
def repository(tmp_path: Path) -> ChrononRepository:
    init_repository(tmp_path)
    repo = ChrononRepository(tmp_path)
    repo.create("note.md", NOTE, message="initial")
    return repo


def _rev(repository: ChrononRepository, resource: str = "note.md") -> str:
    return repository.read(resource)["working_revision"]


def _working(repository: ChrononRepository, resource: str = "note.md") -> str:
    return repository.read(resource)["content"]


def test_edit_replaces_one_span_and_commits(repository: ChrononRepository) -> None:
    result = repository.edit(
        "note.md",
        [{"old_text": "in October", "new_text": "in November"}],
        message="move launch",
        expected_revision=_rev(repository),
    )

    assert result["committed"] is True
    assert result["commit"]["seq"] == 2
    assert result["replacements"] == [1]
    assert result["state"] == "clean"
    assert _working(repository) == NOTE.replace("in October", "in November")


def test_edit_applies_edits_in_order(repository: ChrononRepository) -> None:
    repository.edit(
        "note.md",
        [
            {"old_text": "October", "new_text": "November"},
            {"old_text": "in November", "new_text": "on November 3"},
        ],
        message="exact date",
        expected_revision=_rev(repository),
    )

    assert "The pilot launches on November 3.\n" in _working(repository)


def test_edit_replace_all(repository: ChrononRepository) -> None:
    result = repository.edit(
        "note.md",
        [{"old_text": "- budget\n", "new_text": "- schedule\n", "replace_all": True}],
        message="rename risk",
        expected_revision=_rev(repository),
    )

    assert result["replacements"] == [2]
    assert "budget" not in _working(repository)


def test_edit_scratch_leaves_resource_dirty(repository: ChrononRepository) -> None:
    result = repository.edit(
        "note.md",
        [{"old_text": "October", "new_text": "November"}],
        expected_revision=_rev(repository),
    )

    assert result["committed"] is False
    assert result["state"] == "dirty"


@pytest.mark.parametrize(
    ("old_text", "matches"),
    [("not in the file", 0), ("- budget\n", 2), ("aa", 2)],
)
def test_edit_mismatch_writes_nothing(
    repository: ChrononRepository, old_text: str, matches: int
) -> None:
    if old_text == "aa":
        # Overlapping occurrences are ambiguous too, not "the first one".
        repository.write(
            "note.md", "aaa\n", message="aaa", expected_revision=_rev(repository)
        )
    before = _working(repository)
    revision = _rev(repository)

    with pytest.raises(EditMismatch) as excinfo:
        repository.edit(
            "note.md",
            [{"old_text": old_text, "new_text": "x"}],
            message="nope",
            expected_revision=revision,
        )

    assert excinfo.value.details["matches"] == matches
    assert _working(repository) == before
    assert _rev(repository) == revision


def test_edit_is_all_or_nothing(repository: ChrononRepository) -> None:
    revision = _rev(repository)

    with pytest.raises(EditMismatch) as excinfo:
        repository.edit(
            "note.md",
            [
                {"old_text": "October", "new_text": "November"},
                {"old_text": "October", "new_text": "December"},
            ],
            message="second edit no longer matches",
            expected_revision=revision,
        )

    assert excinfo.value.details["edit_index"] == 1
    assert _working(repository) == NOTE
    assert repository.history("note.md")["commits"][0]["seq"] == 1


def test_edit_requires_expected_revision_even_when_clean(
    repository: ChrononRepository,
) -> None:
    assert repository.status("note.md")["state"] == "clean"

    with pytest.raises(PreconditionRequired):
        repository.edit(
            "note.md",
            [{"old_text": "October", "new_text": "November"}],
            message="blind edit",
        )

    assert _working(repository) == NOTE


def test_edit_rejects_a_stale_revision_even_if_old_text_still_matches(
    repository: ChrononRepository,
) -> None:
    stale = _rev(repository)
    repository.edit(
        "note.md",
        [{"old_text": "# Plan", "new_text": "# Launch plan"}],
        message="someone else edits another part",
        expected_revision=stale,
    )
    current = _working(repository)

    with pytest.raises(RevisionConflict):
        repository.edit(
            "note.md",
            [{"old_text": "October", "new_text": "November"}],
            message="based on a stale read",
            expected_revision=stale,
        )

    assert _working(repository) == current


def test_edit_refuses_foreign_changes(
    repository: ChrononRepository, tmp_path: Path
) -> None:
    (tmp_path / "note.md").write_text(NOTE + "edited elsewhere\n", encoding="utf-8")

    with pytest.raises(ForeignChange):
        repository.edit(
            "note.md",
            [{"old_text": "October", "new_text": "November"}],
            message="edit",
            expected_revision=_rev(repository),
        )


def test_edit_result_is_validated(tmp_path: Path) -> None:
    init_repository(tmp_path)
    repository = ChrononRepository(tmp_path)
    repository.create("config.yml", "port: 8080\nhost: web\n", message="initial")

    with pytest.raises(ValidationFailed):
        repository.edit(
            "config.yml",
            [{"old_text": "host: web", "new_text": "host: [web"}],
            message="break yaml",
            expected_revision=_rev(repository, "config.yml"),
        )

    assert _working(repository, "config.yml") == "port: 8080\nhost: web\n"


@pytest.mark.parametrize(
    "edits",
    [
        [],
        [{"old_text": "", "new_text": "x"}],
        [{"old_text": "October", "new_text": "October"}],
        [{"old_text": "October"}],
        [{"old_text": "October", "new_text": "x", "replace_all": "yes"}],
    ],
)
def test_edit_rejects_malformed_edits(
    repository: ChrononRepository, edits: list
) -> None:
    with pytest.raises(InvalidArgument):
        repository.edit(
            "note.md", edits, message="bad", expected_revision=_rev(repository)
        )


def test_mcp_edit_resource(repository: ChrononRepository, monkeypatch) -> None:
    monkeypatch.chdir(repository.root)
    args = {
        "resource": "note.md",
        "edits": [{"old_text": "October", "new_text": "November"}],
        "message": "move launch",
        "expected_revision": _rev(repository),
    }

    _, result = asyncio.run(mcp.call_tool("edit_resource", args))
    _, again = asyncio.run(mcp.call_tool("edit_resource", args))

    assert result["committed"] is True
    assert result["replacements"] == [1]
    assert again["error"] == "revision_conflict"
    assert "November" in _working(repository)


def test_mcp_edit_resource_reports_mismatch(
    repository: ChrononRepository, monkeypatch
) -> None:
    monkeypatch.chdir(repository.root)

    _, result = asyncio.run(
        mcp.call_tool(
            "edit_resource",
            {
                "resource": "note.md",
                "edits": [{"old_text": "- budget\n", "new_text": "- time\n"}],
                "message": "ambiguous",
                "expected_revision": _rev(repository),
            },
        )
    )

    assert result["error"] == "edit_mismatch"
    assert result["matches"] == 2
    assert "hint" in result


def test_cli_edit_with_old_new_and_edits_file(
    repository: ChrononRepository, monkeypatch
) -> None:
    monkeypatch.chdir(repository.root)

    edited = runner.invoke(
        app,
        [
            "edit",
            "note.md",
            "--old",
            "October",
            "--new",
            "November",
            "-m",
            "move launch",
            "--if-match",
            _rev(repository),
            "--json",
        ],
    )
    assert edited.exit_code == 0, edited.output
    assert json.loads(edited.output)["committed"] is True

    edits = [{"old_text": "budget", "new_text": "time", "replace_all": True}]
    batched = runner.invoke(
        app,
        ["edit", "note.md", "--edits", "-", "-m", "rename risk"]
        + ["--if-match", _rev(repository), "--json"],
        input=json.dumps(edits),
    )
    assert batched.exit_code == 0, batched.output
    assert json.loads(batched.output)["replacements"] == [2]
    assert _working(repository) == NOTE.replace("October", "November").replace(
        "budget", "time"
    )

    missing = runner.invoke(
        app,
        ["edit", "note.md", "--old", "absent", "--new", "x", "-m", "nope"]
        + ["--if-match", _rev(repository), "--json"],
    )
    assert missing.exit_code == 4
    assert json.loads(missing.output)["error"] == "edit_mismatch"

    unpinned = runner.invoke(
        app, ["edit", "note.md", "--old", "time", "--new", "x", "-m", "blind"]
    )
    assert unpinned.exit_code == 7


LINES = "one\ntwo\nthree\nfour\n"


@pytest.mark.parametrize(
    ("content", "start", "end", "window", "lines"),
    [
        (LINES, 2, 3, "two\nthree\n", (2, 3, 4)),
        (LINES, 3, None, "three\nfour\n", (3, 4, 4)),
        (LINES, None, 1, "one\n", (1, 1, 4)),
        (LINES, 4, 99, "four\n", (4, 4, 4)),
        ("one\ntwo", 2, 2, "two", (2, 2, 2)),
        ("one\r\ntwo\r\n", 1, 1, "one\r\n", (1, 1, 2)),
        ("one\n\n\nfour\n", 2, 3, "\n\n", (2, 3, 4)),
    ],
)
def test_read_line_range(
    tmp_path: Path,
    content: str,
    start: int | None,
    end: int | None,
    window: str,
    lines: tuple[int, int, int],
) -> None:
    init_repository(tmp_path)
    repository = ChrononRepository(tmp_path)
    repository.create("lines.txt", content, message="initial")

    result = repository.read("lines.txt", start_line=start, end_line=end)

    assert result["content"] == window
    assert result["lines"] == dict(
        zip(("start_line", "end_line", "total_lines"), lines, strict=True)
    )
    assert result["working_revision"] == _rev(repository, "lines.txt")


def test_read_line_range_of_a_past_revision(repository: ChrononRepository) -> None:
    repository.write(
        "note.md", "replaced\n", message="replace", expected_revision=_rev(repository)
    )

    result = repository.read("note.md", at="1", start_line=3, end_line=3)

    assert result["content"] == "The pilot launches in October.\n"
    assert result["revision"]["seq"] == 1


@pytest.mark.parametrize(
    ("start", "end", "format"),
    [(0, 1, "raw"), (3, 2, "raw"), (99, None, "raw"), (1, 2, "parsed")],
)
def test_read_rejects_bad_line_ranges(
    repository: ChrononRepository, start: int, end: int | None, format: str
) -> None:
    with pytest.raises(InvalidArgument):
        repository.read("note.md", format=format, start_line=start, end_line=end)


def test_ranged_read_revision_is_valid_for_edit(
    repository: ChrononRepository, monkeypatch
) -> None:
    monkeypatch.chdir(repository.root)
    _, window = asyncio.run(
        mcp.call_tool(
            "read_resource", {"resource": "note.md", "start_line": 3, "end_line": 3}
        )
    )
    assert window["content"] == "The pilot launches in October.\n"
    assert window["lines"]["total_lines"] == 8

    _, edited = asyncio.run(
        mcp.call_tool(
            "edit_resource",
            {
                "resource": "note.md",
                "edits": [{"old_text": window["content"], "new_text": "Delayed.\n"}],
                "message": "delay",
                "expected_revision": window["working_revision"],
            },
        )
    )

    assert edited["committed"] is True
    assert _working(repository) == NOTE.replace(
        "The pilot launches in October.\n", "Delayed.\n"
    )


def test_cli_read_and_show_lines(repository: ChrononRepository, monkeypatch) -> None:
    monkeypatch.chdir(repository.root)

    assert runner.invoke(app, ["read", "note.md", "--lines", "1:1"]).output == (
        "# Plan\n"
    )
    assert runner.invoke(app, ["read", "note.md", "--lines", "7:"]).output == (
        "- budget\n- budget\n"
    )
    assert runner.invoke(app, ["show", "note.md", "1", "--lines", "3"]).output == (
        "The pilot launches in October.\n"
    )
    bad = runner.invoke(app, ["read", "note.md", "--lines", "a:b"])
    assert bad.exit_code == 4
