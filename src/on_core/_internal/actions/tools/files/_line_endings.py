"""Line-ending helpers shared by file edit and write tools."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

_CHUNK_SIZE = 64 * 1024
_CRLF_OR_BARE_LF = r"(?:\r\n|(?<!\r)\n)"


def _classify_counts(crlf: int, bare_lf: int, bare_cr: int) -> str | None:
    if crlf > 0 and bare_lf == 0 and bare_cr == 0:
        return "\r\n"
    if bare_lf > 0 and crlf == 0 and bare_cr == 0:
        return "\n"
    return None


def detect_uniform_text_newline(text: str) -> str | None:
    """Return ``'\\r\\n'`` or ``'\\n'`` only when every line break matches.

    Returns ``None`` for mixed endings, any bare CR (treated as literal data),
    or text with no line breaks.
    """
    crlf = text.count("\r\n")
    return _classify_counts(crlf, text.count("\n") - crlf, text.count("\r") - crlf)


def detect_uniform_fd_newline(fd: int, *, chunk_size: int = _CHUNK_SIZE) -> str | None:
    """Stream-check uniform newline (CRLF or LF) on an already-open regular fd.

    Does not close ``fd``. Tracks trailing CR across chunk boundaries so a
    CRLF split across two reads is counted correctly and never fabricated from
    non-adjacent bytes. Returns ``None`` for mixed files, bare CR bytes, or
    files without newlines.
    """
    prev_cr = False
    has_crlf = False
    has_bare_lf = False
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        return None
    while chunk := os.read(fd, chunk_size):
        if prev_cr:
            if chunk.startswith(b"\n"):
                has_crlf = True
                if has_bare_lf:
                    return None
                chunk = chunk[1:]
            else:
                return None
            prev_cr = False
        if chunk.endswith(b"\r"):
            prev_cr = True
            chunk = chunk[:-1]
        crlf = chunk.count(b"\r\n")
        bare_lf = chunk.count(b"\n") - crlf
        bare_cr = chunk.count(b"\r") - crlf
        if bare_cr > 0:
            return None
        if crlf > 0:
            has_crlf = True
        if bare_lf > 0:
            has_bare_lf = True
        if has_crlf and has_bare_lf:
            return None
    if prev_cr:
        return None
    if has_crlf:
        return "\r\n"
    if has_bare_lf:
        return "\n"
    return None


def detect_uniform_file_newline(path: Path, *, chunk_size: int = _CHUNK_SIZE) -> str | None:
    """Stream-check whether a file uses a single uniform newline (CRLF or LF)."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        return detect_uniform_fd_newline(fd, chunk_size=chunk_size)
    finally:
        os.close(fd)


def compile_crlf_pattern(text: str) -> re.Pattern[str]:
    """Compile a regex matching ``text`` with LF matching CRLF or bare LF only.

    Bare CR is never matched as a line break, ``(?<!\\r)\\n`` prevents matching
    the LF half of a CRLF, and trailing ``(?!\\n)`` prevents matching the CR
    half of a CRLF. Runs directly on the original string without copying or
    building per-character offset tables.
    """
    normalized = text.replace("\r\n", "\n")
    pattern = _CRLF_OR_BARE_LF.join(re.escape(part) for part in normalized.split("\n"))
    if normalized.endswith("\r"):
        pattern += r"(?!\n)"
    return re.compile(pattern)
