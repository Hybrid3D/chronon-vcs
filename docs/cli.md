# CLI guide

Run `chronon COMMAND --help` for every option. Add `--json` to any command for
machine-readable output.

## Selecting a vault

```bash
chronon --vault knowledge status     # -v works too, before or after the subcommand
chronon set-vault knowledge          # pin this directory (writes .chronon-workspace)
chronon unset-vault
chronon read chronon://knowledge/notes.yml   # vault named inline in the resource
```

Without `--vault` or a pin, Chronon searches upward for `.chronon/config.toml`,
like Git, then falls back to a workspace pin. A `chronon://<vault>/<path>`
resource argument names its vault the same way `--vault` does — it works from
anywhere, even a directory with no cwd vault and no pin, and either one given
alongside a conflicting `--vault` (or another `chronon://` argument in the same
command) is rejected rather than silently resolved.

## Editing safely

Every mutation can take `--if-match <working_revision>`, obtained from a prior
`read --json` or `status --json`. It rejects the write if someone else changed
the file in between.

```bash
# Track and commit an existing file
chronon add config.yml
chronon commit config.yml -m "track initial configuration" --if-match '<rev>'

# Replace content (--content, --file, or --stdin)
chronon write note.md --content '# New text' -m "replace note" --if-match '<rev>'

# Read only lines 120-200 of a large file (also `show`; `120:` or `:40` work)
chronon read note.md --lines 120:200 --json

# Change part of a file (exact text, unique unless --replace-all; --if-match required)
chronon edit note.md --old 'launches in October' --new 'launches in November' \
  -m "move launch date" --if-match '<rev>'
# Several edits at once, all or none: --edits FILE (or - for stdin)
#   [{"old_text": "...", "new_text": "..."}, {"old_text": "...", "new_text": "", "replace_all": true}]

# Change one YAML/JSON value
chronon set config.yml --path servers.web.port --value 9090 --type int \
  -m "move web service to port 9090" --if-match '<rev>'
```

`write` also creates and tracks a missing file, and takes exactly one of
`-m MESSAGE` (commit now) or `--scratch` (save uncommitted until `commit`).
There is no staging area: one commit covers exactly one file and always needs a
message.

## File states

| State | Meaning |
|---|---|
| `untracked` | Tracked by Chronon but no commits yet |
| `clean` | Matches the latest commit |
| `dirty` | Changed through Chronon, not committed (`pending_delete` after `rm --scratch`) |
| `foreign` | Changed outside Chronon (e.g. an editor) |
| `missing` | Working file removed outside Chronon; nothing recorded yet |
| `deleted` | Deletion committed; history kept, hidden from `ls`/`list` without `--all` |

For a `foreign` change, either `commit` it as-is, `accept` it as a dirty
baseline to keep editing, or `discard --force` it to restore the last commit.

## Deleting files

```bash
chronon rm config/old.yml -m "retire legacy config" --if-match '<rev>'
chronon rm config/old.yml --scratch          # pending until `commit`; `discard` undoes it
chronon rm -r config/legacy -m "retire legacy configs"  # every tracked file below it
chronon ls --all                             # include deleted files
chronon log config/old.yml                   # the deletion is a revision: "(deleted)"
chronon rollback config/old.yml latest~1 -m "bring it back"
```

`rm` works like `git rm`: the file is removed and the deletion is committed as
a revision of that file's history, which is kept. Unlike git there is no
`--force`: only a `clean` file can be deleted, so commit or discard pending
changes first, and everything deleted can be restored. Reading a deleted file
fails with `resource_deleted`; read an earlier revision instead. Writing the
same path again (`write`, MCP `create_resource`) continues its history. A path
holding a deleted file cannot be the destination of `mv` or `cp`. Committing a
file that was removed outside Chronon (`missing`) records its deletion.

`rm -r DIR` deletes every tracked file below a directory, each with its own
deletion revision. It is all or nothing: it is refused, with nothing deleted,
if the directory holds a file Chronon does not track or any file `rm` would
refuse on its own; the error lists them. `--if-match` does not apply, and files
already deleted are left as they are.

## History and recovery

```bash
chronon log config.yml
chronon diff config.yml --from latest~1 --to latest
chronon show config.yml 1
chronon path-history config.yml servers.web.port
chronon rollback config.yml 1 -m "restore original settings" --if-match '<rev>'
chronon mv config.yml config/web.yml     # keeps identity and history
chronon mv -r config guides/config -m "reorganize"  # a whole directory
chronon cp config/web.yml web.example.yml  # new resource, records its origin
```

