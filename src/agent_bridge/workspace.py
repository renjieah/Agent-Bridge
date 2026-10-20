"""Turn-scoped workspace changes for get_result.

ACP workers such as DSH execute file tools themselves and often send no
tool_call updates. Protocol scraping alone then reports files_changed=[].

The snapshot walks task.cwd once before the turn and once after, so it has to
stay cheap. A coordinator that passes a home directory instead of a project
folder would otherwise stall every dispatch for minutes and report browser
and messenger cache files as "changed". Three guards bound the walk: home and
filesystem roots are refused outright, reparse points are never followed, and
a file/time budget aborts the walk instead of finishing it. A refused or
aborted walk returns None so the caller can report files_changed as
unavailable, instead of an empty list that reads as "no writes".
"""

from __future__ import annotations

import logging
import os
import stat as stat_module
import time
from pathlib import Path

log = logging.getLogger(__name__)

# Windows junctions (Application Data -> AppData\Roaming, Local Settings ->
# AppData\Local, My Documents -> Documents) are not symlinks, so os.walk's
# followlinks=False does not stop them and SKIP_DIR_NAMES never sees the real
# name behind the link. Directory entries are handled by the realpath check
# below; file entries still need the attribute check.
_REPARSE_POINT = getattr(stat_module, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

DEFAULT_MAX_FILES = 50_000
DEFAULT_MAX_SECONDS = 5.0

SKIP_DIR_NAMES = {
    ".git",
    ".sessions",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".tox",
    "dist",
    "build",
    "target",
    ".next",
    ".nuxt",
    ".turbo",
    ".cache",
    ".ruff_cache",
    ".gradle",
    ".idea",
    "coverage",
    ".parcel-cache",
    ".svelte-kit",
    ".terraform",
    # Bridge bookkeeping dir. A nested bridge home under the project churns
    # every turn; counting that as project changes misattributes Bridge-
    # internal writes to the worker (H-06). `.codex`/`.claude` inside a
    # project are NOT skipped: they hold legitimate project config (e.g.
    # .codex/config.toml) whose edits must be reported; each worker's own
    # state dirs live under its home, outside the workspace cwd.
    ".agent-bridge",
    # Home-directory trees: walking these dominates the snapshot cost when a
    # coordinator's cwd is the user home instead of a real project folder.
    "AppData",
    ".nuget",
    ".npm",
    "$RECYCLE.BIN",
    "System Volume Information",
}

_PATH_KEYS = (
    "path",
    "file",
    "filePath",
    "file_path",
    "targetFile",
    "TargetFile",
    "AbsolutePath",
    "absolutePath",
)


def _env_number(name: str, default: float, cast) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = cast(raw)
    except ValueError:
        log.warning("ignoring %s=%r: not a number, using %s", name, raw, default)
        return default
    if value < 0:
        return default
    return value


def snapshot_budget() -> tuple[int, float]:
    """Files and seconds one walk may spend. Either at 0 disables snapshots."""
    return (
        int(_env_number("AGENT_BRIDGE_SNAPSHOT_MAX_FILES", DEFAULT_MAX_FILES, int)),
        float(_env_number("AGENT_BRIDGE_SNAPSHOT_MAX_SECONDS", DEFAULT_MAX_SECONDS, float)),
    )


def unsafe_root_reason(root: Path) -> str | None:
    """Name why root is too broad to snapshot, or None when it is a real folder."""
    try:
        resolved = root.resolve()
    except OSError:
        return None
    if resolved.parent == resolved:
        return "a filesystem root"
    try:
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        return None
    if resolved == home:
        return "the user home directory"
    if resolved == home.parent:
        return "the directory holding every user profile"
    return None


def _regular_file_stat(entry: os.DirEntry) -> os.stat_result | None:
    """stat a regular file entry, or None for a link/reparse point/non-file."""
    try:
        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
            return None
        stat = entry.stat(follow_symlinks=False)
    except OSError:
        return None
    if getattr(stat, "st_file_attributes", 0) & _REPARSE_POINT:
        return None
    return stat


def snapshot_workspace(cwd: str | Path) -> dict[str, tuple[int, int]] | None:
    """Map posix-relative paths to (mtime_ns, size). Skip SKIP_DIR_NAMES at
    any depth. Symlink files are not followed and are omitted.

    Returns None when no usable snapshot could be taken: cwd is a home or
    filesystem root, a budget is zero, or the walk hit its file/time budget.
    """
    root = Path(cwd)
    if not root.is_dir():
        return {}
    unsafe = unsafe_root_reason(root)
    if unsafe is not None:
        log.warning(
            "workspace snapshot skipped: cwd %s is %s; dispatch with a project "
            "folder so files_changed stays meaningful",
            root,
            unsafe,
        )
        return None
    max_files, max_seconds = snapshot_budget()
    if max_files <= 0 or max_seconds <= 0:
        return None
    deadline = time.monotonic() + max_seconds
    found: dict[str, tuple[int, int]] = {}
    stack = [str(root)]
    prefix_len = _root_prefix_len(str(root))
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            # Junctions/mounts pass is_dir(follow_symlinks=False)
                            # but point outside cwd; traversing them attributes
                            # foreign files as workspace writes (E2).
                            # DirEntry.is_junction needs Python 3.12; elsewhere
                            # compare realpath against the canonicalized parent:
                            # a junction resolves elsewhere while normal dirs,
                            # cloud (OneDrive) reparse dirs and POSIX mounts
                            # resolve to themselves and stay traversable.
                            if hasattr(entry, "is_junction"):
                                is_junction = entry.is_junction()
                            else:
                                expected = os.path.join(
                                    os.path.realpath(os.path.dirname(entry.path)),
                                    entry.name,
                                )
                                is_junction = os.path.realpath(entry.path) != expected
                            if entry.name not in SKIP_DIR_NAMES and not is_junction:
                                stack.append(entry.path)
                        else:
                            st = _regular_file_stat(entry)
                            if st is None:
                                continue
                            rel = entry.path[prefix_len:].replace(os.sep, "/")
                            found[rel] = (st.st_mtime_ns, st.st_size)
                            if len(found) > max_files:
                                log.warning(
                                    "workspace snapshot aborted: %s holds more than %d files; "
                                    "raise AGENT_BRIDGE_SNAPSHOT_MAX_FILES or dispatch with a "
                                    "smaller project folder",
                                    root,
                                    max_files,
                                )
                                return None
                    except OSError:
                        continue
        except OSError:
            continue
        if time.monotonic() > deadline:
            log.warning(
                "workspace snapshot aborted: walking %s exceeded %.1fs at %d files; "
                "raise AGENT_BRIDGE_SNAPSHOT_MAX_SECONDS or dispatch with a smaller "
                "project folder",
                root,
                max_seconds,
                len(found),
            )
            return None
    return found


def changed_since(cwd: str | Path, before: dict[str, tuple[int, int]] | None) -> list[str]:
    if before is None:
        return []
    after = snapshot_workspace(cwd)
    if after is None:
        return []
    changed = set()
    for rel, meta in after.items():
        if before.get(rel) != meta:
            changed.add(rel)
    for rel in before:
        if rel not in after:
            changed.add(rel)
    return sorted(changed)


def normalize_changed_paths(cwd: str | Path, paths: list[str]) -> list[str]:
    inside, _outside = classify_changed_paths(cwd, paths)
    return inside


def classify_changed_paths(
    cwd: str | Path, paths: list[str]
) -> tuple[list[str], list[str]]:
    """Split reported paths into (inside-cwd rel, outside-cwd abs).

    A path that resolves outside the workspace is reported as its resolved
    absolute form in the second list — never folded into an inside path the
    way ``../x`` used to collapse to ``x`` (E3).
    """
    root = Path(cwd).resolve()
    seen_in: set[str] = set()
    seen_out: set[str] = set()
    inside: list[str] = []
    outside: list[str] = []
    for raw in paths:
        if not raw or not isinstance(raw, str):
            continue
        rel, out = _classify_path(raw, root)
        if rel and not _ignored_rel(rel) and rel not in seen_in:
            seen_in.add(rel)
            inside.append(rel)
        elif out and out not in seen_out:
            seen_out.add(out)
            outside.append(out)
    return inside, outside


def merge_files_changed(
    cwd: str | Path,
    reported: list[str],
    before: dict[str, tuple[int, int]] | None,
) -> tuple[list[str], list[str]]:
    """(inside-cwd rel paths, outside-cwd abs paths)."""
    inside, outside = classify_changed_paths(cwd, reported)
    disk = changed_since(cwd, before)
    merged = inside + [rel for rel in disk if rel not in set(inside)]
    return merged, outside


def _classify_path(raw: str, root: Path) -> tuple[str | None, str | None]:
    """(inside rel | None, outside absolute | None). Both None = unusable."""
    text = raw.strip()
    if text.startswith("file://"):
        text = text[7:]
        if text.startswith("/") and len(text) >= 3 and text[2] == ":":
            text = text[1:]
    path = Path(text)
    try:
        resolved = path.resolve() if path.is_absolute() else (root / path).resolve()
    except (OSError, ValueError, RuntimeError):
        resolved = None
    if resolved is not None:
        try:
            rel = resolved.relative_to(root).as_posix()
        except ValueError:
            return None, resolved.as_posix()
        if rel in {".", "..", ""}:
            return None, None
        return rel, None
    # Unresolvable: keep prior lenient behavior for relative strings, but a
    # leading ../ can never be proven inside — report it as outside instead
    # of folding it into the workspace (E3). Check the traversal BEFORE
    # lstrip, which would otherwise eat the leading ../ as well.
    if not path.is_absolute():
        posix = path.as_posix()
        if posix.startswith("../") or posix == "..":
            # files_outside_cwd is an absolute-path field: return the lexical
            # absolute form (root-joined, normalized, no symlink resolution).
            return None, Path(os.path.normpath(root / path)).as_posix()
        rel = posix.lstrip("./")
        if rel in {".", "..", ""}:
            return None, None
        return rel, None
    return None, path.as_posix()


def _root_prefix_len(root: str) -> int:
    return len(root.rstrip(os.sep)) + 1


def _ignored_rel(rel: str) -> bool:
    return any(part in SKIP_DIR_NAMES for part in rel.split("/")[:-1])


def collect_update_paths(obj: object, into: set[str]) -> None:
    if obj is None:
        return
    if hasattr(obj, "model_dump"):
        obj = obj.model_dump(mode="json", by_alias=True, exclude_none=True)
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in _PATH_KEYS and isinstance(value, str) and value.strip():
                into.add(value.strip())
            else:
                collect_update_paths(value, into)
    elif isinstance(obj, list):
        for item in obj:
            collect_update_paths(item, into)
