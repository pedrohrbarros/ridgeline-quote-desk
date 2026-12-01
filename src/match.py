"""Rules-only catalog matching. Prices are never loaded or copied."""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field

from rapidfuzz import fuzz

from src.config import DATA_DIR, REVIEW_THRESHOLD
from src.extract import ROOT
from src.schema import LineItem, RFQDraft

_RL_PART = re.compile(r"^RL\d{6}$", re.I)
_COMPETITOR_PART = re.compile(r"^[A-Za-z]{2,4}-[A-Za-z0-9-]*\d[A-Za-z0-9-]*$")
_TOKEN = re.compile(r"[a-z0-9][a-z0-9/\-\.]*")
_ABBREVIATIONS = (
    (re.compile(r"\bgr\s*5\b"), "grade 5"),
    (re.compile(r"\bgr\s*8\b"), "grade 8"),
    (re.compile(r"\bhyd\b"), "hydraulic"),
    (re.compile(r"\bfp\b"), "full port"),
    (re.compile(r"\bss\b"), "stainless steel"),
)
_MATCH_FLOOR = 0.6
_AMBIGUOUS_MARGIN = 0.05


@dataclass
class Product:
    part_number: str
    description: str
    unit: str
    status: str
    replaced_by: str | None
    normalized: str
    tokens: list[str]


@dataclass
class CrossReference:
    competitor_part_number: str
    ridgeline_part_number: str
    notes: str


@dataclass
class Catalog:
    products_by_part: dict[str, Product]
    units: set[str]
    active: list[Product]
    cross_references: dict[str, list[CrossReference]] = field(default_factory=dict)

    def product(self, part_number: str | None) -> Product | None:
        if not part_number:
            return None
        return self.products_by_part.get(part_number.upper())


_CATALOG: Catalog | None = None


def match_line(line: LineItem, catalog: Catalog | None = None) -> LineItem:
    """Match one line. Stub and previous-order lines stay unmatched."""
    if "stub" in line.flags or "needs_human_review" in line.flags:
        _clear_match(line)
        return line

    books = catalog or load_catalog()
    hint = (line.part_hint or "").strip()
    if hint and _RL_PART.fullmatch(hint):
        product = books.product(hint)
        if product is not None:
            _assign(line, product.part_number, "ridgeline_part_number", 1.0)
            _apply_units(line, product, books.units)
            return line

    if hint and hint.lower() in books.cross_references:
        _match_cross_reference(line, books.cross_references[hint.lower()], books)
        return line

    missing_competitor = ""
    if hint and _COMPETITOR_PART.fullmatch(hint):
        missing_competitor = f"Competitor part {hint} not in cross-reference"
    _match_description(line, books, missing_competitor)
    return line


def match_draft(draft: RFQDraft, catalog: Catalog | None = None) -> RFQDraft:
    books = catalog or load_catalog()
    for line in draft.lines:
        match_line(line, books)
    return draft


def validate(draft: RFQDraft) -> RFQDraft:
    """needs_review when confidence is missing, below the threshold, or any flag is set."""
    for line in draft.lines:
        line.needs_review = (
            line.confidence is None
            or line.confidence < REVIEW_THRESHOLD
            or bool(line.flags)
        )
    return draft


def load_catalog() -> Catalog:
    global _CATALOG
    if _CATALOG is None:
        _CATALOG = _read_catalog()
    return _CATALOG


def _read_catalog() -> Catalog:
    data_dir = ROOT / DATA_DIR
    products_by_part: dict[str, Product] = {}
    units: set[str] = set()
    with (data_dir / "products.csv").open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            part_number = (row.get("part_number") or "").strip().upper()
            description = row.get("description") or ""
            unit = (row.get("unit") or "").strip().upper()
            normalized = normalize_text(description)
            product = Product(
                part_number=part_number,
                description=description,
                unit=unit,
                status=(row.get("status") or "").strip().lower(),
                replaced_by=(row.get("replaced_by") or "").strip().upper() or None,
                normalized=normalized,
                tokens=tokenize(normalized),
            )
            products_by_part[part_number] = product
            if unit:
                units.add(unit)

    grouped: dict[str, list[CrossReference]] = {}
    with (data_dir / "cross_reference.csv").open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            competitor_part = (row.get("competitor_part_number") or "").strip()
            if not competitor_part:
                continue
            grouped.setdefault(competitor_part.lower(), []).append(
                CrossReference(
                    competitor_part_number=competitor_part,
                    ridgeline_part_number=(row.get("ridgeline_part_number") or "").strip().upper(),
                    notes=(row.get("notes") or "").strip(),
                )
            )

    active = [
        product
        for product in products_by_part.values()
        if product.status == "active"
    ]
    return Catalog(
        products_by_part=products_by_part,
        units=units,
        active=active,
        cross_references=grouped,
    )


def normalize_text(text: str) -> str:
    normalized = text.lower().replace("150#", "150 lb")
    normalized = re.sub(r'["“”″]', " in ", normalized)
    for pattern, replacement in _ABBREVIATIONS:
        normalized = pattern.sub(replacement, normalized)
    return re.sub(r"\s+", " ", normalized).strip()