`rollback` adds a new commit; history is never rewritten.

`mv -r SRC DST` moves a directory: every tracked file below it keeps its id and
history, and gets its own rename revision (or a pending rename with
`--scratch`). It is all or nothing and does not merge: it is refused, with
nothing moved, if `SRC` holds untracked files, `DST` exists and is not an empty
directory, or (with `-m`) a file has uncommitted content. Files already deleted
keep their history at the old path.

Revisions can be `1`, `working`, `latest`, `latest~3`, `2026-08-01`,
`2026-08-01T13:30:00+09:00`, or `7d ago` / `3h ago` / `30m ago`. YAML and JSON
diffs are structural by default (`--format auto|structural|text|both`).

## Binary files

```bash
chronon add img/logo.png && chronon commit img/logo.png -m "add logo" --if-match '<rev>'
cp ~/new-logo.png img/logo.png                    # outside change: state `foreign`
chronon commit img/logo.png -m "new logo"
chronon write img/logo.png --file new.png -m "replace logo"
chronon show img/logo.png 1 -o old-logo.png       # or redirect: > old-logo.png
chronon diff img/logo.png --from 1 --to 2         # Binary files differ (A -> B bytes)
```

Files are text or binary by extension. Documents, data and source formats
(`.md`, `.yaml`, `.json`, `.csv`, `.py`, `.svg`, ...) and files with no
extension are text; any other extension is binary. Binary files are versioned
byte for byte like text, with history, rollback, rename and delete, but have no
text diff (only whether they changed and their sizes), no `--lines`, `edit`,
`set`/`unset` or schema, and are replaced only as a whole (`write --file` or
`--stdin`, not `--content`). `read`/`show` print a binary file's bytes when
stdout is redirected, write them to `-o FILE`, and otherwise show only its size
and hash. A vault can adjust the split in `.chronon/config.toml`:

```toml
[files]
text_extensions = [".tex2"]     # treat as text
binary_extensions = [".svg"]    # treat as binary (wins over text)
```

## Validation

```bash
chronon schema-register config.json --file config.schema.json
chronon validate config.json
```

Once a JSON Schema (2020-12) is registered, every Chronon write is validated
before the file is replaced.

## Vault registry

```bash
chronon init ~/Documents/knowledge --register knowledge
chronon add-vault work /path/to/initialized/repository
chronon list-vaults
chronon remove-vault work                     # removes the name only
chronon admin vault-path work                 # human-only: show storage path
chronon admin set-vault-path work /new/path   # human-only: repoint, moves nothing
```

The registry lives in `%APPDATA%\chronon\vaults.toml` on Windows and
`~/.config/chronon/vaults.toml` (or `$XDG_CONFIG_HOME`) elsewhere; override the
directory with `CHRONON_CONFIG_HOME`. `add-vault` never overwrites an existing
name with a different path.

`list-vaults` and MCP `list_vaults` hide physical paths. The `admin` group is
not exposed over MCP, and generated agent instructions forbid agents from
invoking it. This is an instruction, not an access-control boundary.

## Command reference

| Command | Purpose |
|---|---|
| `init [DIR]` | Initialize a repository, optionally `--register NAME` |
| `add FILE...` | Start tracking existing files |
| `status [FILE]`, `list`, `ls [DIR]` | Show states and tracked files (`--all` adds deleted ones) |
| `read FILE`, `show FILE REV` | Read working or historical content (`--lines A:B`, `-o FILE`) |
| `write FILE` | Replace (or create) content, optionally committing |
| `edit FILE` | Replace exact text spans in an existing file |
| `commit FILE` | Commit one working copy |
| `set` / `unset FILE` | Change a YAML/JSON path |
| `diff`, `log`, `path-history` | Inspect history |
| `mv`, `cp` | Rename or copy a resource |
| `rm FILE` | Delete a file and record the deletion |
| `rollback FILE REV` | Restore a revision as a new commit |
| `discard`, `accept` | Resolve uncommitted or foreign changes |
| `schema-register`, `validate` | JSON Schema validation |
| `agent-setup`, `agent-instructions` | Agent guidance ([details](agents.md)) |
| `add-vault`, `list-vaults`, `remove-vault` | Manage vault names |
| `set-vault`, `unset-vault` | Pin a workspace to a vault |
| `admin vault-path`, `admin set-vault-path` | Human-only registry administration |

Exit codes: `1` failed check, `3` lookup failure, `4` invalid arguments,
`5` nothing to commit, `6` protected foreign change, `7` missing/stale
precondition, `8` no state at the requested revision (including a deleted file). JSON errors include a
stable `error` code.
