"""Messy carrier-identifier parsing: USDOT and MC/MX/FF docket numbers as people paste them.

One grammar serves the search box, carrier URLs, the batch screener and the API, so
``USDOT#264184``, ``DOT 264184``, ``000264184``, ``264184.0``, ``1,451,130``,
``MC-138328``, ``MC# 138328`` and ``mc - 138328`` all mean the same thing everywhere.

Every value returned here is ASCII digits only (1-9 for USDOT, 1-8 for a docket) with the
leading zeros removed, so it can be used in a SoQL clause after the usual re-check. Nothing
here talks to the network.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from typing import Literal

MAX_CELL_CHARS = 64
MAX_DOT_DIGITS = 9
MAX_DOCKET_DIGITS = 8
DOCKET_PREFIXES = ("MC", "MX", "FF")

# [0-9], never \d: \d also matches Unicode digits that Socrata rejects.
_NUM = r"(?P<num>[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.0*)?"
_WORD = r"(?:\s*(?:NUMBER|NUM|NO)(?![A-Z])\.?)?"
_DOT_LABEL = r"(?:U\.?\s?S\.?[\s\-]?)?D\.?O\.?T(?![A-Z])\.?"
_LABELLED_RE = re.compile(
    rf"^(?:(?P<dot>{_DOT_LABEL})|(?P<prefix>MC|MX|FF)(?![A-Z])){_WORD}[\s#:.\-]*{_NUM}$",
    re.IGNORECASE,
)
_BARE_RE = re.compile(rf"^#?\s*{_NUM}$")
# Put a pasted label next to its number before splitting a cell on spaces.
_LABEL_JOIN_RE = re.compile(
    rf"(?i)\b({_DOT_LABEL}|MC|MX|FF){_WORD}[\s#:.\-]*(?=[0-9])",
)
# Something that was meant as an identifier but is not a valid one (named back to the user).
_ATTEMPT_RE = re.compile(
    rf"(?i)^(?:{_DOT_LABEL}|MC|MX|FF)?[\s#:.\-+]*[0-9][0-9\s#:.,\-+/]*$",
)
_WRAP_CHARS = " \t\r\n\"'`()[]{}<> ﻿​"
_TRAIL_CHARS = ",;:"
_DELIMS = ("\t", ";", "|", ",")
_NULL_MARKERS = frozenset({"", "n/a", "na", "none", "null", "nil", "-", "--", "tbd", "unknown", "?", "0"})
_HEADER_KEY_RE = re.compile(r"[^a-z0-9]")
_DOT_HEADER_RE = re.compile(r"^(?:us)?dot(?:number|num|no|id)?$|^carrierdot$")
_DOCKET_HEADER_RE = re.compile(
    r"^(?:mc|mx|ff|mcmx|mcmxff|mcff|docket|mcdocket|docketmc)(?:number|num|no|id)?$"
)


@dataclass(frozen=True)
class Identifier:
    """A validated carrier identifier."""

    kind: Literal["dot", "docket"]
    number: str
    prefix: str | None = None
    # True when the input carried a USDOT/DOT/MC label rather than bare digits.
    explicit: bool = True

    @property
    def label(self) -> str:
        if self.kind == "docket":
            return f"{self.prefix}-{self.number}"
        return self.number

    @property
    def display(self) -> str:
        return self.label if self.kind == "docket" else f"USDOT {self.number}"


@dataclass
class ParsedBatch:
    """Identifiers found in pasted text, in input order and deduplicated."""

    identifiers: list[Identifier] = field(default_factory=list)
    invalid: list[str] = field(default_factory=list)
    duplicates: int = 0
    header: list[str] | None = None


def _clean_cell(raw: str) -> str:
    text = raw.strip(_WRAP_CHARS)
    while text and text[-1] in _TRAIL_CHARS:
        text = text[:-1].strip(_WRAP_CHARS)
    return text


def _digits(num: str, max_digits: int) -> str | None:
    digits = num.replace(",", "").lstrip("0")
    if not digits or len(digits) > max_digits:
        return None
    return digits


def parse_identifier(raw: object) -> Identifier | None:
    """Parse one cell. ``None`` when it is not exactly one valid USDOT or docket number."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        raw = str(raw)
    if not isinstance(raw, str) or len(raw) > MAX_CELL_CHARS * 2:
        return None
    text = " ".join(_clean_cell(raw).split())
    if not text or len(text) > MAX_CELL_CHARS:
        return None
    match = _BARE_RE.match(text)
    if match:
        number = _digits(match.group("num"), MAX_DOT_DIGITS)
        return Identifier("dot", number, explicit=False) if number else None
    match = _LABELLED_RE.match(text)
    if not match:
        return None
    if match.group("prefix"):
        number = _digits(match.group("num"), MAX_DOCKET_DIGITS)
        prefix = match.group("prefix").upper()
        return Identifier("docket", number, prefix=prefix) if number else None
    number = _digits(match.group("num"), MAX_DOT_DIGITS)
    return Identifier("dot", number) if number else None


