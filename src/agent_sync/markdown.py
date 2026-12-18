"""Shared Markdown structure helpers for document reads and semantic chunks.

Both callers need the same view of a document: which lines are ATX headings
and which lines sit inside fenced code blocks, where a ``# comment`` is code,
not a heading.
"""

import re

_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(\S.*?)[ \t]*$")
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def fenced_lines(lines: list[str]) -> list[bool]:
    """Return, per line, whether it belongs to a fenced code block.

    Fence lines themselves count as inside. An unclosed fence runs to the end
    of the document, as in CommonMark.
    """
    inside: list[bool] = []
    fence = ""
    for line in lines:
        match = _FENCE_RE.match(line)
        if fence:
            inside.append(True)
            if match and match.group(1)[0] == fence[0] and len(match.group(1)) >= len(fence) \
                    and not match.group(2).strip():
                fence = ""
        elif match and not (match.group(1)[0] == "`" and "`" in match.group(2)):
            inside.append(True)
            fence = match.group(1)
        else:
            inside.append(False)
    return inside


def headings(lines: list[str]) -> list[tuple[int, int, str]]:
    """Return ``(line_index, level, title)`` for each heading outside fences."""
    found = []
    for index, (line, fenced) in enumerate(zip(lines, fenced_lines(lines))):
        if fenced:
            continue
        match = _HEADING_RE.match(line)
        if match:
            found.append((index, len(match.group(1)), match.group(2)))
    return found
