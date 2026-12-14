"""Copy user-selected research sources into an initialized workspace."""

from __future__ import annotations

from dataclasses import dataclass
import filecmp
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import zlib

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
    duplicate_of: Path | None = None
    match_kind: str | None = None
    similarity: float | None = None

    def message(self) -> str:
        if self.match_kind == "exact" and self.duplicate_of is not None:
            action = f"Already saved (exact content match) at {self.path}"
        elif self.match_kind == "segment" and self.duplicate_of is not None:
            pct = f"{self.similarity:.0%}" if self.similarity is not None else "partial"
            action = f"Saved to {self.path} (overlaps {pct} with {self.duplicate_of.name})"
        else:
            action = f"{'Saved' if self.copied else 'Already saved'} to {self.path}"
        detail = "Available in document search." if self.indexed else "Stored as a source file."
        if self.index_error:
            detail = f"Document index refresh failed. Run moldarium index in the destination. {self.index_error}"
        return f"{action}\n{detail}"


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


def report_directory(root: Path, folder: str = "", *, create: bool = False) -> Path:
    parts = folder.split("/") if folder else []
    for part in parts:
        stem = part.split(".")[0].upper()
        if (
            not part or part.endswith((".", " ")) or part != part.strip()
            or any(ord(char) < 32 or char in '\\:<>?"|*' for char in part)
            or stem in {"CON", "PRN", "AUX", "NUL"}
            or (stem[:3] in {"COM", "LPT"} and stem[3:] in set("123456789¹²³"))
        ):
            raise UsageError("Use a relative folder path under Reports, with / between folder names.")
    directory = root.resolve()
    for part in (*REPORTS_DIR.parts, *parts):
        directory = directory / part
        # A report import writes only inside the workspace, including on Windows junctions.
        if directory.resolve() != directory:
            raise UsageError(f"Report directory must be inside the workspace: {directory}")
        if create:
            directory.mkdir(exist_ok=True)
    return directory


def report_entries(root: Path) -> tuple[list[str], list[str]]:
    root = root.resolve()
    base = report_directory(root)
    folders, reports = [], []
    for current, dirs, names in os.walk(base):
        directory = Path(current)
        dirs[:] = [name for name in dirs if (directory / name).resolve() == directory / name]
        if directory != base:
            folders.append(directory.relative_to(base).as_posix())
        for name in names:
            path = directory / name
            if path.suffix.lower() in TEXT_TYPES + ARCHIVE_TYPES and path.resolve() == path and path.is_file():
                reports.append(path.relative_to(root).as_posix())
    return sorted(folders), sorted(reports)


def move_report(project: Path, source_ref: str, folder: str) -> dict:
    """Move a listed report to an existing folder without replacing a file."""
    root = resolve_workspace(project)
    if os.environ.get("AGENT_SYNC_DB"):
        raise UsageError("Clear AGENT_SYNC_DB before moving a research report.")
    folders, reports = report_entries(root)
    if source_ref not in reports:
        raise UsageError("Choose a report in this workspace.")
    if folder and folder not in folders:
        raise UsageError("Choose an existing report folder.")
    source = root / source_ref
    destination = report_directory(root, folder) / source.name
    if source.resolve() != source or not source.is_file():
        raise UsageError("The source report is no longer available.")
    if destination == source:
        raise UsageError("Choose a different report folder.")
    with AgentSync.open_readonly(root) as sync:
        if sync.schema_version() != SCHEMA_VERSION:
            raise UsageError(f"Run moldarium status in {root} before moving reports.")
        try:
            if os.name == "nt":
                source.rename(destination)
            else:
                os.link(source, destination, follow_symlinks=False)
                try:
                    source.unlink()
                except OSError:
                    destination.unlink()
                    raise
        except FileExistsError as exc:
            raise UsageError("A report with that filename already exists in the destination folder.") from exc
        result = {"source_ref": destination.relative_to(root).as_posix(), "index_error": None}
        try:
            knowledge_index.index_project(sync, root)
        except (AgentSyncError, OSError, sqlite3.Error, ValueError) as exc:
            result["index_error"] = str(exc)
    return result


