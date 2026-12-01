"""Extract, match, and validate every RFQ, then write JSON outputs."""

from __future__ import annotations

import json
from pathlib import Path

from src.config import OUTPUT_DIR, RFQ_DIR
from src.extract import ROOT, extract
from src.match import match_draft, validate
from src.schema import RFQDraft


def run() -> list[RFQDraft]:
    rfq_dir = ROOT / RFQ_DIR
    output_dir = ROOT / OUTPUT_DIR
    output_dir.mkdir(parents=True, exist_ok=True)
    drafts: list[RFQDraft] = []
    for path in sorted(path for path in rfq_dir.iterdir() if path.is_file()):
        if "answer_key" in path.parts:
            continue
        draft = validate(match_draft(extract(path)))
        _write_output(output_dir / f"{path.stem}.json", draft)
        drafts.append(draft)
    return drafts


def _write_output(path: Path, draft: RFQDraft) -> None:
    path.write_text(json.dumps(draft.to_output_dict(), indent=2) + "\n", encoding="utf-8")


def _print_summary(drafts: list[RFQDraft]) -> None:
    header = f"{'rfq_id':<28}{'customer_id':<14}{'lines':>7}{'auto-accepted':>16}{'needs review':>14}"
    print(header)
    print("-" * len(header))
    for draft in drafts:
        needs_review = sum(1 for line in draft.lines if line.needs_review)
        auto_accepted = len(draft.lines) - needs_review
        print(
            f"{draft.rfq_id:<28}{(draft.customer_id or ''):<14}{len(draft.lines):>7}"
            f"{auto_accepted:>16}{needs_review:>14}"
        )


def main() -> None:
    _print_summary(run())


if __name__ == "__main__":
    main()
