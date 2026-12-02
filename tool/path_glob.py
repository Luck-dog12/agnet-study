"""Pure POSIX full-path glob matching on every supported Python version."""

from __future__ import annotations

from fnmatch import translate
from functools import lru_cache
from pathlib import PurePosixPath
import re


@lru_cache(maxsize=512)
def _segment_pattern(pattern: str, case_sensitive: bool) -> re.Pattern[str]:
    return re.compile(translate(pattern), 0 if case_sensitive else re.IGNORECASE)


def _normalized_path(value: str) -> str:
    path = PurePosixPath(value)
    return str(path) if path.parts else ""


def full_match(path: str, pattern: str, *, case_sensitive: bool = True) -> bool:
    """Match the entire path, with ``**`` as the only cross-directory wildcard.

    Like ``PurePosixPath.full_match``, normalize redundant separators and dots,
    include hidden names, and preserve the separator before a final ``**``.
    Matching each segment separately prevents ``*``, ``?`` or a character class
    from granting access across a directory boundary. No filesystem is read.
    """
    parts = _normalized_path(path).split("/")
    patterns: list[str] = []
    for part in _normalized_path(pattern).split("/"):
        if part == "**" and patterns and patterns[-1] == "**":
            continue
        patterns.append(part)

    # Positions of the next path segment. Iteration avoids recursion limits for
    # deep paths; collapsing equivalent positions bounds repeated-** work.
    positions = {0}
    for index, part in enumerate(patterns):
        if part == "**":
            if index == len(patterns) - 1:
                # a/** requires a slash after a; a alone must not match it.
                return any(position < len(parts) for position in positions)
            positions = set(range(min(positions), len(parts) + 1))
        else:
            matcher = _segment_pattern(part, case_sensitive)
            positions = {
                position + 1
                for position in positions
                if position < len(parts)
                and (part != "*" or parts[position])
                and matcher.match(parts[position]) is not None
            }
        if not positions:
            return False
    return len(parts) in positions
