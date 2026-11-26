from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Literal

from .config import Config, common_shortcuts, config_path, load_config, save_config
from .knowledge import subtree_conflicts
from .models import Entry, ScanOptions
from .output import (
    _escape,
    flatten,
    render_json,
    render_table,
    report_entry,
    report_warnings,
)
from .planner import build_cleanup_plan, estimated_reclaimable_bytes
from .policy import Policy, cleanup_rejection, default_policy
from .presentation import format_size
from .scanner import scan
from .trash import TrashResult, summarize, trash_many


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="space-scout")
    subparsers = parser.add_subparsers(dest="command")

    scan_parser = subparsers.add_parser("scan")
    scan_parser.add_argument("path", metavar="PATH", type=Path)
    scan_parser.add_argument("--json", action="store_true")
    scan_parser.add_argument("--depth", type=_depth)
    scan_parser.set_defaults(handler=_scan_command)

    plan_parser = subparsers.add_parser("plan")
    plan_parser.add_argument("path", metavar="PATH", type=Path)
    plan_parser.add_argument("--bytes", type=_bytes, metavar="SIZE")
    plan_parser.add_argument("--include-review", action="store_true")
    plan_parser.add_argument("--json", action="store_true")
    plan_parser.set_defaults(handler=_plan_command)

    browse_parser = subparsers.add_parser("browse")
    browse_parser.add_argument("path", metavar="PATH", type=Path)
    browse_parser.add_argument(
        "--select",
        dest="select_patterns",
        action="append",
        default=[],
        metavar="GLOB",
        help="select matching direct children as scan roots (repeatable; selected directories are scanned fully)",
    )
    browse_parser.set_defaults(handler=_browse_command)

    trash_parser = subparsers.add_parser("trash")
    trash_parser.add_argument("paths", metavar="PATH", type=Path, nargs="+")
    trash_parser.add_argument("--yes", action="store_true", help="skip confirmation for these explicit paths")
    trash_parser.set_defaults(handler=_trash_command)

    config_parser = subparsers.add_parser("config")
    config_subparsers = config_parser.add_subparsers(dest="config_command")
    config_list = config_subparsers.add_parser("list")
    config_list.set_defaults(handler=_config_list_command)
    add_exclusion = config_subparsers.add_parser("add-exclusion")
    add_exclusion.add_argument("path", metavar="PATH", type=Path)
    add_exclusion.set_defaults(handler=_config_add_exclusion_command)
    config_parser.set_defaults(handler=_config_list_command)

    return parser


def _depth(value: str) -> int:
    depth = int(value)
    if depth < 0:
        raise argparse.ArgumentTypeError("depth must be non-negative")
    return depth


def _bytes(value: str) -> int:
    """Parse a non-negative byte count with optional binary/decimal suffix."""
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMGTPE]?I?B)?\s*", value, re.IGNORECASE)
    if match is None:
        raise argparse.ArgumentTypeError("bytes must look like 500, 1MiB, or 2GB")
    number = float(match.group(1))
    unit = (match.group(2) or "B").upper()
    factors = {
        "B": 1,
        "KB": 1000,
        "MB": 1000**2,
        "GB": 1000**3,
        "TB": 1000**4,
        "PB": 1000**5,
        "KIB": 1024,
        "MIB": 1024**2,
        "GIB": 1024**3,
        "TIB": 1024**4,
        "PIB": 1024**5,
    }
    if unit not in factors:
        raise argparse.ArgumentTypeError("bytes must look like 500, 1MiB, or 2GB")
    return int(number * factors[unit])


def _scan_command(args: argparse.Namespace) -> int:
    config = load_config()
    root = args.path.expanduser().absolute()
    policy = _configured_policy(root, config)
    snapshot = scan(ScanOptions(root, max_depth=args.depth, stay_on_filesystem=policy.stay_on_filesystem), policy)
    rows = flatten(snapshot, policy, config.overrides)
    if args.json:
        render_json(snapshot, rows, sys.stdout)
    else:
        render_table(rows, sys.stdout, snapshot)
    return 2 if report_warnings(snapshot, rows) else 0


def _plan_command(args: argparse.Namespace) -> int:
    config = load_config()
    root = args.path.expanduser().absolute()
    policy = _configured_policy(root, config)
    snapshot = scan(ScanOptions(root, stay_on_filesystem=policy.stay_on_filesystem), policy)
    rows = flatten(snapshot, policy, config.overrides)
    plan = build_cleanup_plan(rows, target_bytes=args.bytes, include_review=args.include_review)
    if args.json:
        payload = {
            "root": str(root),
            "target_bytes": plan.target_bytes,
            "estimated_reclaimable_bytes": plan.estimated_bytes,
            "complete": plan.complete,
            "entries": [
                {**asdict(row), "estimated_reclaimable_bytes": estimated_reclaimable_bytes(row)}
                for row in plan.items
            ],
            "warnings": [
                {"path": str(warning.path), "code": warning.code, "message": warning.message}
                for warning in report_warnings(snapshot, rows)
            ],
        }
        json.dump(payload, sys.stdout, ensure_ascii=False, sort_keys=True, indent=2)
        sys.stdout.write("\n")
    else:
        print("RECLAIMABLE  RISK    CLASS  PATH")
        for row in plan.items:
            amount = estimated_reclaimable_bytes(row)
            risk = row.advice.risk.upper() if row.advice is not None else "—"
            print(f"{format_size(amount):>11}  {risk:<7} {row.classification:<6} {row.path}")
        target = "none" if plan.target_bytes is None else format_size(plan.target_bytes)
        state = "met" if plan.complete else "not met"
        print(f"Estimated reclaimable: {format_size(plan.estimated_bytes)}")
        print(f"Target: {target} ({state})")
        print(
            "Note: moving items to Trash does not free space until the Trash is emptied."
        )
        for warning in report_warnings(snapshot, rows):
            print(f"WARNING {_escape(warning.code)}: {_escape(str(warning.path))}: {_escape(warning.message)}")
    return 2 if report_warnings(snapshot, rows) else 0


