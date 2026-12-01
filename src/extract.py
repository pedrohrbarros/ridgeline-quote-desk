"""Rules-only RFQ extraction. No LLM calls and no network access."""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from src.config import DATA_DIR
from src.schema import LineItem, RFQDraft

ROOT = Path(__file__).resolve().parents[1]

_HEADER_LINE = re.compile(r"^(from|to|date|subject)\s*:", re.I)
_MESSAGE_SPLIT = re.compile(
    r"-{5,}\s*(?:Forwarded message|Original message)\s*-{5,}",
    re.I,
)
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+\.)\s+(.*)$")
_GREETING = re.compile(r"^\s*(hi|hello)\b", re.I)
_SIGN_OFF = re.compile(r"^\s*(thanks|thank you|regards|best regards|sent from)\b", re.I)

_UNIT_MAP = {
    "ea": "EA",
    "each": "EA",
    "box": "BX",
    "boxes": "BX",
    "bx": "BX",
    "case": "CS",
    "cases": "CS",
    "cs": "CS",
    "pair": "PR",
    "pairs": "PR",
    "pr": "PR",
    "pk": "PK",
    "pack": "PK",
    "packs": "PK",
    "pail": "PAIL",
    "pails": "PAIL",
}
_UNIT_ALT = (
    "each|boxes|box|cases|case|pairs|pair|packs|pack|pails|pail|ea|bx|cs|pr|pk"
)
_PAREN = r"(?:\s*\([^)]*\))*"
# Parentheses may follow a quantity, but they are not part of the quantity phrase.
_AFTER_QTY = rf"(?={_PAREN}\s*$)"
# First matching rule wins. Patterns are applied to the original line.
_QTY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "qty",
        re.compile(rf"\bqty\s+(\d+(?:\.\d+)?)(?:\s+({_UNIT_ALT}))?\b", re.I),
    ),
    (
        "trailing",
        re.compile(
            rf"(?:,\s*|\s-\s*)(\d+(?:\.\d+)?)(?:\s+({_UNIT_ALT}))?{_AFTER_QTY}",
            re.I,
        ),
    ),
    (
        "trailing_unit",
        re.compile(rf"(\d+(?:\.\d+)?)\s+({_UNIT_ALT}){_AFTER_QTY}", re.I),
    ),
    (
        "times",
        re.compile(rf"\bx\s*(\d+(?:\.\d+)?){_AFTER_QTY}", re.I),
    ),
    (
        "leading",
        re.compile(
            rf"^(\d+(?:\.\d+)?)(?!\s*[/'\"\-x×″])(?:\s+({_UNIT_ALT}))?\b",
            re.I,
        ),
    ),
)
_VAGUE_QTY = re.compile(rf"\b(?:a few|some)(?:\s+({_UNIT_ALT}))?\b", re.I)
_PART_RL = re.compile(r"\bRL\d{6}\b", re.I)
_PART_COMPETITOR = re.compile(
    r"\b[A-Za-z]{2,4}-[A-Za-z0-9-]*\d[A-Za-z0-9-]*\b"
)
_SAME_AS_ABOVE = re.compile(r"^\s*same as above but\s+(.+?)\s*$", re.I)
_PREVIOUS_ORDER = re.compile(
    r"\bsame\b(?:\s+\w+){0,8}\s+as last order\b|\bas before\b|\bthe usual\b",
    re.I,
)
_SIZE = re.compile(
    r"(?<![\w/])(?:\d+\s+\d+/\d+|\d+/\d+|\d+(?:\.\d+)?)(?:\s*[\"″”])?"
)
_PREVIOUS_ORDER_NOTE = "Refers to a previous order that is not in the data"
_STOPWORDS = {
    "this",
    "that",
    "with",
    "from",
    "your",
    "have",
    "will",
    "make",
    "bump",
    "fine",
    "both",
    "doing",
    "please",
    "quote",
    "thanks",
    "thank",
    "sent",
    "need",
    "asap",
    "team",
    "same",
    "above",
    "last",
    "order",
    "usual",
    "before",
    "they",
    "them",
    "were",
    "into",
    "over",
    "under",
    "changes",
    "below",
    "right",
    "look",
    "does",
    "send",
    "wont",
    "handle",
    "were",
}


@dataclass
class RawRow:
    kind: str  # "email" or "table"
    text: str = ""
    part: str | None = None
    description: str | None = None
    quantity: Any = None
    unit: str | None = None


@dataclass
class _Qty:
    quantity: int | float | None
    unit: str | None
    unit_explicit: bool
    unclear: bool
    matched: str