def looks_like_identifier(raw: str) -> bool:
    """True for a cell that was meant as an identifier (digits, maybe labelled) but is invalid."""
    text = " ".join(_clean_cell(raw).split())
    return bool(text) and len(text) <= MAX_CELL_CHARS and bool(_ATTEMPT_RE.match(text))


def _split_cell_tokens(cell: str) -> list[Identifier] | None:
    """``"264184 239039"`` or ``"USDOT 1 MC 2"`` -> every token, or None if any token is not one."""
    joined = _LABEL_JOIN_RE.sub(lambda m: re.sub(r"[\s.\-]", "", m.group(1)) + "#", cell)
    tokens = [t for t in re.split(r"[\s,;]+", joined) if t.strip(_WRAP_CHARS)]
    if len(tokens) < 2:
        return None
    parsed = [parse_identifier(t) for t in tokens]
    if any(p is None for p in parsed):
        return None
    return [p for p in parsed if p is not None]


def split_row(line: str) -> list[str]:
    """Split one pasted line into cells: tab, then ``;``, then ``|``, then ``,`` (quotes respected)."""
    delimiter = next((d for d in _DELIMS if d in line), None)
    if delimiter is None:
        return [line]
    try:
        return next(csv.reader([line], delimiter=delimiter, skipinitialspace=True))
    except (csv.Error, StopIteration):
        return line.split(delimiter)


def _pick_one(ids: list[Identifier]) -> Identifier:
    """A record row describes one carrier: labelled USDOT, then labelled docket, then the first bare number.

    Same order as the Actor's ``pickOne`` (src/identifiers.js).
    """
    for ident in ids:
        if ident.kind == "dot" and ident.explicit:
            return ident
    for ident in ids:
        if ident.kind == "docket" and ident.explicit:
            return ident
    return ids[0]


def parse_row(line: str) -> tuple[list[Identifier], list[str]]:
    """Identifiers on one pasted line, plus the cells that look like broken identifiers.

    * The whole line as one identifier first (covers ``1,451,130`` and ``MC - 142310``).
    * A row with any free text (a company name, a phone) is one carrier: one identifier.
    * ``USDOT#123, MC-456`` (one USDOT + one docket) is also one carrier: the USDOT.
    * A row of identifiers only (``264184, 239039``) is a list: every identifier.
    """
    whole = parse_identifier(line)
    if whole is not None:
        return [whole], []
    ids: list[Identifier] = []
    broken: list[str] = []
    has_text = False
    for cell in split_row(line):
        cleaned = _clean_cell(cell)
        if not cleaned:
            continue
        ident = parse_identifier(cleaned)
        if ident is not None:
            ids.append(ident)
            continue
        tokens = _split_cell_tokens(cleaned)
        if tokens is not None:
            ids.extend(tokens)
        elif looks_like_identifier(cleaned):
            broken.append(cleaned)
        else:
            has_text = True
    if not ids:
        return [], broken
    dots = [i for i in ids if i.kind == "dot"]
    dockets = [i for i in ids if i.kind == "docket"]
    if has_text or (len(dots) == 1 and len(dockets) == 1):
        return [_pick_one(ids)], []
    return ids, broken


def extract_search_identifier(query: str) -> Identifier | None:
    """The identifier a search-box query stands for, or None for a name search."""
    if not isinstance(query, str):
        return None
    text = query.strip()
    if not text or len(text) > 200:
        return None
    whole = parse_identifier(text)
    if whole is not None:
        return whole
    if not any(d in text for d in _DELIMS):
        return None
    ids, _ = parse_row(text)
    return _pick_one(ids) if ids else None


def _header_columns(cells: list[str]) -> tuple[int | None, int | None]:
    dot_col: int | None = None
    docket_col: int | None = None
    for idx, cell in enumerate(cells):
        key = _HEADER_KEY_RE.sub("", cell.lower())
        if dot_col is None and _DOT_HEADER_RE.match(key):
            dot_col = idx
        elif docket_col is None and _DOCKET_HEADER_RE.match(key):
            docket_col = idx
    return dot_col, docket_col


