"""Copy user-selected research sources into an initialized workspace."""

from __future__ import annotations

from dataclasses import dataclass
import filecmp
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile

from . import knowledge_index, workspace_registry
from .core import AgentSync
from .db import SCHEMA_VERSION
from .errors import AgentSyncError, UsageError
from .paths import find_root

TEXT_TYPES = (".md", ".markdown", ".txt")
ARCHIVE_TYPES = (".pdf", ".docx")
REPORTS_DIR = Path("Docs") / "Reports"


@dataclass(frozen=True)
class ImportResult:
    path: Path
    copied: bool
    indexed: bool
    index_error: str | None = None

    def message(self) -> str:
        action = "Saved" if self.copied else "Already saved"
        detail = "Available in document search." if self.indexed else "Stored as a source file."
        if self.index_error:
            detail = f"Document index refresh failed. Run moldarium index in the destination. {self.index_error}"
        return f"{action} to {self.path}\n{detail}"


def _local_absolute(path: Path) -> Path:
    absolute = workspace_registry.local_path(os.path.abspath(path.expanduser()))
    return workspace_registry.local_path(str(absolute.resolve()))


def research_destinations() -> list[Path]:
    """Suggest initialized research roots without scanning the machine."""
    roots = []
    try:
        current = find_root()
    except AgentSyncError:
        pass
    else:
        nested = current / "Docs" / "research"
        if (nested / ".agent-sync" / "config.json").is_file():
            roots.append(nested)
        if current.name.casefold() == "research":
            roots.append(current)
    roots.extend(
        workspace.path for workspace in workspace_registry.load_workspaces()
        if workspace.workspace_type == "research"
    )
    return list(dict.fromkeys(roots))


def default_destination() -> Path:
    roots = research_destinations()
    if len(roots) == 1:
        return roots[0]
    raise UsageError("Select an initialized research workspace with --project PATH.")


def _reports_directory(root: Path) -> Path:
    directory = root
    for part in REPORTS_DIR.parts:
        directory = directory / part
        # A report import writes only inside the workspace, including on Windows junctions.
        if directory.resolve() != directory:
            raise UsageError(f"Report directory must be inside the workspace: {directory}")
        directory.mkdir(exist_ok=True)
    return directory


def _copy_report(original: Path, destination: Path, *, text: bool) -> bool:
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".import-", delete=False) as handle:
        staged = Path(handle.name)
    try:
        shutil.copyfile(original, staged)
        if text:
            try:
                with staged.open(encoding="utf-8-sig") as file:
                    while file.read(64 * 1024):
                        pass
            except UnicodeDecodeError as exc:
                raise UsageError("Save the report as UTF-8 before importing it.") from exc
        try:
            if os.name == "nt":
                staged.rename(destination)  # Windows rename refuses an existing destination.
            else:
                os.link(staged, destination)  # Atomic no-overwrite publication.
        except FileExistsError:
            if (
                destination.resolve() == destination and destination.is_file()
                and filecmp.cmp(staged, destination, shallow=False)
            ):
                return False
            raise UsageError(f"A different report already exists at {destination}. Rename the source and retry.")
        return True
    finally:
        staged.unlink(missing_ok=True)


def resolve_workspace(project: Path) -> Path:
    root = _local_absolute(project)
    if not (root / ".agent-sync" / "config.json").is_file():
        raise UsageError(f"Select an initialized Moldarium workspace: {project}")
    return root


def import_report(source: Path, project: Path) -> ImportResult:
    suffix = source.suffix.lower()
    if suffix not in TEXT_TYPES + ARCHIVE_TYPES:
        raise UsageError(f"Select a report in one of these formats: {', '.join(TEXT_TYPES + ARCHIVE_TYPES)}.")
    original = _local_absolute(source)
    if not original.is_file():
        raise UsageError(f"Report file does not exist: {source}")
    root = resolve_workspace(project)
    if os.environ.get("AGENT_SYNC_DB"):
        raise UsageError("Clear AGENT_SYNC_DB before importing into a research workspace.")

    text = suffix in TEXT_TYPES
    with AgentSync.open_readonly(root) as sync:
        if sync.schema_version() != SCHEMA_VERSION:
            raise UsageError(f"Run moldarium status in {root} to update the workspace before importing.")
        name = f"{source.stem}.md" if text else source.name
        destination = _reports_directory(root) / name
        copied = _copy_report(original, destination, text=text)
        workspace_registry.announce(root)
        if text:
            try:
                knowledge_index.index_project(sync, root)
            except (AgentSyncError, OSError, sqlite3.Error, ValueError) as exc:
                return ImportResult(destination, copied, False, str(exc))
    return ImportResult(destination, copied, text)