def tokenize(normalized: str) -> list[str]:
    tokens: list[str] = []
    for token in _TOKEN.findall(normalized):
        token = token.rstrip(".-/")
        if token:
            tokens.append(token)
    return tokens


def _match_cross_reference(
    line: LineItem,
    rows: list[CrossReference],
    catalog: Catalog,
) -> None:
    parts: list[str] = []
    notes: list[str] = []
    for row in rows:
        if row.ridgeline_part_number and row.ridgeline_part_number not in parts:
            parts.append(row.ridgeline_part_number)
        if row.notes and row.notes not in notes:
            notes.append(row.notes)

    if len(parts) != 1:
        _assign(line, None, "cross_reference", 0.5)
        _add_flag(line, "xref_ambiguous")
        _add_note(line, "Candidates: " + ", ".join(parts))
        return

    target = catalog.product(parts[0])
    if target is not None and target.status == "discontinued" and target.replaced_by:
        _assign(line, target.replaced_by, "cross_reference", 0.75)
        _add_flag(line, "discontinued_replaced")
        _add_note(
            line,
            "Cross-reference points to "
            f"{target.part_number}, discontinued and replaced by {target.replaced_by}",
        )
        _apply_units(line, catalog.product(target.replaced_by), catalog.units)
        return

    if notes:
        _assign(line, parts[0], "cross_reference", 0.7)
        _add_flag(line, "xref_note")
        _add_note(line, notes[0])
    else:
        _assign(line, parts[0], "cross_reference", 0.95)
    _apply_units(line, target, catalog.units)


def _match_description(line: LineItem, catalog: Catalog, missing_competitor: str) -> None:
    query = normalize_text(line.description)
    query_tokens = tokenize(query)
    spec_tokens = [token for token in query_tokens if any(character.isdigit() for character in token)]
    ranked: list[tuple[float, float, Product]] = []
    for product in catalog.active:
        coverage = _spec_coverage(spec_tokens, product.tokens)
        text_score = fuzz.token_set_ratio(query, product.normalized) / 100
        score = (0.7 * coverage + 0.3 * text_score) if spec_tokens else text_score
        ranked.append((score, text_score, product))
    ranked.sort(key=lambda item: (-item[0], -item[1], item[2].part_number))

    best_score, _best_text, best = ranked[0]
    second_score = ranked[1][0] if len(ranked) > 1 else 0.0
    if best_score < _MATCH_FLOOR:
        _clear_match(line)
        _add_flag(line, "not_carried")
        _add_note(
            line,
            "No catalog product above the match floor "
            f"(best {best.part_number} at {best_score:.2f})",
        )
        if missing_competitor:
            _add_note(line, missing_competitor)
        return

    confidence = float(f"{best_score:.2f}")
    margin = best_score - second_score
    note = ""
    if margin < _AMBIGUOUS_MARGIN:
        confidence = min(confidence, 0.6)
        _add_flag(line, "ambiguous_match")
        second = ranked[1][2]
        note = f"Top matches: {best.part_number}, {second.part_number}"
    if spec_tokens and _spec_coverage(spec_tokens, best.tokens) < 1:
        confidence = min(confidence, 0.6)
        _add_flag(line, "partial_spec_match")
    _assign(line, best.part_number, "description", confidence)
    if note:
        _add_note(line, note)
    if missing_competitor:
        _add_note(line, missing_competitor)
    _apply_units(line, best, catalog.units)


def _spec_coverage(spec_tokens: list[str], product_tokens: list[str]) -> float:
    if not spec_tokens:
        return 1.0
    found = sum(1 for token in spec_tokens if _spec_token_present(token, product_tokens))
    return found / len(spec_tokens)


def _spec_token_present(spec: str, product_tokens: list[str]) -> bool:
    prefix = spec + "-"
    suffix = "-" + spec
    return any(
        token == spec or token.startswith(prefix) or token.endswith(suffix)
        for token in product_tokens
    )


def _apply_units(line: LineItem, product: Product | None, catalog_units: set[str]) -> None:
    if product is None:
        return
    if line.unit is None:
        line.unit = product.unit or None
        if product.unit and product.unit != "EA":
            _add_flag(line, "unit_inferred")
            _add_note(line, f"Unit taken from catalog ({product.unit}), confirm pack size")
        return
    if line.unit not in catalog_units:
        customer_unit = line.unit
        line.unit = product.unit or line.unit
        _add_note(line, f"Customer unit {customer_unit} converted to {line.unit}")


def _assign(
    line: LineItem,
    part_number: str | None,
    method: str | None,
    confidence: float | None,
) -> None:
    line.ridgeline_part_number = part_number
    line.match_method = method  # type: ignore[assignment]
    line.confidence = confidence


def _clear_match(line: LineItem) -> None:
    line.ridgeline_part_number = None
    line.match_method = None
    line.confidence = None


def _add_flag(line: LineItem, flag: str) -> None:
    if flag not in line.flags:
        line.flags.append(flag)


def _add_note(line: LineItem, text: str) -> None:
    text = text.strip()
    if not text:
        return
    line.note = f"{line.note} {text}".strip() if line.note else text
