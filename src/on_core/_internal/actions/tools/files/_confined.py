"""Workspace-confined file opening helpers (TOCTOU symlink defense).

Why this module exists
----------------------
``permissions.py`` validates a path string before a tool runs, while ``write``
and ``edit`` execute inside the unsandboxed host Python process. Between the
permission check and the actual ``open(2)``, a background shell command could
swap a file or parent directory inside ``workspace`` for a symlink pointing
outside ``workspace``.

How confinement works
---------------------
1. Resolve ``workspace`` and verify ``target`` resolves inside it, yielding a
   symlink-free relative path ``rel``.
2. On POSIX (``dir_fd`` + ``O_NOFOLLOW`` + ``O_DIRECTORY``): pin ``workspace``
   with an open directory fd, walk every parent component with ``O_NOFOLLOW``,
   and open the final filename inside that pinned ``parent_fd`` with
   ``O_NOFOLLOW`` — closing the race atomically in the kernel.
3. On Windows (no ``dir_fd`` / ``O_NOFOLLOW``): walk every component rejecting
   symlinks and NTFS reparse points, and re-verify before truncating/writing.
4. When ``workspace is None`` (direct unit-test calls): open ``target`` as-is.
"""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

_SUPPORTS_DIR_FD_NOFOLLOW = (
    os.open in os.supports_dir_fd
    and hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


def _is_link_or_reparse(path: Path) -> bool:
    """Return True if ``path`` is a symlink or Windows NTFS reparse point."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)


def _resolve_confined_relative(target: Path, workspace: Path) -> tuple[Path, Path]:
    """Verify ``target`` resolves inside ``workspace`` and return ``(root, rel)``."""
    # 1. Resolve and verify the workspace root itself exists and is a directory.
    try:
        workspace_root = workspace.resolve(strict=True)
    except OSError as exc:
        raise FileNotFoundError(f"Workspace not found: {workspace}") from exc
    if not workspace_root.is_dir():
        raise NotADirectoryError(f"Workspace is not a directory: {workspace_root}")

    # 2. Resolve target (including any in-workspace symlinks) and enforce containment.
    try:
        resolved = target.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise PermissionError(f"Cannot safely resolve path inside workspace: {target}") from exc
    if not resolved.is_relative_to(workspace_root):
        raise PermissionError(f"Path is outside workspace: {target}")
    return workspace_root, resolved.relative_to(workspace_root)


def _open_parent_fd(
    workspace_root: Path,
    parent_parts: tuple[str, ...],
    *,
    create: bool,
    display: Path,
) -> int:
    """Walk ``parent_parts`` from ``workspace_root`` with ``O_DIRECTORY | O_NOFOLLOW``."""
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | _O_CLOEXEC
    step_flags = dir_flags | os.O_NOFOLLOW
    # 1. Pin the workspace root directory inode; subsequent steps are relative to it.
    cur_fd = os.open(workspace_root, dir_flags)
    try:
        # 2. Step down one directory component at a time without following symlinks.
        for part in parent_parts:
            try:
                next_fd = os.open(part, step_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                if not create:
                    raise FileNotFoundError(f"File not found: {display}") from None
                # Create missing parent dir inside the pinned parent fd, then re-open
                # with O_NOFOLLOW so a concurrent symlink swap cannot win the race.
                try:
                    os.mkdir(part, 0o777, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                try:
                    next_fd = os.open(part, step_flags, dir_fd=cur_fd)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise PermissionError(
                            f"Refusing to follow symlink inside workspace: {display}"
                        ) from exc
                    raise
            except OSError as exc:
                # Distinguish a symlink component (ELOOP / ENOTDIR on macOS/Linux)
                # from a regular file blocking directory traversal.
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    try:
                        st = os.lstat(part, dir_fd=cur_fd)
                    except OSError:
                        st = None
                    if st is not None and stat.S_ISLNK(st.st_mode):
                        raise PermissionError(
                            f"Refusing to follow symlink inside workspace: {display}"
                        ) from exc
                    if not create:
                        raise FileNotFoundError(f"File not found: {display}") from exc
                raise
            # 3. Advance to the verified child directory fd and release the previous one.
            os.close(cur_fd)
            cur_fd = next_fd
    except BaseException:
        os.close(cur_fd)
        raise
    return cur_fd


def _prepare_fallback_leaf(
    workspace_root: Path,
    rel: Path,
    *,
    create_parents: bool,
    display: Path,
) -> Path:
    """Walk ``rel`` without ``dir_fd`` (Windows), rejecting symlinks and reparse points."""
    cur = workspace_root
    # 1. Verify (and optionally create) each parent directory without following links.
    for part in rel.parts[:-1]:
        cur = cur / part
        if cur.exists() or cur.is_symlink():
            if _is_link_or_reparse(cur):
                raise PermissionError(f"Refusing to follow symlink inside workspace: {display}")
            if not cur.is_dir():
                if not create_parents:
                    raise FileNotFoundError(f"File not found: {display}")
                raise NotADirectoryError(f"{cur} is not a directory")
        else:
            if not create_parents:
                raise FileNotFoundError(f"File not found: {display}")
            cur.mkdir(exist_ok=True)
            if _is_link_or_reparse(cur):
                raise PermissionError(f"Refusing to follow symlink inside workspace: {display}")
    # 2. Verify the final leaf path itself is neither a link nor outside workspace.
    leaf = cur / rel.parts[-1]
    _verify_fallback_leaf(leaf, workspace_root, display)
    return leaf


def _verify_fallback_leaf(leaf: Path, workspace_root: Path, display: Path) -> None:
    if _is_link_or_reparse(leaf):
        raise PermissionError(f"Refusing to follow symlink inside workspace: {display}")
    try:
        resolved = leaf.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise PermissionError(f"Cannot safely resolve path inside workspace: {display}") from exc
    if not resolved.is_relative_to(workspace_root):
        raise PermissionError(f"Path is outside workspace: {display}")


@dataclass(frozen=True)
class ConfinedTarget:
    """Target handle unifying POSIX ``dir_fd + O_NOFOLLOW``, Windows fallback, and direct I/O."""

    target: Path | str
    display: Path
    dir_fd: int | None = None
    nofollow: bool = False
    workspace_root: Path | None = None

    def open_fd(self, flags: int, mode: int = 0o666, *, dir_as_not_found: bool = False) -> int:
        """Open the target fd with confinement flags and normalized OS errors."""
        open_flags = flags | _O_CLOEXEC
        if self.nofollow and hasattr(os, "O_NOFOLLOW"):
            open_flags |= os.O_NOFOLLOW
        # On Windows CRT, os.open() on a directory raises EACCES instead of EISDIR.
        if self.dir_fd is None and isinstance(self.target, Path) and self.target.is_dir():
            if dir_as_not_found:
                raise FileNotFoundError(f"File not found: {self.display}")
            raise IsADirectoryError(f"{self.display} is a directory")
        try:
            if self.dir_fd is not None:
                return os.open(self.target, open_flags, mode, dir_fd=self.dir_fd)
            return os.open(self.target, open_flags, mode)
        except FileNotFoundError:
            raise FileNotFoundError(f"File not found: {self.display}") from None
        except IsADirectoryError:
            if dir_as_not_found:
                raise FileNotFoundError(f"File not found: {self.display}") from None
            raise IsADirectoryError(f"{self.display} is a directory") from None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise PermissionError(
                    f"Refusing to follow symlink inside workspace: {self.display}"
                ) from exc
            if exc.errno == errno.ENXIO:
                raise ValueError(
                    f"Target exists and is not a regular file: {self.display}"
                ) from exc
            raise

    def lstat(self) -> os.stat_result:
        """Stat the target without following symlinks (used for write-only files)."""
        if self.dir_fd is not None:
            return os.lstat(self.target, dir_fd=self.dir_fd)
        return os.lstat(self.target)

    def recheck(self) -> None:
        """Re-verify path confinement before writing on platforms without ``O_NOFOLLOW``."""
        if self.workspace_root is not None and isinstance(self.target, Path):
            _verify_fallback_leaf(self.target, self.workspace_root, self.display)


@contextmanager
def confined_target(
    target: Path,
    workspace: Path | None,
    *,
    create_parents: bool = False,
) -> Iterator[ConfinedTarget]:
    """Yield a ``ConfinedTarget`` pinned inside ``workspace`` and release any ``dir_fd`` on exit."""
    # Mode 1: unconfined direct call (unit tests passing workspace=None).
    if workspace is None:
        if create_parents:
            target.parent.mkdir(parents=True, exist_ok=True)
        yield ConfinedTarget(target=target, display=target)
        return

    # 1. Verify target resolves inside workspace and reject the workspace directory itself.
    workspace_root, rel = _resolve_confined_relative(target, workspace)
    if not rel.parts:
        if create_parents:
            raise IsADirectoryError(f"{target} is a directory")
        raise FileNotFoundError(f"File not found: {target}")

    # Mode 2 (POSIX): pin parent directory via dir_fd + O_NOFOLLOW; always close on exit.
    if _SUPPORTS_DIR_FD_NOFOLLOW:
        parent_fd = _open_parent_fd(
            workspace_root, rel.parts[:-1], create=create_parents, display=target
        )
        try:
            yield ConfinedTarget(
                target=rel.parts[-1],
                display=target,
                dir_fd=parent_fd,
                nofollow=True,
            )
        finally:
            os.close(parent_fd)
    # Mode 3 (Windows fallback): walk components checking symlinks/reparse points.
    else:
        leaf = _prepare_fallback_leaf(
            workspace_root, rel, create_parents=create_parents, display=target
        )
        yield ConfinedTarget(target=leaf, display=target, workspace_root=workspace_root)