def _display_row(line: str) -> str:
    text = " ".join(line.replace("﻿", "").split())
    return text if len(text) <= 60 else text[:57] + "..."


def parse_batch_text(text: str, *, max_lines: int = 2000) -> ParsedBatch:
    """Parse a pasted list or CSV/TSV table (header-aware) into deduplicated identifiers.

    With a header row naming a USDOT/DOT and/or MC/docket column, only those columns are
    read (USDOT preferred, docket when the USDOT cell is empty or invalid). Without one,
    each line goes through :func:`parse_row`. Lines that yield nothing are named back in
    ``invalid`` instead of failing the whole batch.
    """
    out = ParsedBatch()
    if not isinstance(text, str):
        return out
    lines = [ln for ln in text.replace("﻿", "").splitlines() if ln.strip()]
    lines = lines[:max_lines]
    seen: set[tuple[str, str | None, str]] = set()

    def add(ident: Identifier) -> None:
        key = (ident.kind, ident.prefix, ident.number)
        if key in seen:
            out.duplicates += 1
            return
        seen.add(key)
        out.identifiers.append(ident)

    dot_col = docket_col = None
    if lines:
        first_cells = [_clean_cell(c) for c in split_row(lines[0])]
        dot_col, docket_col = _header_columns(first_cells)
        if (dot_col is not None or docket_col is not None) and not any(
            parse_identifier(c) for c in first_cells
        ):
            out.header = first_cells
            lines = lines[1:]
        else:
            dot_col = docket_col = None

    for line in lines:
        if out.header is not None:
            cells = split_row(line)
            picked: Identifier | None = None
            for col, kind in ((dot_col, "dot"), (docket_col, "docket")):
                if col is None or col >= len(cells):
                    continue
                ident = parse_identifier(cells[col])
                if ident is not None and kind == "docket" and ident.kind == "dot" and not ident.explicit:
                    # Bare digits under an "MC" header mean MC-<digits>.
                    ident = (
                        Identifier("docket", ident.number, prefix="MC", explicit=False)
                        if len(ident.number) <= MAX_DOCKET_DIGITS
                        else None
                    )
                if ident is not None:
                    picked = ident
                    break
            id_cells = [
                _clean_cell(cells[col]).lower()
                for col in (dot_col, docket_col)
                if col is not None and col < len(cells)
            ]
            if picked is None and any(c not in _NULL_MARKERS for c in id_cells):
                # Misaligned row ("ACME LLC,6962850" under "USDOT,Company"): read the whole row.
                # An empty or "n/a" ID cell means no ID: never take a phone or fleet count instead.
                ids, _ = parse_row(line)
                picked = _pick_one(ids) if ids else None
            if picked is None:
                out.invalid.append(_display_row(line))
            else:
                add(picked)
            continue
        ids, broken = parse_row(line)
        for ident in ids:
            add(ident)
        if not ids:
            out.invalid.append(_display_row(line))
        else:
            out.invalid.extend(_display_row(b) for b in broken)
    return out


def parse_batch_entries(entries: list[object]) -> ParsedBatch:
    """API list entries: each entry is one cell or one pasted line."""
    out = ParsedBatch()
    seen: set[tuple[str, str | None, str]] = set()
    for entry in entries:
        if isinstance(entry, float):
            entry = str(int(entry)) if entry.is_integer() and entry > 0 else repr(entry)
        if isinstance(entry, int) and not isinstance(entry, bool):
            entry = str(entry)
        if not isinstance(entry, str):
            out.invalid.append(_display_row(repr(entry)))
            continue
        if not entry.strip():
            continue
        ids, broken = parse_row(entry)
        if not ids:
            out.invalid.append(_display_row(entry))
            continue
        for ident in ids:
            key = (ident.kind, ident.prefix, ident.number)
            if key in seen:
                out.duplicates += 1
                continue
            seen.add(key)
            out.identifiers.append(ident)
        out.invalid.extend(_display_row(b) for b in broken)
    return out


def merge_batches(*parts: ParsedBatch) -> ParsedBatch:
    """Combine parsed inputs (e.g. API list + pasted text, textarea + uploaded file)."""
    out = ParsedBatch()
    seen: set[tuple[str, str | None, str]] = set()
    for part in parts:
        out.duplicates += part.duplicates
        out.invalid.extend(part.invalid)
        if out.header is None:
            out.header = part.header
        for ident in part.identifiers:
            key = (ident.kind, ident.prefix, ident.number)
            if key in seen:
                out.duplicates += 1
                continue
            seen.add(key)
            out.identifiers.append(ident)
    return out
