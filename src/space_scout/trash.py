"""Small, reversible adapter around the platform trash implementation."""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from send2trash import send2trash

from .presentation import format_size


@dataclass(frozen=True, slots=True)
class TrashResult:
    path: Path
    success: bool
    message: str
    moved_bytes: int | None = None
    freed_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class TrashSummary:
    """What a trash operation moved, what it freed, and what is still pending.

    Moving a path into the system trash changes where the data lives; it does
    not necessarily return space to the volume. On macOS and most desktop
    Linux setups the blocks stay allocated until the trash is emptied, so the
    free-space delta immediately after the move is the honest number.
    """

    moved_bytes: int
    freed_bytes: int
    moved_paths: int
    failed_paths: int
    measurable: bool

    @property
    def pending_bytes(self) -> int:
        """Bytes still held by the trash, assuming a same-volume move."""
        return max(0, self.moved_bytes - self.freed_bytes)


def trash_root(path: Path) -> Path | None:
    """Return the system trash root for the volume holding *path*, or None."""
    if sys.platform == "darwin":
        return Path.home() / ".Trash"
    if sys.platform.startswith("win"):
        return None
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg) / "Trash"
    return Path.home() / ".local" / "share" / "Trash"


def free_bytes(path: Path) -> int | None:
    """Free bytes on the volume containing *path*, or None when unavailable."""
    statvfs = getattr(os, "statvfs", None)
    if statvfs is not None:
        try:
            stat = statvfs(path)
        except (OSError, AttributeError, ValueError):
            pass
        else:
            return stat.f_bavail * stat.f_frsize
    try:
        return shutil.disk_usage(path).free
    except (OSError, AttributeError, ValueError):
        return None


def _device(path: Path) -> int | None:
    """Device id of *path*, or None when it cannot be determined."""
    try:
        return os.stat(path).st_dev
    except OSError:
        return None


def _nearest_existing_ancestor(path: Path) -> Path | None:
    """Nearest existing ancestor of *path* (including itself), or None."""
    ancestor = path
    while not ancestor.exists():
        parent = ancestor.parent
        if parent == ancestor:
            return None
        ancestor = parent
    return ancestor


def _refusal(candidate: Path) -> str | None:
    """Return a refusal reason, or None when the move may proceed."""
    # Windows' Recycle Bin is volume-specific and its location is managed by
    # the shell.  ``send2trash`` talks to that native API directly, so there
    # is no portable filesystem root to preflight here.  Do not mistake the
    # lack of a discoverable path for the lack of a Recycle Bin.
    if sys.platform.startswith("win"):
        return None
    root = trash_root(candidate)
    if root is None:
        return "trash unavailable: no system trash on this platform"
    if not root.parent.exists():
        return "trash unavailable: trash directory parent does not exist"
    ancestor = _nearest_existing_ancestor(root)
    if ancestor is None:
        return "trash unavailable: no existing trash directory"
    trash_dev = _device(ancestor)
    target_dev = _device(candidate)
    if trash_dev is not None and target_dev is not None and trash_dev != target_dev:
        return "refused: target is on a different volume than the trash"
    return None


def trash_one(path: Path, *, moved_bytes: int | None = None) -> TrashResult:
    """Move one path to the operating system trash, reporting failures."""
    candidate = Path(path)
    refusal = _refusal(candidate)
    if refusal is not None:
        return TrashResult(candidate, False, refusal)
    parent = candidate.parent
    before = free_bytes(parent)
    try:
        send2trash(str(candidate))
    except (OSError, PermissionError, ValueError) as exc:
        return TrashResult(candidate, False, str(exc) or exc.__class__.__name__)
    after = free_bytes(parent)
    freed = None
    if before is not None and after is not None:
        freed = max(0, after - before)
    return TrashResult(candidate, True, "moved to trash", moved_bytes, freed)


def trash_many(paths: Sequence[Path], *, sizes: Mapping[Path, int] | None = None) -> tuple[TrashResult, ...]:
    """Move each selected path once and preserve input ordering."""
    if sizes is None:
        sizes = {}
    return tuple(trash_one(path, moved_bytes=sizes.get(path)) for path in paths)


def summarize_results(results: Sequence[TrashResult]) -> TrashSummary:
    """Reduce per-path results to moved, freed, and pending totals."""
    successful = [result for result in results if result.success]
    moved = sum(result.moved_bytes or 0 for result in successful)
    measurable = bool(successful) and all(result.freed_bytes is not None for result in successful)
    freed = sum(result.freed_bytes or 0 for result in successful)
    return TrashSummary(
        moved_bytes=moved,
        freed_bytes=freed,
        moved_paths=len(successful),
        failed_paths=len(results) - len(successful),
        measurable=measurable,
    )


def summarize(results: Sequence[TrashResult]) -> str:
    """Describe a trash operation without implying that space was reclaimed.

    The free-space delta is reported next to the moved size so a move that
    only emptied the original path is visibly distinguishable from one that
    actually returned blocks to the volume.
    """
    summary = summarize_results(results)
    if not summary.moved_paths and not summary.failed_paths:
        return "nothing to move"
    if not summary.moved_paths:
        return f"nothing moved · {summary.failed_paths} path(s) failed"
    parts = [f"moved {format_size(summary.moved_bytes)} to Trash"]
    if summary.measurable:
        parts.append(f"freed {format_size(summary.freed_bytes)}")
        if summary.pending_bytes:
            parts.append(
                f"{format_size(summary.pending_bytes)} pending until the Trash is emptied"
            )
    else:
        parts.append("free-space change unknown; empty the Trash to reclaim")
    if summary.failed_paths:
        parts.append(f"{summary.failed_paths} path(s) failed")
    return " · ".join(parts)
