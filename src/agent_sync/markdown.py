"""Shared Markdown structure helpers for document reads, search and chunks.

Callers need the same view of a document: which lines are ATX headings, which
lines sit inside fenced code blocks (where a ``# comment`` is code, not a
heading), and what status the document declares about itself (D41).
"""

import re

_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(\S.*?)[ \t]*$")
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_ENTRY_RE = re.compile(
    r"^ {0,3}(?:[-+*][ \t]+)?(?P<bold>\*\*|__)"
    r"(?P<title>[A-Za-z][A-Za-z0-9_-]*[0-9](?:\.[0-9]+)*"
    r"(?:[.:)]|[ \t]+[-–—])[ \t]+\S.{0,220}?)"
    r"(?P=bold)(?=\s|$)"
)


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


INACTIVE_STATUSES = ("superseded", "deprecated", "obsolete", "archived", "historical",
                     "rejected", "withdrawn", "abandoned", "replaced")
_STATUS_DISPLAY = 80
_KEY_RE = re.compile(r"^([A-Za-z_-]+)[ \t]*:[ \t]*(.*?)[ \t]*$")
_STATUS_LINE_RE = re.compile(r"^[ \t>]*[*_]{0,2}status[*_]{0,2}[ \t]*:[*_]{0,2}[ \t]*(\S.*)$",
                             re.IGNORECASE)
_SUPERSEDED_BY_RE = re.compile(r"\b(?:superseded|replaced)\s+by\s+(.+)$", re.IGNORECASE)
_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)[^)]*\)")


def _clean(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
    return " ".join(value.replace("**", "").replace("__", "").split())


def _target(value: str) -> str:
    link = _LINK_RE.search(value)
    if link:
        return link.group(1)
    word = value.split()[0] if value.split() else ""
    return word.strip("`'\"<>.,;:()[]")


def status(text: str) -> dict:
    """Read a document's declared status, or ``{}`` when it declares none.

    Recognized, in order: a YAML front-matter ``status`` (with optional
    ``superseded_by``); a ``Status:`` line before the first section heading;
    the first line of a ``## Status`` section, as in ADRs. Returns
    ``doc_status`` (short display text), ``superseded_by`` when named, and
    ``inactive: True`` when the status begins with a word such as
    ``superseded`` or ``deprecated``. Nothing else is interpreted.
    """
    lines = text.lstrip("\ufeff").splitlines()
    found = superseded = None
    if lines and lines[0].strip() == "---":
        for line in lines[1:60]:
            if line.strip() in ("---", "..."):
                break
            match = _KEY_RE.match(line)
            if not match:
                continue
            key = match.group(1).lower().replace("-", "_")
            if key == "status" and match.group(2):
                found = _clean(match.group(2))
            elif key == "superseded_by" and match.group(2):
                superseded = _clean(match.group(2))
    if found is None:
        fenced = fenced_lines(lines)
        sections = headings(lines)
        first_section = next((i for i, level, _ in sections if level >= 2), len(lines))
        for index in range(min(first_section, 15)):
            match = None if fenced[index] else _STATUS_LINE_RE.match(lines[index])
            if match:
                found = _clean(match.group(1))
                break
        if found is None:
            for index, level, title in sections:
                if level in (2, 3) and title.strip("# ").casefold() == "status":
                    following = (k for k in range(index + 1, len(lines))
                                 if lines[k].strip() and not fenced[k])
                    k = next(following, None)
                    if k is not None and not headings([lines[k]]):
                        found = _clean(lines[k])
                    break
    if not found:
        return {}
    if superseded is None:
        named = _SUPERSEDED_BY_RE.search(found)
        if named:
            superseded = _target(named.group(1)) or None
    result = {"doc_status": found if len(found) <= _STATUS_DISPLAY
              else found[:_STATUS_DISPLAY - 1].rstrip() + "…"}
    if superseded:
        result["superseded_by"] = superseded
    first = re.match(r"[a-z]+", found.casefold().lstrip("*_`'\" "))
    if first and first.group(0) in INACTIVE_STATUSES:
        result["inactive"] = True
    return result


def headings(lines: list[str], *, entries=False) -> list[tuple[int, int, str]]:
    """Return (line_index, level, title) outside fences.

    Readers can include bold numbered entries as siblings under the last
    heading. Status detection and embedding chunks use only ATX headings.
    """
    found = []
    parent = 0
    for index, (line, fenced) in enumerate(zip(lines, fenced_lines(lines))):
        if fenced:
            continue
        match = _HEADING_RE.match(line)
        if match:
            parent = len(match.group(1))
            found.append((index, parent, match.group(2)))
        elif entries and (entry := _ENTRY_RE.match(line)):
            found.append((index, parent + 1, entry["title"]))
    return found
