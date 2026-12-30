from __future__ import annotations

import base64
import json
import sys
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any

import typer
from typer.core import TyperGroup

from chronon import __version__
from chronon.api.operations import (
    ChrononRepository,
    add_vault,
    admin_set_vault_path,
    admin_vault_path,
    check_agent_instructions,
    get_agent_instructions,
    init_repository,
    list_vaults,
    remove_vault,
    set_vault,
    unset_vault,
    write_agent_instructions,
)
from chronon.core.errors import ChrononError, InvalidArgument
from chronon.core.text import encode_working_text, json_safe, read_working_text


def _normalize_vault_option(args: list[str]) -> list[str]:
    """Move global vault selectors ahead of the subcommand for Click parsing."""
    vault_args: list[str] = []
    remaining: list[str] = []
    index = 0
    while index < len(args):
        argument = args[index]
        if argument == "--":
            remaining.extend(args[index:])
            break
        if argument in {"--vault", "-v"}:
            vault_args.append(argument)
            if index + 1 < len(args):
                vault_args.append(args[index + 1])
                index += 2
                continue
        elif argument.startswith("--vault=") or (
            argument.startswith("-v") and len(argument) > 2
        ):
            vault_args.append(argument)
            index += 1
            continue
        else:
            remaining.append(argument)
        index += 1
    return [*vault_args, *remaining]


class ChrononGroup(TyperGroup):
    """Typer group whose global vault option is accepted on either side."""

    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:
        return super().parse_args(ctx, _normalize_vault_option(args))


app = typer.Typer(
    cls=ChrononGroup,
    no_args_is_help=True,
    help="Document-oriented local history indexed by time.",
)
admin_app = typer.Typer(
    no_args_is_help=True,
    help="Human administrator commands. AI agents must not invoke this group.",
)
app.add_typer(admin_app, name="admin")

VAULT_HELP = (
    "Registered vault name (see 'chronon list-vaults'). Resolved from the "
    "global per-user registry instead of the current directory."
)

VAULT_OPTION = typer.Option(
    None,
    "--vault",
    "-v",
    help=VAULT_HELP,
)
_ACTIVE_VAULT: ContextVar[str | None] = ContextVar("chronon_active_vault", default=None)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"chronon {__version__}")
        raise typer.Exit()


@app.callback()
def configure_cli(
    vault: str | None = VAULT_OPTION,
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        help="Print the installed version and exit.",
        is_eager=True,
        callback=_version_callback,
    ),
) -> None:
    """Configure global options for the command being run."""
    _ACTIVE_VAULT.set(vault)


def _active_vault() -> str | None:
    return _ACTIVE_VAULT.get()


def _agent_setup_verb(value: dict[str, Any]) -> str:
    if value.get("created"):
        return "Created"
    return "Updated" if value.get("updated") else "Unchanged"


def _echo_skipped_rules(value: dict[str, Any]) -> None:
    for rule in value.get("skipped", []):
        typer.echo(f"chronon: not allowlisted, an existing deny rule wins: {rule}")


def _echo_agent_setup_check(value: dict[str, Any]) -> None:
    entries = [value, *value.get("links", [])]
    if "permissions" in value:
        entries.append(value["permissions"])
    for entry in entries:
        suffix = f" -> {entry['references']}" if "references" in entry else ""
        typer.echo(f"{entry['status']:<8} {entry['path']}{suffix}")
    if "permissions" in value:
        _echo_skipped_rules(value["permissions"])
    if not value["current"]:
        typer.echo(
            "chronon: agent instructions are out of date; "
            "run 'chronon agent-setup' to refresh them",
            err=True,
        )


def _echo_agent_setup_result(value: dict[str, Any]) -> None:
    if value.get("created"):
        typer.echo(f"Created {value['path']}")
    elif value.get("updated"):
        typer.echo(f"Updated {value['path']}")
    else:
        typer.echo(f"{value['path']} is already up to date")
    for link in value.get("links", []):
        verb = _agent_setup_verb(link)
        typer.echo(f"{verb} {link['path']} -> {link['references']}")
    granted = value.get("permissions")
    if granted:
        if granted["updated"]:
            count = len(granted["added"])
            verb = _agent_setup_verb(granted)
            typer.echo(f"{verb} {granted['path']} (+{count} chronon rules)")
        else:
            typer.echo(f"{granted['path']} already allows the chronon commands")
        _echo_skipped_rules(granted)


