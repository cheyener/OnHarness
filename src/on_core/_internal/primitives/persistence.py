"""Application persistence: user paths, JSON documents, and atomic writes.

This is the single physical write outlet for core-owned persisted data.
Callers keep their own schemas and prepare payloads; this module owns path
layout, JSON formatting, merge/create/replace semantics, file permissions,
and atomic replacement.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

from .confined_fs import confined_target, read_confined_bytes

APP_DIR = ".on-harness"  # checkout-local dir in dev and per-project data
APP_NAME = "OnHarness"  # packaged per-user dir on macOS / Windows
XDG_APP_NAME = "on-harness"  # packaged per-user dir on Linux
CONFIG_NAME = "config.json"
PERMISSIONS_NAME = "permissions.json"
MCP_NAME = "mcp.json"
SESSIONS_DIR_NAME = "sessions"
SKILLS_DIR_NAME = "skills"
MEMORIES_DIR_NAME = "memories"
OUTPUTS_DIR_NAME = "outputs"

WriteMode = Literal["replace", "merge", "create"]


def _is_windows() -> bool:
    return os.name == "nt"


def _is_packaged() -> bool:
    """Whether this process runs from a packaged build, not a source checkout.

    ``flet build`` embeds CPython through the Flet runtime, which marks the
    process with ``FLET_PLATFORM``; PyInstaller-based builds (``flet pack``)
    set ``sys.frozen`` and ``sys._MEIPASS``.
    """
    return (
        bool(getattr(sys, "frozen", False))
        or hasattr(sys, "_MEIPASS")
        or "FLET_PLATFORM" in os.environ
    )


def user_dir() -> Path:
    """Return the active application data directory.

    Anything that is not a packaged build is a development run
    (``python -m on_desktop``, ``python src/main.py``, tests, scripts) and keeps
    its files in ``<repo>/.on-harness``. Packaged builds use the per-user
    platform data directory (never inside the app bundle):
    - macOS: ``~/Library/Application Support/OnHarness``
    - Windows: ``%APPDATA%\\OnHarness``
    - Linux/other: ``$XDG_DATA_HOME/on-harness`` (or ``~/.local/share/on-harness``)
    """
    if not _is_packaged():
        # Locate the checkout root by its project metadata, not by a fixed
        # number of parent hops, so moving this module cannot change the path.
        here = Path(__file__).resolve()
        root = next(
            (parent for parent in here.parents if (parent / "pyproject.toml").is_file()),
            here.parents[4],
        )
        return root / APP_DIR
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    if _is_windows():
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        return base / APP_NAME
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg and Path(xdg).is_absolute() else Path.home() / ".local" / "share"
    return base / XDG_APP_NAME


def config_path() -> Path:
    return user_dir() / CONFIG_NAME


def permissions_path() -> Path:
    return user_dir() / PERMISSIONS_NAME


def mcp_path() -> Path:
    return user_dir() / MCP_NAME


def sessions_dir() -> Path:
    return user_dir() / SESSIONS_DIR_NAME


def skills_dir() -> Path:
    return user_dir() / SKILLS_DIR_NAME


def memories_dir() -> Path:
    """Return the directory holding one JSON record per long-term memory."""
    return user_dir() / MEMORIES_DIR_NAME


def outputs_dir(session_id: str, *, subagent: bool = False) -> Path:
    """Return the per-session scratch directory for spilled tool output."""
    if subagent:
        return Path(tempfile.gettempdir()) / f"on-harness-subagent-{session_id}"
    return sessions_dir() / session_id / OUTPUTS_DIR_NAME


def temporary_outputs_dir(session_id: str) -> Path:
    """Return an OS temp directory for spilled output of a standalone session."""
    return Path(tempfile.gettempdir()) / f"on-harness-session-{session_id}"


@dataclass(frozen=True, slots=True)
class DataPaths:
    """Per-Engine persisted directory layout rooted at one data directory."""

    root: Path

    @classmethod
    def default(cls) -> DataPaths:
        return cls(user_dir())

    @classmethod
    def from_dir(cls, directory: Path | str) -> DataPaths:
        return cls(Path(directory).expanduser().resolve())

    @property
    def config_path(self) -> Path:
        return self.root / CONFIG_NAME

    @property
    def permissions_path(self) -> Path:
        return self.root / PERMISSIONS_NAME

    @property
    def mcp_path(self) -> Path:
        return self.root / MCP_NAME

    @property
    def sessions_dir(self) -> Path:
        return self.root / SESSIONS_DIR_NAME

    @property
    def skills_dir(self) -> Path:
        return self.root / SKILLS_DIR_NAME

    @property
    def memories_dir(self) -> Path:
        return self.root / MEMORIES_DIR_NAME

    def outputs_dir(self, session_id: str, *, subagent: bool = False) -> Path:
        if subagent:
            return Path(tempfile.gettempdir()) / f"on-harness-subagent-{session_id}"
        return self.sessions_dir / session_id / OUTPUTS_DIR_NAME


_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


def sanitize_utf8_text(text: str) -> str:
    """Replace unpaired UTF-16 surrogates with U+FFFD so ``text`` is valid UTF-8."""
    if text.isascii():
        return text
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return _SURROGATE_RE.sub("\ufffd", text)


def sanitize_utf8_value(value: object) -> object:
    """Recursively replace unpaired surrogates in JSON-like strings/containers."""
    if isinstance(value, str):
        return sanitize_utf8_text(value)
    if isinstance(value, list):
        changed = False
        items: list[object] = []
        for item in value:
            cleaned = sanitize_utf8_value(item)
            if cleaned is not item:
                changed = True
            items.append(cleaned)
        return items if changed else value
    if isinstance(value, tuple):
        changed = False
        items_t: list[object] = []
        for item in value:
            cleaned = sanitize_utf8_value(item)
            if cleaned is not item:
                changed = True
            items_t.append(cleaned)
        return tuple(items_t) if changed else value
    if isinstance(value, dict):
        changed = False
        out: dict[object, object] = {}
        for k, v in value.items():
            ck = sanitize_utf8_text(k) if isinstance(k, str) else k
            cv = sanitize_utf8_value(v)
            if ck is not k or cv is not v:
                changed = True
            out[ck] = cv
        return out if changed else value
    return value


def read_json_object(path: Path) -> Mapping[str, object] | None:
    """Return a JSON object at ``path``, or None when unreadable/invalid.

    A leading UTF-8 BOM, which some Windows editors add, is ignored.
    """
    try:
        data: object = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError):
        return None
    return data if isinstance(data, Mapping) else None


def write_json(
    path: Path,
    payload: Mapping[str, object],
    *,
    mode: WriteMode = "replace",
    drop_keys: Sequence[str] = (),
    max_bytes: int | None = None,
    confined_root: Path | None = None,
) -> None:
    """Write one JSON document atomically (``0600`` file, ``0700`` dir).

    ``mode`` controls how the on-disk document is combined with ``payload``:

    - ``replace``: write ``payload`` as the whole document.
    - ``merge``: merge ``payload`` into the existing JSON object, preserving
      unknown top-level keys; an unreadable existing file is treated as empty.
    - ``create``: write only when the file does not exist yet.

    ``drop_keys`` removes those top-level keys after combining. When
    ``confined_root`` is set, parent directories and the target leaf are
    verified without following symlinks via ``confined_fs``.
    """
    if mode not in ("replace", "merge", "create"):
        raise ValueError(f"unknown persistence write mode: {mode!r}")
    if not isinstance(payload, Mapping):
        raise TypeError("persistence payload must be a mapping")

    if mode == "create" and path.exists():
        return

    if mode == "merge":
        existing: Mapping[str, object] | None = None
        if confined_root is not None:
            try:
                raw_bytes = read_confined_bytes(confined_root, path)
                loaded: object = json.loads(raw_bytes.decode("utf-8-sig"))
                if isinstance(loaded, Mapping):
                    existing = loaded
            except FileNotFoundError:
                existing = None
            except (OSError, UnicodeError, ValueError):
                existing = None
        else:
            existing = read_json_object(path)
        document: dict[str, object] = dict(existing) if existing is not None else {}
        document.update(payload)
    else:
        document = dict(payload)
    for key in drop_keys:
        document.pop(key, None)

    try:
        text = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    except TypeError as exc:
        raise TypeError(f"could not serialize {path.name}: {exc}") from exc
    except ValueError as exc:
        raise ValueError(f"could not serialize {path.name}: {exc}") from exc

    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        # Unpaired surrogates (e.g. \ud800 or surrogate-escaped filenames)
        # cannot be UTF-8 encoded verbatim; fall back to JSON \uXXXX escapes.
        data = (json.dumps(document, ensure_ascii=True, indent=2) + "\n").encode("utf-8")

    if max_bytes is not None and len(data) > max_bytes:
        raise ValueError(f"{path.name} exceeds the {max_bytes}-byte limit")
    _atomic_write_bytes(path, data, confined_root=confined_root)


def write_text(
    path: Path,
    text: str,
    *,
    encoding: str = "utf-8",
    mode: int = 0o644,
    dir_mode: int = 0o755,
    confined_root: Path | None = None,
) -> None:
    """Atomically write a UTF-8 text file through the shared atomic outlet."""
    try:
        data = text.encode(encoding)
    except UnicodeError as exc:
        raise ValueError(f"could not encode {path.name}: {exc}") from exc
    _atomic_write_bytes(path, data, mode=mode, dir_mode=dir_mode, confined_root=confined_root)


def _atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    mode: int = 0o600,
    dir_mode: int = 0o700,
    confined_root: Path | None = None,
) -> None:
    """Atomically write ``data`` to ``path`` via a private temporary file."""
    temp_name = f".{path.name}.{os.getpid()}.{uuid4().hex}.tmp"
    if confined_root is not None:
        with confined_target(
            confined_root,
            path,
            allow_internal_symlinks=False,
            create_parents=True,
        ) as slot:
            slot.ensure_not_symlink()
            if slot.dir_fd is not None:
                # POSIX confined path: keep temp creation, fsync, fchmod, and
                # atomic rename pinned to the verified parent directory fd.
                flags = (
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_CLOEXEC", 0)
                )
                fd = os.open(temp_name, flags, mode, dir_fd=slot.dir_fd)
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(data)
                        handle.flush()
                        os.fsync(handle.fileno())
                        if hasattr(os, "fchmod"):
                            try:
                                os.fchmod(handle.fileno(), mode)
                            except OSError:
                                pass
                    slot.ensure_not_symlink()
                    os.replace(
                        temp_name,
                        slot.target,
                        src_dir_fd=slot.dir_fd,
                        dst_dir_fd=slot.dir_fd,
                    )
                except BaseException:
                    try:
                        os.unlink(temp_name, dir_fd=slot.dir_fd)
                    except OSError:
                        pass
                    raise
                return
            # Windows fallback: slot.target is a verified absolute Path.
            target_path = Path(slot.target)
            temp = target_path.with_name(temp_name)
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                slot.recheck()
                os.replace(temp, target_path)
            except BaseException:
                try:
                    temp.unlink()
                except OSError:
                    pass
                raise
            return

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.parent.chmod(dir_mode)
    except OSError:
        pass
    temp = path.with_name(temp_name)
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        try:
            path.chmod(mode)
        except OSError:
            pass
    except BaseException:
        try:
            temp.unlink()
        except OSError:
            pass
        raise
