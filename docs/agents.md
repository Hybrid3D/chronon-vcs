# Using Chronon with AI agents

Agents learn the Chronon workflow from the usage guide, then use the
`chronon-mcp` server (preferred) or the `chronon` CLI.

## Agent guidance

Print the guide as text and paste it into the agent's instructions or system
prompt:

```bash
chronon agent-instructions --vault knowledge [--allow-scratch]
```

The MCP equivalent is `get_agent_instructions`; an agent connected over MCP can
fetch it on its own. By default the text requires the agent to finish each
change with a commit; `--allow-scratch` also documents uncommitted scratch
writes.

The MCP tool `write_agent_instructions` writes the same guide to a
`CHRONON.md` and adds a pointer to it in the instruction files the client
loads (`CLAUDE.md`, `AGENTS.md`, ...). Generated content sits between
`<!-- chronon:... -->` markers, so writing it again refreshes it without
touching your own text.

## MCP server

`chronon-mcp` is a local stdio server that the client launches itself. Register
it with the absolute path from `command -v chronon-mcp`
(PowerShell: `(Get-Command chronon-mcp).Source`):

```bash
claude mcp add --transport stdio chronon -- "/absolute/path/to/chronon-mcp"   # Claude Code
codex mcp add chronon -- "/absolute/path/to/chronon-mcp"                      # Codex CLI
```

Generic client configuration:

```json
{ "mcpServers": { "chronon": { "command": "/absolute/path/to/chronon-mcp" } } }
```

Every tool accepts an optional `vault` name. Tools cover setup
(`list_vaults`, `add_vault`, `get_agent_instructions`, ...), reading
(`read_resource`, `status_resource`, `diff_resource`, `history_resource`, ...),
writing (`create_resource` (new files), `write_resource` (existing files), `edit_resource` (partial edits), `set_value`, `commit_resource`, `move_resource`, `delete_resource`, ...),
and recovery (`rollback_resource`, `discard_changes`, `accept_foreign`,
`validate_resource`). A result with an `error` field is a failed operation even
if the MCP call itself succeeded.

## What a well-behaved agent does

1. Uses MCP if available, otherwise the CLI, without mixing them in one change.
2. Uses the vault the user named and never guesses one.
3. Creates a new file with `create_resource` (no revision needed); for an
   existing file, reads first and keeps `working_revision`.
4. Passes it as `expected_revision` (MCP) or `--if-match` (CLI) when updating.
5. Checks the diff, validates, and commits with a meaningful message.
6. On `revision_conflict`, re-reads and reconciles instead of retrying.

For clients that do not load instruction files automatically, paste the
guide into the prompt, or attach `CHRONON.md` if one was written.

The generated rules are guidance for the agent, not a security boundary. An
agent with the same filesystem permissions as you can still reach the raw files.