def _format_commit_time(value: str | None) -> str:
    """ISO 타임스탬프를 `ls -l`의 mtime 칸처럼 고정폭으로 줄인다. 커밋이 없으면 `-`."""
    if not value:
        return "-"
    try:
        return datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return value[:16]


def _echo_path_change(value: dict[str, Any]) -> bool:
    """Print a `renamed: old -> new` line for a diff that spans a `chronon mv`."""
    change = value.get("path_change")
    if change and change.get("changed"):
        typer.echo(f"renamed: {change['from']} -> {change['to']}")
        return True
    return False


def _echo_text(text: str, *, nl: bool) -> None:
    """Print document/diff text, staying byte-exact for non-UTF-8 content.

    ``read``/``show``/``diff`` can carry bytes that are not valid UTF-8 (kept as
    surrogateescape code points). ``typer.echo`` would raise on those, so write
    straight to the stdout buffer when it is available.
    """
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is None:
        typer.echo(text, nl=nl)
        return
    buffer.write(encode_working_text(text))
    if nl:
        buffer.write(b"\n")
    buffer.flush()


def _emit(value: Any, json_output: bool = False) -> None:
    if json_output:
        typer.echo(
            json.dumps(json_safe(value), ensure_ascii=False, indent=2, default=str)
        )
        return
    if isinstance(value, str):
        _echo_text(value, nl=bool(value) and not value.endswith("\n"))
        return
    if not isinstance(value, dict):
        typer.echo(value)
        return
    if {"root", "mode", "created"} <= value.keys():
        verb = "Initialized" if value["created"] else "Already initialized"
        typer.echo(f"{verb} {value['root']} ({value['mode']})")
        vault = value.get("vault")
        if vault:
            typer.echo(f"Registered vault {vault['name']} -> {vault['path']}")
    elif "commit" in value and "resource" in value:
        commit = value["commit"]
        typer.echo(f"[{value['resource']} {commit['seq']}] {commit['message']}")
    elif value.get("binary") is True and "changed" in value:
        renamed = _echo_path_change(value)
        size = value["size"]
        if value["changed"]:
            typer.echo(f"Binary files differ ({size['from']} -> {size['to']} bytes)")
        elif not renamed:
            typer.echo("No changes")
    elif "output" in value and "size" in value:
        typer.echo(f"Wrote {value['size']} bytes to {value['output']}")
    elif "changes" in value:
        renamed = _echo_path_change(value)
        for change in value["changes"]:
            marker = {"added": "+", "removed": "-", "modified": "~"}[change["op"]]
            if change["op"] == "modified":
                detail = f"{change['old']!r} -> {change['new']!r}"
            else:
                detail = repr(change.get("new", change.get("old")))
            typer.echo(f"{marker} {change['path']}: {detail}")
        if not value["changes"] and not renamed:
            typer.echo("No changes")
        if value.get("text"):
            _echo_text(value["text"], nl=not value["text"].endswith("\n"))
    elif "text" in value:
        renamed = _echo_path_change(value)
        if value["text"]:
            _echo_text(value["text"], nl=not value["text"].endswith("\n"))
        elif not renamed:
            typer.echo("No changes")
    elif "commits" in value:
        for commit in value["commits"]:
            marker = "  (deleted)" if commit.get("deleted") else ""
            typer.echo(
                f"commit {commit['seq']}  {commit['timestamp']}  "
                f"{commit['author']}{marker}"
            )
            typer.echo(f"    {commit['message']}")
        if not value["commits"]:
            typer.echo("No commits")
    elif "vaults" in value:
        vaults = value["vaults"]
        for entry in vaults:
            typer.echo(entry["name"])
        if not vaults:
            typer.echo("No registered vaults")
    elif value.get("checked"):
        _echo_agent_setup_check(value)
    elif "path" in value and "updated" in value:
        _echo_agent_setup_result(value)
    elif "resources" in value:
        resources = value["resources"]
        for item in resources:
            if "state" in item:
                count = item.get("history_count", 0)
                latest = item.get("latest_commit_at") or "-"
                typer.echo(
                    f"{item['state']:<9} {item['resource']}  commits={count}  last={latest}"
                )
            else:
                typer.echo(item.get("resource", str(item)))
        if not resources:
            typer.echo("No tracked resources")
    elif "entries" in value:
        # `ls -l` 과 같은 자리(권한/링크수/오너/크기/mtime/이름) 감각으로 고정폭 배치한다:
        # state(권한 자리) · history_count(링크수 자리, 우측정렬) · 마지막 커밋 시각(mtime 자리) · 이름.
        for entry in value["entries"]:
            suffix = "/" if entry["type"] == "directory" else ""
            if "state" in entry:
                state = (
                    "scratch"
                    if entry["state"] in {"dirty", "untracked"}
                    else entry["state"]
                )
                count = entry.get("history_count", 0)
                when = _format_commit_time(entry.get("latest_commit_at"))
                typer.echo(
                    f"{state:<9} {count:>3}  {when:<16}  {entry['name']}{suffix}"
                )
            else:
                typer.echo(f"{entry['name']}{suffix}")
    elif value.get("recursive"):
        _echo_tree_result(value)
    elif value.get("deleted") is True and "resource" in value:
        typer.echo(
            f"Deleted {value['resource']} (uncommitted): commit to record the "
            "deletion, or discard to restore it"
        )
    elif "state" in value and "resource" in value:
        count = value.get("history_count", 0)
        latest = value.get("latest_commit_at") or "-"
        typer.echo(
            f"{value['state']:<9} {value['resource']}  commits={count}  last={latest}"
        )
        if value.get("id"):
            typer.echo(f"          id={value['id']}")
    elif value.get("moved"):
        typer.echo(
            f"Renamed {value['from']} -> {value['to']} "
            f"(id {value['id']}, {value['history_count']} commits)"
        )
        if value.get("committed"):
            typer.echo(f"Committed revision {value['commit']['seq']}")
        elif value.get("reason") == "no_history":
            typer.echo("No commits yet; nothing to record")
        else:
            typer.echo("Uncommitted (dirty): commit to record the rename")
    elif value.get("copied"):
        typer.echo(
            f"Copied {value['from']} -> {value['to']} "
            f"(id {value['id']}, from {value['source_id']}@{value['source_revision']})"
        )
    elif value.get("created") and value.get("written"):
        typer.echo(f"Created {value['resource']}")
    elif "resource" in value:
        typer.echo(f"Updated {value['resource']}")
    else:
        typer.echo(
            json.dumps(json_safe(value), ensure_ascii=False, indent=2, default=str)
        )