def extract(path: str | Path) -> RFQDraft:
    """Load one RFQ file and return a draft of its line items."""
    source = _resolve_input(Path(path))
    if "answer_key" in source.parts:
        raise ValueError("The pipeline cannot read data/answer_key/")

    suffix = source.suffix.lower()
    thread_text = ""
    non_item_rows: list[str] = []
    if suffix == ".txt":
        rows, thread_text, whole_text = _load_email(source)
    elif suffix == ".pdf":
        rows, non_item_rows, whole_text = _load_pdf(source)
    elif suffix == ".xlsx":
        rows, non_item_rows, whole_text = _load_xlsx(source)
    elif suffix in {".png", ".jpg", ".jpeg"}:
        return _stub_draft(source)
    else:
        raise ValueError(f"Unsupported RFQ file type: {suffix}")

    customer_id, customer_name = _match_customer(whole_text)
    return RFQDraft(
        rfq_id=source.stem,
        customer_id=customer_id,
        customer_name=customer_name,
        lines=_parse_rows(rows, thread_text),
        non_item_rows=non_item_rows,
    )


def _resolve_input(path: Path) -> Path:
    if path.is_file():
        return path
    rooted = ROOT / path
    if rooted.is_file():
        return rooted
    return path


def _load_email(path: Path) -> tuple[list[RawRow], str, str]:
    text = path.read_text(encoding="utf-8")
    chunks = _MESSAGE_SPLIT.split(text)
    oldest = chunks[-1]
    thread_text = "\n".join(chunks[:-1])
    item_lines = _email_item_lines(oldest)
    rows = [RawRow(kind="email", text=line) for line in item_lines]
    return rows, thread_text, text


def _email_item_lines(message: str) -> list[str]:
    body = [
        line.strip()
        for line in message.splitlines()
        if not _HEADER_LINE.match(line.strip())
    ]
    bullets = []
    for line in body:
        match = _BULLET.match(line)
        if match:
            bullets.append(match.group(1).strip())
    if bullets:
        return bullets

    items: list[str] = []
    for line in body:
        if not line or line.endswith(":"):
            continue
        if _SIGN_OFF.match(line):
            break
        if _GREETING.match(line):
            continue
        items.append(line)
    return items


def _load_pdf(path: Path) -> tuple[list[RawRow], list[str], str]:
    import pdfplumber

    rows: list[RawRow] = []
    non_items: list[str] = []
    text_parts: list[str] = []
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            page_text = page.extract_text() or ""
            text_parts.append(page_text)
            for table in page.extract_tables() or []:
                table_rows, table_non_items = _rows_from_matrix(table)
                rows.extend(table_rows)
                non_items.extend(table_non_items)
    return rows, non_items, "\n".join(text_parts)


def _load_xlsx(path: Path) -> tuple[list[RawRow], list[str], str]:
    import openpyxl

    workbook = openpyxl.load_workbook(path, data_only=True)
    rows: list[RawRow] = []
    non_items: list[str] = []
    text_parts: list[str] = []
    for sheet in workbook.worksheets:
        matrix = [list(row) for row in sheet.iter_rows(values_only=True)]
        for raw in matrix:
            text_parts.extend(_cell_text(cell) for cell in raw if _cell_text(cell))
        table_rows, table_non_items = _rows_from_matrix(matrix)
        rows.extend(table_rows)
        non_items.extend(table_non_items)
    workbook.close()
    return rows, non_items, "\n".join(text_parts)


def _rows_from_matrix(
    matrix: list[list[Any]],
) -> tuple[list[RawRow], list[str]]:
    rows: list[RawRow] = []
    non_items: list[str] = []
    columns: dict[str, int] | None = None
    for raw in matrix:
        cells = [_cell_text(cell) for cell in raw]
        if columns is None:
            if any("qty" in cell.lower() for cell in cells):
                columns = _map_headers(cells)
            else:
                text = " ".join(cell for cell in cells if cell)
                if text:
                    non_items.append(text)
            continue

        part = _cell_at(cells, columns.get("part"))
        description = _cell_at(cells, columns.get("description"))
        quantity = _cell_at(cells, columns.get("quantity"))
        unit = _cell_at(cells, columns.get("unit"))
        if not part and not quantity:
            text = " ".join(cell for cell in cells if cell)
            if text:
                non_items.append(text)
            continue
        rows.append(
            RawRow(
                kind="table",
                part=part or None,
                description=description or None,
                quantity=quantity or None,
                unit=unit or None,
            )
        )
    return rows, non_items


