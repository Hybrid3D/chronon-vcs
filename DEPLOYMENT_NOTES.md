# Deployment notes

This file records release decisions that should remain explicit instead of being
silently guessed during preparation. It is not an end-user guide.

## Recommended direction already applied

- Keep the package distribution name `chronon-vcs` and the executable name
  `chronon`; changing either now would create avoidable upgrade ambiguity.
- Keep manual mode as the only accepted mode. The existing `auto` configuration
  shape is left reserved, but no background watcher is implied or advertised.
- Keep MCP local over stdio. A network transport would require authentication,
  authorization, request limits, and a separate threat model.
- Require Python 3.11+ and test every currently declared minor version in CI.
- Use isolated per-user CLI installers (`uv tool install` / `pipx install`) as
  the primary user path, from PyPI or a pinned Git tag; keep editable pip
  installs for contributors.
- Make tagging the whole release trigger. `.github/workflows/release.yml` runs
  the full CI workflow on the tagged commit, builds the distributions, checks the
  tag against `__version__`, smoke-tests the wheel, publishes to PyPI through
  trusted publishing (no stored API token), and only then attaches the artifacts
  to the GitHub Release. A failing CI job on any OS blocks publication.
- Use English for the primary public `README.md` so one set of Windows/Linux/WSL/
  macOS instructions serves the broadest GitHub audience. Add a linked
  `README.ko.md` later if Korean localization is wanted; avoid maintaining two
  divergent primary guides before the commands stabilize.
- Keep optimistic concurrency tokens (`working_revision`) in both CLI and MCP,
  and use native inter-process file locks underneath them.
- The public repository is `Hybrid3D/chronon-vcs` (remote `release`) and the
  PyPI project is `chronon-vcs`. Day-to-day work goes to `Hybrid3D/chronon-dev`
  (remote `dev`).

## Code review findings addressed

- Replaced the Windows-only in-process lock fallback with cross-platform native
  inter-process locking. Concurrent CLI and MCP processes now serialize the same
  resource on every supported OS.
- Locked vault registry read-modify-write operations so concurrent registrations
  cannot silently erase one another.
- Prevented rollback from overwriting an unobserved foreign edit, and made a
  supplied revision mandatory to honor even when `discard --force` is used.
- Added optional revision matching to `accept`/`accept_foreign`.
- Report missing tracked working files as `missing` instead of making an all-file
  status fail; the latest commit can be restored with `discard`.
- Stopped silently skipping corrupt descriptors. Added validation for repository
  format, state metadata, schemas, commit records, hashes, timestamps, and
  snapshot filenames.
- Confined snapshot reads to their resource metadata directory, including when a
  local snapshot path is replaced by a symlink.
- Made generic CLI file/parse failures machine-readable under `--json` and made
  malformed generated-document markers fail without rewriting user content.
- Filled MCP workflow gaps: initialization, create-or-update, directory listing,
  schema registration, and agent-guidance generation now share the CLI operation
  layer.
- Raised dependency lower bounds to combinations verified by clean-environment
  smoke tests; the former Typer minimum crashed while rendering `--help`, and the
  former MCP minimum could not register the annotated tools.

## Open design items

1. **Local-only versus portable history.** `.chronon/` is currently added to
   `.gitignore`. This is coherent for private local history, but users need a
   documented backup/sync story if history is expected to survive machines.
   Recommended: stay local and add an explicit export/import command before
   encouraging synchronization.
2. **Purging history.** `chronon rm` deletes a file by recording the deletion as
   a revision; the history stays and `rollback` restores it. There is
   intentionally no command that erases a resource's history. If one is added,
   make it a separate, explicit `purge --force`.
3. **Schema lifecycle.** Registration exists, but list/replace/removal policy is
   minimal. Add `schema-show`, `schema-list`, and a guarded `schema-remove` after
   deciding whether historical commits retain the schema version used at commit
   time.
4. **MCP SDK v2 migration.** The project deliberately remains on `mcp>=1.21.1,<2`
   (Dependabot ignores the major bump). The official v2 line is a major rewrite.
   Migrate in a dedicated change with protocol-level client tests rather than
   widening the dependency bound during release preparation.
5. **Recovery and integrity tooling.** Add a read-only `chronon verify` command
   that checks every index, snapshot hash, descriptor, and schema and produces a
   machine-readable report. Reads verify snapshot hashes on access and list
   operations do not hide corrupt descriptors, but there is no one-shot
   full-vault audit.
6. **Crash transactions.** Atomic file replacement and locking prevent common
   corruption, but multi-file operations (`mv`, snapshot + index + state) do not
   have a journal. Add recovery tests with injected failures before claiming
   database-like durability.
7. **Large binary files.** Files are classified as text or binary by extension,
   and binary files are versioned byte for byte. Every revision is still a full
   snapshot: there is no deduplication, size limit, or streaming. Keep that
   limit prominent until those are designed.

## Repository setup (one time)

- [x] Project URLs point at `Hybrid3D/chronon-vcs`; PyPI `chronon-vcs` is owned
      by the publisher.
- [x] PyPI trusted publisher registered; `pypi` GitHub environment exists.
- [x] `SECURITY.md` with a GitHub private vulnerability-reporting route.
- [ ] Protect release tags: the `protect-release-tags` ruleset must target
      **tags** matching `refs/tags/v*` (block deletion and update). It currently
      targets branches, so tags can be moved or deleted.
- [ ] Restrict the `pypi` environment to `v*` tags (deployment tag policy),
      optionally with a required reviewer.
- [ ] Enable Dependabot security updates.

## Per-release checklist

1. Locally: `python -m pytest`, `python -m ruff check .`,
   `python -m ruff format --check .`, `python -m pip_audit . --skip-editable`.
2. Bump `__version__` in `src/chronon/__init__.py` and the pinned install
   commands in `docs/installation.md`; commit.
3. Push that commit to `dev` and wait for CI to pass on every OS (native
   Windows locking and line-ending behavior differ from macOS).
4. `python -m build && python -m twine check dist/*`, install the wheel into a
   fresh environment, and exercise the CLI plus MCP tool listing.
5. `git tag -a v<version> -m v<version>`, push the commit to `release main`, then
   push the tag. The workflow re-runs CI and rejects a tag/version mismatch.
6. After PyPI publishes, update the Homebrew formula if the tap is in use
   (see `packaging/homebrew/README.md`).