def _echo_tree_result(value: dict[str, Any]) -> None:
    """Human output of a recursive mv / rm."""
    # Without a message nothing is committed and no item says why.
    pending = not value["committed"] and not any(
        item.get("reason") for item in value["items"]
    )
    for item in value["items"]:
        if value.get("moved"):
            line = f"Renamed {item['from']} -> {item['to']}"
        else:
            line = f"Deleted {item['resource']}"
        if item.get("commit"):
            line += f" (revision {item['commit']['seq']})"
        elif item.get("reason") == "no_history":
            line += " (no commits yet)"
        typer.echo(line)
    count = value["count"]
    noun = "file" if count == 1 else "files"
    if value.get("moved"):
        summary = f"Moved {value['from']}/ -> {value['to']}/ ({count} {noun})"
    else:
        summary = f"Deleted {value['directory']}/ ({count} {noun})"
    if pending:
        summary += ": uncommitted, commit each file or discard to undo"
    typer.echo(summary)


def _run(
    action: Any,
    json_output: bool = False,
    exit_code: Any = None,
) -> None:
    """Run `action`, print its result, and map domain failures to exit codes.

    `exit_code` optionally derives a non-zero status from a *successful* result,
    for read-only commands whose answer is itself pass/fail.
    """
    try:
        value = action()
        _emit(value, json_output)
    except ChrononError as exc:
        if json_output:
            typer.echo(
                json.dumps(exc.as_dict(), ensure_ascii=False, indent=2), err=True
            )
        else:
            typer.echo(f"chronon: {exc.message}", err=True)
            for key, value in exc.details.items():
                typer.echo(f"  {key}: {value}", err=True)
        raise typer.Exit(exc.exit_code) from exc
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        if json_output:
            typer.echo(
                json.dumps(
                    {"error": "invalid_argument", "message": str(exc)},
                    ensure_ascii=False,
                    indent=2,
                ),
                err=True,
            )
        else:
            typer.echo(f"chronon: {exc}", err=True)
        raise typer.Exit(4) from exc
    except OSError as exc:
        if json_output:
            typer.echo(
                json.dumps(
                    {"error": "file_error", "message": str(exc)},
                    ensure_ascii=False,
                    indent=2,
                ),
                err=True,
            )
        else:
            typer.echo(f"chronon: {exc}", err=True)
        raise typer.Exit(3) from exc
    if exit_code is not None:
        status = exit_code(value)
        if status:
            raise typer.Exit(status)