def _map_headers(cells: list[str]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for index, name in enumerate(cells):
        lowered = name.lower()
        if "part" in lowered or "item #" in lowered:
            role = "part"
        elif "desc" in lowered:
            role = "description"
        elif "qty" in lowered:
            role = "quantity"
        elif "uom" in lowered or "unit" in lowered:
            role = "unit"
        else:
            continue
        mapping.setdefault(role, index)
    return mapping


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _cell_at(cells: list[str], index: int | None) -> str:
    if index is None or index >= len(cells):
        return ""
    return cells[index]


def _stub_draft(path: Path) -> RFQDraft:
    line = _build_line(
        {
            "line": 1,
            "as_written": "entire RFQ",
            "quantity": None,
            "unit": None,
            "ridgeline_part_number": None,
            "match_method": None,
            "confidence": None,
            "needs_review": True,
            "flags": ["stub"],
            "note": "photo source: needs OCR or a vision model",
            "description": "",
            "part_hint": None,
            "unit_explicit": False,
        }
    )
    return RFQDraft(rfq_id=path.stem, lines=[line])


def _parse_rows(rows: list[RawRow], thread_text: str) -> list[LineItem]:
    """One parser for email lines and table rows."""
    parsed: list[LineItem] = []
    pending: list[dict[str, Any]] = []
    for raw in rows:
        if raw.kind == "table":
            fields = _fields_from_table(raw)
        else:
            fields = _fields_from_email(raw.text)
        _apply_reference_rules(fields, pending)
        pending.append(fields)

    sentences = _thread_sentences(thread_text)
    items: list[LineItem] = []
    for number, fields in enumerate(pending, start=1):
        _apply_thread_amendments(fields, sentences)
        fields["line"] = number
        fields["needs_review"] = bool(fields["flags"]) or fields["needs_review"]
        items.append(_build_line(fields))
    return items


def _fields_from_email(text: str) -> dict[str, Any]:
    quantity = _parse_email_quantity(text)
    part_hint = _part_hint_from_text(text)
    description = text
    if quantity.matched:
        description = re.sub(
            re.escape(quantity.matched), " ", description, count=1, flags=re.I
        )
    if part_hint:
        description = re.sub(
            rf"\b{re.escape(part_hint)}\b", " ", description, count=1, flags=re.I
        )
    description = _clean_text(description)
    flags: list[str] = []
    if quantity.unclear:
        flags.append("quantity_unclear")
    return {
        "as_written": text,
        "quantity": quantity.quantity,
        "unit": quantity.unit,
        "unit_explicit": quantity.unit_explicit,
        "description": description,
        "part_hint": part_hint,
        "flags": flags,
        "needs_review": False,
        "note": None,
        "ridgeline_part_number": None,
        "match_method": None,
        "confidence": None,
    }


def _fields_from_table(raw: RawRow) -> dict[str, Any]:
    part = raw.part or ""
    description = raw.description or ""
    if part and description:
        as_written = f"{part} {description}"
    else:
        as_written = part or description
    quantity, unclear = _parse_table_quantity(raw.quantity)
    unit, unit_explicit = _parse_table_unit(raw.unit)
    flags: list[str] = []
    if unclear:
        flags.append("quantity_unclear")
    return {
        "as_written": as_written,
        "quantity": quantity,
        "unit": unit,
        "unit_explicit": unit_explicit,
        "description": _clean_text(description),
        "part_hint": part or None,
        "flags": flags,
        "needs_review": False,
        "note": None,
        "ridgeline_part_number": None,
        "match_method": None,
        "confidence": None,
    }


def _parse_email_quantity(text: str) -> _Qty:
    for _name, pattern in _QTY_RULES:
        match = pattern.search(text)
        if not match:
            continue
        unit_token = match.group(2) if match.lastindex and match.lastindex >= 2 else None
        unit = _canonicalize_unit(unit_token) if unit_token else None
        return _Qty(
            quantity=_number(match.group(1)),
            unit=unit,
            unit_explicit=unit is not None,
            unclear=False,
            matched=match.group(0),
        )

    vague = _VAGUE_QTY.search(text)
    unit = _canonicalize_unit(vague.group(1)) if vague and vague.group(1) else None
    return _Qty(
        quantity=None,
        unit=unit,
        unit_explicit=unit is not None,
        unclear=True,
        matched=vague.group(0) if vague else "",
    )


def _parse_table_quantity(value: str | None) -> tuple[int | float | None, bool]:
    if value is None or not str(value).strip():
        return None, True
    text = str(value).strip()
    if _VAGUE_QTY.search(text):
        return None, True
    if re.fullmatch(r"\d+(?:\.\d+)?", text.replace(",", "")):
        return _number(text.replace(",", "")), False
    return None, True


def _parse_table_unit(value: str | None) -> tuple[str | None, bool]:
    if value is None or not str(value).strip():
        return None, False
    token = re.sub(r"[.\s]+$", "", str(value).strip())
    canonical = _canonicalize_unit(token)
    return (canonical or token.upper()), True


def _canonicalize_unit(token: str | None) -> str | None:
    if not token:
        return None
    return _UNIT_MAP.get(token.strip().lower().rstrip("."))


def _number(token: str) -> int | float:
    if re.fullmatch(r"\d+", token):
        return int(token)
    value = float(token)
    return int(value) if value.is_integer() else value


def _part_hint_from_text(text: str) -> str | None:
    ridgeline = _PART_RL.search(text)
    if ridgeline:
        return ridgeline.group(0).upper()
    competitor = _PART_COMPETITOR.search(text)
    if competitor:
        return competitor.group(0)
    return None


def _apply_reference_rules(fields: dict[str, Any], previous: list[dict[str, Any]]) -> None:
    source = f"{fields['as_written']} {fields['description']}"
    same_as_above = _SAME_AS_ABOVE.match(fields["description"]) or _SAME_AS_ABOVE.match(
        fields["as_written"]
    )
    if same_as_above and previous:
        prior = previous[-1]
        fields["description"] = _replace_size(prior["description"], same_as_above.group(1))
        _add_note(fields, f"Resolved from line {len(previous)}")

    if _PREVIOUS_ORDER.search(source):
        _add_flag(fields, "needs_human_review")
        _add_note(fields, _PREVIOUS_ORDER_NOTE)


def _replace_size(description: str, new_size: str) -> str:
    match = _SIZE.search(description)
    if not match:
        return description
    return description[: match.start()] + new_size.strip() + description[match.end() :]


def _apply_thread_amendments(fields: dict[str, Any], sentences: list[str]) -> None:
    if not sentences:
        return
    nouns = _nouns(f"{fields['description']} {fields['as_written']}")
    if not nouns:
        return
    matched = [sentence for sentence in sentences if _mentions_any(sentence, nouns)]
    if not matched:
        return
    _add_flag(fields, "amended_in_thread")
    _add_note(fields, " ".join(matched))


def _thread_sentences(thread_text: str) -> list[str]:
    sentences: list[str] = []
    for line in thread_text.splitlines():
        stripped = line.strip()
        if not stripped or _HEADER_LINE.match(stripped):
            continue
        parts = re.split(r"(?<=[.!?])\s+", stripped)
        sentences.extend(part.strip() for part in parts if part.strip())
    return sentences


def _nouns(text: str) -> set[str]:
    words = re.findall(r"[A-Za-z]{4,}", text.lower())
    return {word for word in words if word not in _STOPWORDS}


def _mentions_any(sentence: str, nouns: set[str]) -> bool:
    for noun in nouns:
        variants = {noun}
        if noun.endswith("s") and len(noun) > 4:
            variants.add(noun[:-1])
        else:
            variants.add(noun + "s")
        for variant in variants:
            if re.search(rf"\b{re.escape(variant)}\b", sentence, re.I):
                return True
    return False


def _add_flag(fields: dict[str, Any], flag: str) -> None:
    if flag not in fields["flags"]:
        fields["flags"].append(flag)


def _add_note(fields: dict[str, Any], text: str) -> None:
    text = text.strip()
    if not text:
        return
    current = fields.get("note")
    fields["note"] = f"{current} {text}" if current else text


def _clean_text(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip(" \t-–,;:")
    text = re.sub(r"\(\s*\)", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _match_customer(text: str) -> tuple[str | None, str | None]:
    normalized_text = _normalize(text)
    best: tuple[int, str, str] | None = None
    customers_path = ROOT / DATA_DIR / "customers.csv"
    with customers_path.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            name = (row.get("name") or "").strip()
            key = _normalize(name)
            if not key or key not in normalized_text:
                continue
            candidate = (len(key), row.get("customer_id") or "", name)
            if best is None or candidate[0] > best[0]:
                best = candidate
    if best is None:
        return None, None
    return best[1] or None, best[2] or None


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _build_line(fields: dict[str, Any]) -> LineItem:
    try:
        return LineItem.model_validate(fields)
    except ValidationError:
        flags = list(fields.get("flags") or [])
        if "parse_error" not in flags:
            flags.append("parse_error")
        as_written = str(fields.get("as_written") or "").strip() or "unparsed row"
        fallback = {
            "line": fields.get("line") or 1,
            "as_written": as_written,
            "quantity": None,
            "unit": None,
            "ridgeline_part_number": None,
            "match_method": None,
            "confidence": None,
            "needs_review": True,
            "flags": flags,
            "note": fields.get("note"),
            "description": fields.get("description") or "",
            "part_hint": fields.get("part_hint"),
            "unit_explicit": False,
        }
        try:
            return LineItem.model_validate(fallback)
        except ValidationError:
            return LineItem(
                line=int(fields.get("line") or 1),
                as_written="unparsed row",
                needs_review=True,
                flags=["parse_error"],
            )
