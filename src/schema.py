"""Pydantic models for an extracted RFQ."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

MatchMethod = (
    Literal["ridgeline_part_number", "cross_reference", "description", "llm"] | None
)


def _coerce_quantity(value: Any) -> int | float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("quantity must be a number")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value != value:  # NaN
            raise ValueError("quantity must be a number")
        return int(value) if value.is_integer() else value
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if not text:
            return None
        if re.fullmatch(r"-?\d+", text):
            return int(text)
        if re.fullmatch(r"-?\d+\.\d+", text):
            number = float(text)
            return int(number) if number.is_integer() else number
        raise ValueError("quantity must be a number")
    raise ValueError("quantity must be a number")


class LineItem(BaseModel):
    line: int
    as_written: str
    quantity: int | float | None = None
    unit: str | None = None
    ridgeline_part_number: str | None = None
    match_method: MatchMethod = None
    confidence: float | None = None
    needs_review: bool = False
    flags: list[str] = Field(default_factory=list)
    note: str | None = None
    # Internal fields. RFQDraft.to_output_dict() does not write these.
    description: str = ""
    part_hint: str | None = None
    unit_explicit: bool = False

    @field_validator("as_written")
    @classmethod
    def as_written_not_empty(cls, value: str) -> str:
        text = str(value).strip()
        if not text:
            raise ValueError("as_written must be non-empty")
        return text

    @field_validator("quantity", mode="before")
    @classmethod
    def quantity_whole_numbers_as_int(cls, value: Any) -> int | float | None:
        return _coerce_quantity(value)

    @field_validator("confidence")
    @classmethod
    def confidence_between_zero_and_one(cls, value: float | None) -> float | None:
        if value is None:
            return None
        if not 0 <= value <= 1:
            raise ValueError("confidence must be between 0 and 1")
        return value


_LINE_OUTPUT_KEYS = (
    "line",
    "as_written",
    "quantity",
    "unit",
    "ridgeline_part_number",
    "match_method",
    "confidence",
    "needs_review",
    "flags",
    "note",
)


class RFQDraft(BaseModel):
    rfq_id: str
    customer_id: str | None = None
    customer_name: str | None = None
    lines: list[LineItem]
    non_item_rows: list[str] = Field(default_factory=list)

    def to_output_dict(self) -> dict[str, Any]:
        lines: list[dict[str, Any]] = []
        for item in self.lines:
            row = {key: getattr(item, key) for key in _LINE_OUTPUT_KEYS if key != "note"}
            row["flags"] = list(item.flags)
            if item.note is not None:
                row["note"] = item.note
            lines.append(row)
        return {
            "rfq_id": self.rfq_id,
            "customer_id": self.customer_id,
            "customer_name": self.customer_name,
            "lines": lines,
            "non_item_rows": list(self.non_item_rows),
        }