@app.command("init")
def init_command(
    directory: Path = typer.Argument(Path("."), help="Directory to initialize."),
    mode: str = typer.Option(
        "manual", "--mode", help="Commit mode (manual; auto is planned)."
    ),
    register: str | None = typer.Option(
        None,
        "--register",
        help="Also register this directory as a named vault (see 'chronon add-vault').",
    ),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(
        lambda: init_repository(directory, mode, register),
        json_output,
    )


@app.command("add-vault")
def add_vault_command(
    name: str = typer.Argument(..., help="Name to register the vault under."),
    directory: Path = typer.Argument(
        Path("."), help="Chronon repository root (already 'chronon init'-ed)."
    ),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(lambda: add_vault(name, directory), json_output)


@app.command("list-vaults")
def list_vaults_command(json_output: bool = typer.Option(False, "--json")) -> None:
    """List registered vault names."""
    _run(lambda: list_vaults(), json_output)


@admin_app.command("vault-path")
def admin_vault_path_command(
    name: str = typer.Argument(..., help="Registered vault name."),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Show a vault's physical storage path for the human administrator."""

    def action() -> Any:
        result = admin_vault_path(name)
        return result if json_output else result["path"]

    _run(action, json_output)


@admin_app.command("set-vault-path")
def admin_set_vault_path_command(
    name: str = typer.Argument(
        ..., metavar="NAME", help="Existing registered vault name."
    ),
    directory: Path = typer.Argument(
        ...,
        metavar="PATH",
        help="New storage path, pointing to an initialized Chronon repository root.",
    ),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Change a vault's registered storage path; never move files or history."""

    def action() -> Any:
        result = admin_set_vault_path(name, directory)
        if json_output:
            return result
        if result["updated"]:
            return (
                f"Updated vault {name}: {result['previous_path']} -> {result['path']}"
            )
        return f"Vault {name} already points to {result['path']}"

    _run(action, json_output)


@app.command("remove-vault")
def remove_vault_command(
    name: str, json_output: bool = typer.Option(False, "--json")
) -> None:
    _run(lambda: remove_vault(name), json_output)


@app.command("set-vault")
def set_vault_command(
    name: str = typer.Argument(
        ..., help="Registered vault name (see 'chronon list-vaults')."
    ),
    directory: Path = typer.Argument(
        Path("."), help="Workspace directory to pin (default: current directory)."
    ),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Pin a directory tree to a vault, so plain 'chronon' commands there
    resolve it without --vault. Writes .chronon-workspace; see 'unset-vault'."""
    _run(lambda: set_vault(name, directory), json_output)


@app.command("unset-vault")
def unset_vault_command(
    directory: Path = typer.Argument(
        Path("."), help="Workspace directory to unpin (default: current directory)."
    ),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Remove a directory's vault pin written by 'chronon set-vault'."""
    _run(lambda: unset_vault(directory), json_output)


@app.command()
def add(
    resources: list[str] = typer.Argument(..., help="Files to begin tracking."),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(
        lambda: {
            "resources": [
                ChrononRepository(vault=_active_vault()).add(resource)
                for resource in resources
            ]
        },
        json_output,
    )


@app.command()
def commit(
    resource: str,
    message: str = typer.Option(..., "--message", "-m"),
    author: str | None = typer.Option(None, "--author"),
    expected_revision: str | None = typer.Option(None, "--if-match"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(
        lambda: ChrononRepository(vault=_active_vault()).commit(
            resource, message, author, expected_revision
        ),
        json_output,
    )


@app.command("mv")
def move_command(
    source: str,
    destination: str,
    scratch: bool = typer.Option(
        False, "--scratch", help="Rename without creating a commit."
    ),
    message: str | None = typer.Option(None, "--message", "-m"),
    author: str | None = typer.Option(None, "--author"),
    expected_revision: str | None = typer.Option(None, "--if-match"),
    recursive: bool = typer.Option(
        False,
        "--recursive",
        "-r",
        help="Move a directory: every tracked file below it, as one operation.",
    ),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Rename a tracked file, keeping its full history and id.

    With -r, move a directory: each tracked file below it keeps its id and
    history. Refused if the directory holds untracked files or the destination
    already exists; nothing moves unless everything can.
    """

    def action() -> dict[str, Any]:
        if int(scratch) + int(message is not None) != 1:
            raise InvalidArgument("choose exactly one of --scratch or --message")
        repository = ChrononRepository(vault=_active_vault())
        if recursive:
            if expected_revision is not None:
                raise InvalidArgument("--if-match does not apply to a recursive move")
            return repository.move_tree(source, destination, message, author)
        return repository.move(source, destination, message, author, expected_revision)

    _run(action, json_output)


app.command("move", hidden=True)(move_command)


@app.command("cp")
def copy_command(
    source: str,
    destination: str,
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Copy a tracked file to a new path as a fresh resource.

    The copy gets a new id and its history starts at revision 0; its descriptor
    records the source id and the source revision it was copied from.
    """
    _run(
        lambda: ChrononRepository(vault=_active_vault()).copy(source, destination),
        json_output,
    )


app.command("copy", hidden=True)(copy_command)


@app.command("rm")
def remove_command(
    resource: str,
    scratch: bool = typer.Option(
        False, "--scratch", help="Delete without creating a commit."
    ),
    message: str | None = typer.Option(None, "--message", "-m"),
    author: str | None = typer.Option(None, "--author"),
    expected_revision: str | None = typer.Option(None, "--if-match"),
    recursive: bool = typer.Option(
        False,
        "--recursive",
        "-r",
        help="Delete every tracked file below a directory, as one operation.",
    ),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Delete a tracked file and record the deletion, keeping its history.

    Only a clean file can be deleted, so it can always be restored with
    'chronon rollback <path> latest~1'. Recreating the path continues its
    history. With -r, delete a directory: refused if it holds untracked files
    or any file that could not be deleted on its own; nothing is deleted
    unless everything can be.
    """

    def action() -> dict[str, Any]:
        if int(scratch) + int(message is not None) != 1:
            raise InvalidArgument("choose exactly one of --scratch or --message")
        repository = ChrononRepository(vault=_active_vault())
        if recursive:
            if expected_revision is not None:
                raise InvalidArgument("--if-match does not apply to a recursive delete")
            return repository.delete_tree(resource, message, author)
        return repository.delete(resource, message, author, expected_revision)

    _run(action, json_output)


@app.command("diff")
def diff_command(
    resource: str,
    from_ref: str = typer.Option("latest", "--from"),
    to_ref: str = typer.Option("working", "--to"),
    format: str = typer.Option("auto", "--format"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(
        lambda: ChrononRepository(vault=_active_vault()).diff(
            resource, from_ref, to_ref, format
        ),
        json_output,
    )


def _history(
    resource: str,
    limit: int | None,
    since: str | None,
    until: str | None,
    author: str | None,
    vault: str | None,
    json_output: bool,
) -> None:
    _run(
        lambda: ChrononRepository(vault=vault).history(
            resource, limit, since, until, author
        ),
        json_output,
    )


@app.command("log")
def log_command(
    resource: str,
    limit: int | None = typer.Option(None, "--limit", "-n"),
    since: str | None = typer.Option(None, "--since"),
    until: str | None = typer.Option(None, "--until"),
    author: str | None = typer.Option(None, "--author"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _history(resource, limit, since, until, author, _active_vault(), json_output)


@app.command("history", hidden=True)
def history_command(
    resource: str,
    limit: int | None = typer.Option(None, "--limit", "-n"),
    since: str | None = typer.Option(None, "--since"),
    until: str | None = typer.Option(None, "--until"),
    author: str | None = typer.Option(None, "--author"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _history(resource, limit, since, until, author, _active_vault(), json_output)


@app.command()
def status(
    resource: str | None = typer.Argument(None),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(
        lambda: (
            ChrononRepository(vault=_active_vault()).status(resource)
            if resource
            else ChrononRepository(vault=_active_vault()).list_resources()
        ),
        json_output,
    )


ALL_OPTION = typer.Option(
    False, "--all", "-a", help="Also show resources whose deletion is committed."
)


@app.command("list")
def list_command(
    include_deleted: bool = ALL_OPTION,
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(
        lambda: ChrononRepository(vault=_active_vault()).list_resources(
            include_deleted
        ),
        json_output,
    )


LINES_OPTION = typer.Option(
    None,
    "--lines",
    help="Only lines START:END (1-based, inclusive; either side may be omitted).",
)


def _line_range(lines: str | None) -> tuple[int | None, int | None]:
    if lines is None:
        return None, None
    start, sep, end = lines.partition(":")
    try:
        if not sep:
            return int(start), int(start)
        return (int(start) if start else None, int(end) if end else None)
    except ValueError as exc:
        raise InvalidArgument("--lines must look like START:END", lines=lines) from exc


OUTPUT_OPTION = typer.Option(
    None,
    "--output",
    "-o",
    help="Write the content's exact bytes to this file instead of printing it.",
)


def _read_action(
    resource: str,
    at: str,
    parsed: bool,
    lines: str | None,
    output: Path | None,
    json_output: bool,
) -> Any:
    """Shared body of `read` and `show`.

    Text prints as before. A binary file's bytes go to ``--output`` or to a
    redirected stdout; on a terminal only its size and hash are shown.
    """
    if output is not None and parsed:
        raise InvalidArgument("--output writes raw bytes; drop --parsed")
    repository = ChrononRepository(vault=_active_vault())
    result = repository.read(
        resource, at, "parsed" if parsed else "raw", *_line_range(lines)
    )
    if parsed:
        return result
    binary = bool(result.get("binary"))
    if output is None and (json_output or (binary and sys.stdout.isatty())):
        if binary and not json_output:
            return (
                f"{result['resource']}: binary file, {result['size']} bytes "
                f"({result['content_hash']}); use --output FILE or redirect stdout\n"
            )
        return result
    if output is None and not binary:
        return result["content"]
    if binary:
        encoded = repository.read(resource, at, "base64")["content"]
        data = base64.b64decode(encoded)
    else:
        data = encode_working_text(result["content"])
    if output is None:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
        return ""
    output.write_bytes(data)
    return {"resource": result["resource"], "output": str(output), "size": len(data)}


@app.command("read")
def read_command(
    resource: str,
    at: str = typer.Option("working", "--at"),
    parsed: bool = typer.Option(False, "--parsed"),
    lines: str | None = LINES_OPTION,
    output: Path | None = OUTPUT_OPTION,
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(
        lambda: _read_action(resource, at, parsed, lines, output, json_output),
        json_output,
    )


def _list_directory(
    directory: str,
    long_output: bool,
    include_deleted: bool,
    json_output: bool,
) -> None:
    _run(
        lambda: ChrononRepository(vault=_active_vault()).list_directory(
            directory, long_output, include_deleted
        ),
        json_output,
    )


LONG_OUTPUT_OPTION = typer.Option(
    False,
    "--long",
    "-l",
    help=(
        "Add columns: state, revision count, last commit time, name "
        "(like `ls -l`'s mode/nlink/mtime, but self-describing here in --help)."
    ),
)


@app.command("ls")
def ls_command(
    directory: str = typer.Argument(".", help="Directory to list."),
    long_output: bool = LONG_OUTPUT_OPTION,
    include_deleted: bool = ALL_OPTION,
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """List immediate entries that contain Chronon-managed files."""
    _list_directory(directory, long_output, include_deleted, json_output)


@app.command("show")
def show_command(
    resource: str,
    revision: str,
    parsed: bool = typer.Option(False, "--parsed"),
    lines: str | None = LINES_OPTION,
    output: Path | None = OUTPUT_OPTION,
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(
        lambda: _read_action(resource, revision, parsed, lines, output, json_output),
        json_output,
    )


def _read_stdin_bytes() -> bytes:
    buffer = getattr(sys.stdin, "buffer", None)
    raw = buffer.read() if buffer is not None else sys.stdin.read()
    return raw if isinstance(raw, bytes) else encode_working_text(raw)


def _read_stdin_text() -> str:
    return _read_stdin_bytes().decode("utf-8", "surrogateescape")


@app.command()
def write(
    resource: str,
    content: str | None = typer.Option(None, "--content"),
    file: Path | None = typer.Option(None, "--file"),
    stdin: bool = typer.Option(False, "--stdin"),
    scratch: bool = typer.Option(
        False, "--scratch", help="Save without creating a commit."
    ),
    message: str | None = typer.Option(None, "--message", "-m"),
    author: str | None = typer.Option(None, "--author"),
    expected_revision: str | None = typer.Option(None, "--if-match"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    def action() -> dict[str, Any]:
        sources = sum(
            item is not None and item is not False for item in (content, file, stdin)
        )
        if sources != 1:
            raise InvalidArgument("choose exactly one of --content, --file, or --stdin")
        modes = int(scratch) + int(message is not None)
        if modes != 1:
            raise InvalidArgument("choose exactly one of --scratch or --message")
        # File and stdin input stay bytes, so a binary resource can take them.
        value: str | bytes
        if file is not None:
            value = file.read_bytes()
        elif stdin:
            value = _read_stdin_bytes()
        else:
            value = content or ""
        return ChrononRepository(vault=_active_vault()).put(
            resource, value, message, author, expected_revision
        )

    _run(action, json_output)


@app.command()
def edit(
    resource: str,
    old: list[str] | None = typer.Option(
        None, "--old", help="Exact text to replace (repeat, paired with --new)."
    ),
    new: list[str] | None = typer.Option(
        None, "--new", help="Replacement for the matching --old."
    ),
    replace_all: bool = typer.Option(
        False, "--replace-all", help="Replace every occurrence of each --old."
    ),
    edits_file: str | None = typer.Option(
        None,
        "--edits",
        help="JSON list of {old_text, new_text, replace_all}; '-' reads stdin.",
    ),
    scratch: bool = typer.Option(
        False, "--scratch", help="Save without creating a commit."
    ),
    message: str | None = typer.Option(None, "--message", "-m"),
    author: str | None = typer.Option(None, "--author"),
    expected_revision: str | None = typer.Option(None, "--if-match"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    def action() -> dict[str, Any]:
        olds, news = old or [], new or []
        if bool(olds or news) == (edits_file is not None):
            raise InvalidArgument("choose exactly one of --old/--new or --edits")
        modes = int(scratch) + int(message is not None)
        if modes != 1:
            raise InvalidArgument("choose exactly one of --scratch or --message")
        if edits_file is not None:
            if replace_all:
                raise InvalidArgument(
                    "--replace-all applies to --old/--new; set replace_all per "
                    "edit in --edits"
                )
            text = (
                _read_stdin_text()
                if edits_file == "-"
                else read_working_text(Path(edits_file))
            )
            edits = json.loads(text)
        else:
            if len(olds) != len(news):
                raise InvalidArgument("each --old needs exactly one --new")
            edits = [
                {"old_text": o, "new_text": n, "replace_all": replace_all}
                for o, n in zip(olds, news, strict=True)
            ]
        return ChrononRepository(vault=_active_vault()).edit(
            resource, edits, message, author, expected_revision
        )

    _run(action, json_output)


@app.command("set")
def set_command(
    resource: str,
    path: str = typer.Option(..., "--path"),
    value: str = typer.Option(..., "--value"),
    type_name: str | None = typer.Option(None, "--type"),
    message: str | None = typer.Option(None, "--message", "-m"),
    author: str | None = typer.Option(None, "--author"),
    expected_revision: str | None = typer.Option(None, "--if-match"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(
        lambda: ChrononRepository(vault=_active_vault()).set_value(
            resource, path, value, type_name, message, author, expected_revision
        ),
        json_output,
    )


@app.command("unset")
def unset_command(
    resource: str,
    path: str = typer.Option(..., "--path"),
    message: str | None = typer.Option(None, "--message", "-m"),
    author: str | None = typer.Option(None, "--author"),
    expected_revision: str | None = typer.Option(None, "--if-match"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(
        lambda: ChrononRepository(vault=_active_vault()).unset_value(
            resource, path, message, author, expected_revision
        ),
        json_output,
    )


@app.command("path-history")
def path_history_command(
    resource: str,
    path: str,
    since: str | None = typer.Option(None, "--since"),
    until: str | None = typer.Option(None, "--until"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(
        lambda: ChrononRepository(vault=_active_vault()).path_history(
            resource, path, since, until
        ),
        json_output,
    )


@app.command()
def rollback(
    resource: str,
    revision: str,
    message: str = typer.Option(..., "--message", "-m"),
    author: str | None = typer.Option(None, "--author"),
    expected_revision: str | None = typer.Option(None, "--if-match"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(
        lambda: ChrononRepository(vault=_active_vault()).rollback(
            resource, revision, message, author, expected_revision
        ),
        json_output,
    )


@app.command()
def discard(
    resource: str,
    force: bool = typer.Option(False, "--force"),
    expected_revision: str | None = typer.Option(None, "--if-match"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(
        lambda: ChrononRepository(vault=_active_vault()).discard(
            resource, force, expected_revision
        ),
        json_output,
    )


@app.command("accept")
def accept_command(
    resource: str,
    expected_revision: str | None = typer.Option(None, "--if-match"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(
        lambda: ChrononRepository(vault=_active_vault()).accept_foreign(
            resource, expected_revision
        ),
        json_output,
    )


@app.command()
def validate(
    resource: str,
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(
        lambda: ChrononRepository(vault=_active_vault()).validate(resource),
        json_output,
    )


@app.command("schema-register")
def schema_register(
    resource: str,
    file: Path = typer.Option(..., "--file"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(
        lambda: ChrononRepository(vault=_active_vault()).register_schema(
            resource, json.loads(file.read_text(encoding="utf-8"))
        ),
        json_output,
    )


@app.command("agent-setup")
def agent_setup_command(
    directory: Path = typer.Argument(
        Path("."),
        metavar="[PATH]",
        help="Directory in which to create or refresh CHRONON.md.",
    ),
    link: list[str] = typer.Option(
        None,
        "--link",
        metavar="FILE",
        help=(
            "Instruction file that should point at CHRONON.md (repeatable). "
            "Default: every known agent file present, else AGENTS.md."
        ),
    ),
    no_link: bool = typer.Option(
        False,
        "--no-link",
        help="Write CHRONON.md only; leave instruction files untouched.",
    ),
    permissions: bool = typer.Option(
        False,
        "--permissions",
        help=(
            "Also allowlist the recoverable chronon commands in "
            ".claude/settings.local.json, so Claude Code stops asking for them."
        ),
    ),
    check: bool = typer.Option(
        False,
        "--check",
        help=(
            "Write nothing; report whether CHRONON.md and its pointers are "
            "current and exit 1 if anything would change."
        ),
    ),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Write or refresh external AI guidance for using Chronon.

    The destination defaults to the current directory and does not need to be
    inside a vault. With --vault, every example is specialized for that named
    vault.

    CHRONON.md is not a filename AI clients load by themselves, so a short
    pointer block is also written into the instruction files they do load
    (CLAUDE.md, AGENTS.md, ...). Safe to re-run: only the marked Chronon blocks
    are updated.

    With --permissions, Claude Code's local settings also gain an allowlist for
    the chronon commands whose effects are recoverable. With --check nothing is
    written; the command reports whether a refresh is needed and exits 1 when
    it is.
    """

    def targets() -> list[str] | None:
        if no_link and link:
            raise InvalidArgument("--link cannot be combined with --no-link")
        return list(link) if link else None

    def generate() -> dict[str, Any]:
        return write_agent_instructions(
            directory,
            vault=_active_vault(),
            link=not no_link,
            link_targets=targets(),
            permissions=permissions,
        )

    def inspect() -> dict[str, Any]:
        return check_agent_instructions(
            directory,
            vault=_active_vault(),
            link=not no_link,
            link_targets=targets(),
            permissions=permissions,
        )

    if check:
        _run(inspect, json_output, exit_code=lambda value: 0 if value["current"] else 1)
        return
    _run(
        generate,
        json_output,
    )


@app.command("agent-instructions")
def agent_instructions_command(
    allow_scratch: bool = typer.Option(
        False,
        "--allow-scratch",
        help=(
            "Include uncommitted scratch writes as an action this agent may "
            "take. Omitted by default, so the returned guidance always finishes "
            "a change with a commit."
        ),
    ),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Print the Chronon usage guide for AI agents as text, writing nothing.

    Unlike `agent-setup`, this does not touch the filesystem: the guide is
    printed to stdout so it can be piped into another instruction file or
    pasted directly into an agent's own instructions. With --vault, every
    example is specialized for that named vault.
    """

    def action() -> Any:
        text = get_agent_instructions(
            vault=_active_vault(), allow_scratch=allow_scratch
        )
        if json_output:
            return {"instructions": text, "allow_scratch": allow_scratch}
        return text

    _run(action, json_output)


def main() -> None:
    app(prog_name="chronon")


if __name__ == "__main__":
    main()
