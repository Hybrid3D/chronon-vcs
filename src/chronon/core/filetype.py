"""Decide whether a tracked file is text or binary, by its extension.

Text files get the full feature set: content in reads, line ranges, text and
structural diffs, partial edits, YAML/JSON paths and schemas. Every other file
is binary: its bytes are versioned exactly like text, but it is read as bytes
(base64), it has no textual diff, and it can only be replaced as a whole.

The default text set below covers documents, data and source formats. A file
with no extension (``Makefile``, ``.gitignore``) counts as text. A vault can
adjust the split in ``.chronon/config.toml``::

    [files]
    text_extensions = [".tex", ".rst"]    # also treat these as text
    binary_extensions = [".svg"]          # treat these as binary (wins)
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Any

from .errors import FileError

TEXT_EXTENSIONS = frozenset(
    {
        # Prose and notes
        ".md", ".markdown", ".mdx", ".txt", ".text", ".rst", ".adoc",
        ".asciidoc", ".org", ".tex", ".bib", ".log", ".srt", ".vtt",
        # Data and configuration
        ".yaml", ".yml", ".json", ".jsonl", ".ndjson", ".json5", ".toml",
        ".ini", ".cfg", ".conf", ".config", ".properties", ".env", ".csv",
        ".tsv", ".xml", ".ics", ".vcf", ".canvas", ".base", ".lock",
        # Web
        ".html", ".htm", ".xhtml", ".svg", ".css", ".scss", ".sass", ".less",
        ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".vue", ".svelte",
        ".graphql", ".gql",
        # Source code and scripts
        ".py", ".pyi", ".rb", ".go", ".rs", ".java", ".kt", ".kts", ".swift",
        ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".m", ".mm", ".cs",
        ".fs", ".php", ".pl", ".pm", ".lua", ".r", ".jl", ".scala", ".clj",
        ".ex", ".exs", ".erl", ".hs", ".ml", ".dart", ".sql", ".proto",
        ".sh", ".bash", ".zsh", ".fish", ".ps1", ".bat", ".cmd", ".vim",
        ".el", ".lisp", ".mk", ".cmake", ".gradle", ".diff", ".patch",
    }
)  # fmt: skip


def _extension_list(config: Mapping[str, Any], key: str) -> frozenset[str]:
    files = config.get("files", {})
    if not isinstance(files, Mapping):
        raise FileError("config [files] must be a table", key="files")
    values = files.get(key, [])
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise FileError(
            f"config files.{key} must be a list of extensions", key=f"files.{key}"
        )
    return frozenset(
        value.lower() if value.startswith(".") else "." + value.lower()
        for value in values
        if value.strip(".")
    )


def is_binary_path(resource: str, config: Mapping[str, Any] | None = None) -> bool:
    """True when ``resource`` is handled as binary rather than text."""
    suffix = PurePosixPath(resource).suffix.lower()
    if not suffix:
        return False
    config = config or {}
    if suffix in _extension_list(config, "binary_extensions"):
        return True
    if suffix in _extension_list(config, "text_extensions"):
        return False
    return suffix not in TEXT_EXTENSIONS