_MAX_SHINGLE_BYTES = 1024 * 1024


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(64 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _find_exact_duplicate(staged: Path, directory: Path, skip_name: str) -> Path | None:
    try:
        size = staged.stat().st_size
    except OSError:
        return None
    staged_hash: str | None = None
    for candidate in sorted(directory.iterdir(), key=lambda p: p.name):
        if candidate.name == skip_name or candidate.name.startswith(".import-"):
            continue
        try:
            if candidate.resolve() != candidate or not candidate.is_file():
                continue
            if candidate.stat().st_size != size:
                continue
            if staged_hash is None:
                staged_hash = _file_sha256(staged)
            if _file_sha256(candidate) == staged_hash:
                return candidate
        except OSError:
            continue
    return None


def _text_shingles(text: str, *, line_k: int = 3, word_k: int = 8) -> set[int]:
    lines = [
        " ".join(line.casefold().split())
        for line in text.splitlines()
        if line.strip()
    ]
    if len(lines) >= line_k:
        return {
            zlib.crc32("\n".join(lines[i:i + line_k]).encode("utf-8"))
            for i in range(len(lines) - line_k + 1)
        }
    words = " ".join(lines).split()
    if len(words) >= word_k:
        return {
            zlib.crc32(" ".join(words[i:i + word_k]).encode("utf-8"))
            for i in range(len(words) - word_k + 1)
        }
    if not words:
        return set()
    return {zlib.crc32(" ".join(words).encode("utf-8"))}


def _read_text_prefix(path: Path) -> str:
    with path.open("rb") as handle:
        raw = handle.read(_MAX_SHINGLE_BYTES)
    return raw.decode("utf-8-sig", errors="ignore")


def _detect_text_collision(staged: Path, directory: Path, skip_name: str) -> tuple[Path, str, float] | None:
    try:
        src_shingles = _text_shingles(_read_text_prefix(staged))
    except OSError:
        return None
    if len(src_shingles) < 3:
        return None

    best: tuple[Path, str, float] | None = None
    for candidate in sorted(directory.iterdir(), key=lambda p: p.name):
        if (
            candidate.name == skip_name
            or candidate.name.startswith(".import-")
            or candidate.suffix.lower() not in TEXT_TYPES
        ):
            continue
        try:
            if candidate.resolve() != candidate or not candidate.is_file():
                continue
            dst_shingles = _text_shingles(_read_text_prefix(candidate))
        except OSError:
            continue
        if len(dst_shingles) < 3:
            continue
        shared = len(src_shingles & dst_shingles)
        if not shared:
            continue
        jaccard = shared / len(src_shingles | dst_shingles)
        containment = shared / min(len(src_shingles), len(dst_shingles))
        if jaccard >= 0.85:
            if best is None or best[1] != "near_duplicate" or jaccard > best[2]:
                best = (candidate, "near_duplicate", round(jaccard, 3))
        elif containment >= 0.65 and shared >= 8:
            if best is None or (best[1] == "segment" and containment > best[2]):
                best = (candidate, "segment", round(containment, 3))
    return best


def _unique_destination(destination: Path) -> Path:
    stem = destination.stem
    suffix = destination.suffix
    for idx in range(2, 1000):
        candidate = destination.with_name(f"{stem} ({idx}){suffix}")
        if not candidate.exists():
            return candidate
    raise UsageError(f"Could not find a free filename near {destination.name}.")


def check_report_collision(source: Path, project: Path, *, name: str | None = None, folder: str = "") -> dict:
    """Inspect whether importing ``source`` would collide with an existing report."""
    effective_name = name or source.name
    suffix = Path(effective_name).suffix.lower()
    if suffix not in TEXT_TYPES + ARCHIVE_TYPES:
        return {
            "status": "invalid",
            "message": f"Unsupported format ({suffix or 'none'}).",
            "matched_path": None,
            "similarity": None,
        }
    original = _local_absolute(source)
    if not original.is_file():
        return {
            "status": "invalid",
            "message": "Report file does not exist.",
            "matched_path": None,
            "similarity": None,
        }
    root = resolve_workspace(project)
    text = suffix in TEXT_TYPES
    if text:
        try:
            with original.open(encoding="utf-8-sig") as file:
                while file.read(64 * 1024):
                    pass
        except UnicodeDecodeError:
            return {
                "status": "invalid",
                "message": "Save the report as UTF-8 before importing it.",
                "matched_path": None,
                "similarity": None,
            }

    directory = report_directory(root, folder)
    relative_directory = directory.relative_to(root)
    target_name = f"{Path(effective_name).stem}.md" if text else Path(effective_name).name
    destination = directory / target_name
    if not directory.is_dir():
        return {
            "status": "ok",
            "destination": (relative_directory / target_name).as_posix(),
            "matched_path": None,
            "similarity": None,
            "message": "Ready to import.",
        }

    if destination.exists() and destination.is_file():
        try:
            if _file_sha256(original) == _file_sha256(destination):
                return {
                    "status": "exact",
                    "destination": destination.relative_to(root).as_posix(),
                    "matched_path": destination.relative_to(root).as_posix(),
                    "similarity": 1.0,
                    "message": f"Exact match already saved at {destination.name}.",
                }
        except OSError:
            pass
        return {
            "status": "name_conflict",
            "destination": destination.relative_to(root).as_posix(),
            "matched_path": destination.relative_to(root).as_posix(),
            "similarity": None,
            "message": f"Different file already exists at {destination.name}.",
        }

    exact = _find_exact_duplicate(original, directory, target_name)
    if exact is not None:
        rel = exact.relative_to(root).as_posix()
        return {
            "status": "exact",
            "destination": (relative_directory / target_name).as_posix(),
            "matched_path": rel,
            "similarity": 1.0,
            "message": f"Exact content match already saved at {exact.name}.",
        }

    if text:
        collision = _detect_text_collision(original, directory, target_name)
        if collision is not None:
            matched, kind, score = collision
            rel = matched.relative_to(root).as_posix()
            if kind == "near_duplicate":
                return {
                    "status": "near_duplicate",
                    "destination": (relative_directory / target_name).as_posix(),
                    "matched_path": rel,
                    "similarity": score,
                    "message": f"Near-duplicate ({score:.0%} match) of {matched.name}.",
                }
            return {
                "status": "segment",
                "destination": (relative_directory / target_name).as_posix(),
                "matched_path": rel,
                "similarity": score,
                "message": f"Shares {score:.0%} segment overlap with {matched.name}.",
            }

    return {
        "status": "ok",
        "destination": (relative_directory / target_name).as_posix(),
        "matched_path": None,
        "similarity": None,
        "message": "Ready to import.",
    }


def _copy_report(
    original: Path,
    destination: Path,
    *,
    text: bool,
    force: bool = False,
    rename: bool = False,
) -> tuple[Path, bool, Path | None, str | None, float | None]:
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

        exact = _find_exact_duplicate(staged, destination.parent, destination.name)
        if exact is not None and not rename:
            return exact, False, exact, "exact", 1.0

        collision = None
        if text and not destination.exists():
            collision = _detect_text_collision(staged, destination.parent, destination.name)
            if collision is not None and collision[1] == "near_duplicate" and not force:
                matched, _, score = collision
                raise UsageError(
                    f"Near-duplicate report ({score:.0%} match) already exists at {matched}. "
                    "Pass --force or rename before importing."
                )

        target = _unique_destination(destination) if (rename and destination.exists()) else destination
        try:
            if os.name == "nt":
                staged.rename(target)  # Windows rename refuses an existing destination.
            else:
                os.link(staged, target)  # Atomic no-overwrite publication.
        except FileExistsError:
            if (
                target.resolve() == target and target.is_file()
                and filecmp.cmp(staged, target, shallow=False)
            ):
                return target, False, None, None, None
            if rename:
                target = _unique_destination(destination)
                if os.name == "nt":
                    staged.rename(target)
                else:
                    os.link(staged, target)
            else:
                raise UsageError(f"A different report already exists at {destination}. Rename the source and retry.")

        if collision is not None:
            matched, kind, score = collision
            return target, True, matched, kind, score
        return target, True, None, None, None
    finally:
        staged.unlink(missing_ok=True)


def resolve_workspace(project: Path) -> Path:
    root = _local_absolute(project)
    if not (root / ".agent-sync" / "config.json").is_file():
        raise UsageError(f"Select an initialized Moldarium workspace: {project}")
    return root


def import_report(
    source: Path,
    project: Path,
    *,
    force: bool = False,
    rename: bool = False,
    folder: str = "",
) -> ImportResult:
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
        destination = report_directory(root, folder, create=True) / name
        final_path, copied, dup_of, match_kind, similarity = _copy_report(
            original, destination, text=text, force=force, rename=rename,
        )
        workspace_registry.announce(root)
        if text:
            try:
                knowledge_index.index_project(sync, root)
            except (AgentSyncError, OSError, sqlite3.Error, ValueError) as exc:
                return ImportResult(
                    final_path, copied, False, str(exc),
                    duplicate_of=dup_of, match_kind=match_kind, similarity=similarity,
                )
    return ImportResult(
        final_path, copied, text,
        duplicate_of=dup_of, match_kind=match_kind, similarity=similarity,
    )