def _configured_policy(root: Path, config: Config) -> Policy:
    policy = default_policy(root)
    return Policy(root, config.exclusions, policy.protected_roots, policy.stay_on_filesystem)


def _browse_command(args: argparse.Namespace) -> int:
    from .tui import run_browse, scan_for_browse

    config = load_config()
    root = args.path.expanduser().absolute()
    policy = _configured_policy(root, config)
    select_patterns = tuple(args.select_patterns)
    if select_patterns:
        snapshot = scan_for_browse(root, policy, select_patterns=select_patterns)
        return run_browse(snapshot, policy, config, select_patterns=select_patterns)
    else:
        snapshot = scan_for_browse(root, policy)
        return run_browse(snapshot, policy, config)


def _preview(path: Path, policy: Policy) -> tuple[int, tuple[str, ...]]:
    """Estimate bytes and collect protected subtree conflicts without following symlinked trees."""
    try:
        if path.is_symlink():
            return 0, ()
        if path.is_file():
            return path.stat().st_size, ()
        if not path.is_dir():
            return 0, ()
        snapshot = scan(ScanOptions(path, stay_on_filesystem=policy.stay_on_filesystem), policy)
        size = sum(entry.logical_bytes for entry in snapshot.entries)
        root = Entry(path, path.name, "directory", size, None, children=snapshot.entries)
        return size, subtree_conflicts(root)
    except OSError:
        return 0, ()


def _trash_command(args: argparse.Namespace) -> int:
    config = load_config()
    candidates = tuple(path.expanduser().absolute() for path in args.paths)
    eligible: list[Path] = []
    failed: list[TrashResult] = []
    sizes: dict[Path, int] = {}
    for path in candidates:
        policy = _configured_policy(path, config)
        rejection = cleanup_rejection(path, policy)
        if rejection:
            print(f"{path}  size not estimated")
            print(f"rejected: {path} ({rejection})")
            failed.append(TrashResult(path, False, rejection))
            continue
        size, conflicts = _preview(path, policy)
        kind: Literal["file", "directory", "symlink"] = (
            "symlink" if path.is_symlink() else "directory" if path.is_dir() else "file"
        )
        row = report_entry(Entry(path, path.name, kind, size, None), policy, config.overrides)
        print(f"{path}  {size} logical bytes (estimated)  Class: {_escape(row.classification)}")
        advice = row.advice
        # Knowledge-rule protection (credential-class and protected application
        # data); the classification label fallback defers to policy, which
        # already approved this path above.
        if (
            advice is not None
            and advice.risk == "protected"
            and advice.category in {"credential", "application-data"}
        ):
            print(f"rejected: {path} ({advice.reason})")
            failed.append(TrashResult(path, False, advice.reason))
            continue
        if conflicts:
            message = f"subtree contains protected entries: {', '.join(conflicts)}"
            print(f"rejected: {path} ({message})")
            failed.append(TrashResult(path, False, message))
            continue
        sizes[path] = size
        eligible.append(path)

    if not eligible:
        return 3

    if not args.yes:
        if not sys.stdin.isatty():
            print("confirmation required: type trash or use --yes for explicit paths")
            return 3
        try:
            answer = input("Type trash to confirm: ")
        except (EOFError, KeyboardInterrupt):
            print("trash cancelled")
            return 3
        if answer != "trash":
            print("trash cancelled")
            return 3

    results = list(failed)
    for path in eligible:
        # Re-read persisted exclusions and resolve the path again immediately
        # before each adapter call; scan unlocks never enter cleanup policy.
        rejection = cleanup_rejection(path, _configured_policy(path, load_config()))
        if rejection:
            results.append(TrashResult(path, False, f"rejected: {rejection}"))
        else:
            results.extend(trash_many((path,), sizes={path: sizes[path]}))
    for result in results:
        print(f"{result.path}: {result.message}")
    print(summarize(results))
    return 0 if all(result.success for result in results) else 3


def _config_list_command(_: argparse.Namespace) -> int:
    config = load_config()
    shortcuts = {**common_shortcuts(), **config.shortcuts}
    print(f"config: {config_path()}")
    print("shortcuts:")
    for name, path in shortcuts.items():
        print(f"  {name}: {path}")
    print("exclusions:")
    for path in config.exclusions:
        print(f"  {path}")
    if config.adapter_allowlist:
        print(f"adapter_allowlist: {', '.join(config.adapter_allowlist)}")
    else:
        print("adapter_allowlist: read-only")
    return 0


def _config_add_exclusion_command(args: argparse.Namespace) -> int:
    config = load_config()
    try:
        path = args.path.expanduser().resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"cannot normalize exclusion path: {exc}") from exc
    if path not in config.exclusions:
        config = Config(config.shortcuts, (*config.exclusions, path), config.overrides, config.sort_key, config.minimum_bytes)
        save_config(config)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        if exc.code == 0:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        return 1

    handler: Callable[[argparse.Namespace], int] | None = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 0
    return handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
