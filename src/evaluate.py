"""Score pipeline outputs against the answer key.

This module is the only code allowed to read data/answer_key/.
A predicted line is correct when it aligns to a key line by line number and
quantity, unit, and ridgeline part number all match. A null part matches only
a null expected part.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from src.config import DATA_DIR, OUTPUT_DIR, REVIEW_THRESHOLD

ROOT = Path(__file__).resolve().parents[1]
RFQ_IDS = ("rfq_01_email", "rfq_02_clearwater", "rfq_03_tricounty")
THRESHOLDS = [round(0.50 + 0.05 * step, 2) for step in range(10)]


def main() -> None:
    scored = [score_rfq(rfq_id) for rfq_id in RFQ_IDS]
    results = build_results(scored)
    destination = ROOT / "evaluation" / "results.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print_report(results, scored)


def score_rfq(rfq_id: str) -> dict[str, Any]:
    predicted = _read_json(ROOT / OUTPUT_DIR / f"{rfq_id}.json")
    expected = _read_json(ROOT / DATA_DIR / "answer_key" / f"{rfq_id}.json")
    predicted_lines = _by_line(predicted.get("lines") or [])
    expected_lines = _by_line(expected.get("lines") or [])
    extra_numbers = sorted(set(predicted_lines) - set(expected_lines))
    missing_numbers = sorted(set(expected_lines) - set(predicted_lines))
    return {
        "rfq_id": rfq_id,
        "predicted_lines": predicted_lines,
        "expected_lines": expected_lines,
        "extra_lines": [
            {"rfq_id": rfq_id, "line": number, "as_written": predicted_lines[number].get("as_written")}
            for number in extra_numbers
        ],
        "missing_lines": missing_numbers,
    }


def build_results(scored: list[dict[str, Any]]) -> dict[str, Any]:
    key_pairs = [
        (item["predicted_lines"].get(number), expected)
        for item in scored
        for number, expected in item["expected_lines"].items()
    ]
    predicted_pairs = [
        (predicted, item["expected_lines"].get(number))
        for item in scored
        for number, predicted in item["predicted_lines"].items()
    ]
    n_key_lines = len(key_pairs)
    extraction_hits = sum(1 for predicted, expected in key_pairs if _extraction_match(predicted, expected))
    predicted_parts = [
        (predicted, expected)
        for predicted, expected in predicted_pairs
        if _part(predicted) is not None
    ]
    precision_hits = sum(1 for predicted, expected in predicted_parts if _part_match(predicted, expected))
    expected_parts = [
        (predicted, expected)
        for predicted, expected in key_pairs
        if _part(expected) is not None
    ]
    recall_hits = sum(1 for predicted, expected in expected_parts if _part_match(predicted, expected))
    abstentions = [
        (predicted, expected)
        for predicted, expected in key_pairs
        if _part(expected) is None
    ]
    abstention_hits = sum(
        1
        for predicted, expected in abstentions
        if predicted is not None and _part(predicted) is None and bool(predicted.get("needs_review"))
    )
    auto_accepted = [pair for pair in predicted_pairs if not bool(pair[0].get("needs_review"))]
    auto_accepted_correct = sum(1 for predicted, expected in auto_accepted if _correct(predicted, expected))
    wrong = [pair for pair in predicted_pairs if not _correct(pair[0], pair[1])]
    wrong_caught = sum(1 for predicted, _expected in wrong if bool(predicted.get("needs_review")))

    return {
        "threshold": _ratio(REVIEW_THRESHOLD, 1, empty=REVIEW_THRESHOLD),
        "extraction_accuracy": _ratio(extraction_hits, n_key_lines),
        "match_precision": _ratio(precision_hits, len(predicted_parts), empty=1.0),
        "match_recall": _ratio(recall_hits, len(expected_parts), empty=1.0),
        "additional_metrics": {
            "line_count_match": {
                item["rfq_id"]: {
                    "predicted": len(item["predicted_lines"]),
                    "expected": len(item["expected_lines"]),
                    "match": len(item["predicted_lines"]) == len(item["expected_lines"]),
                }
                for item in scored
            },
            "abstention_accuracy": _ratio(abstention_hits, len(abstentions), empty=1.0),
            "auto_accept_rate": _ratio(len(auto_accepted), len(predicted_pairs)),
            "auto_accept_precision": _ratio(auto_accepted_correct, len(auto_accepted), empty=1.0),
            "review_catch_rate": _ratio(wrong_caught, len(wrong), empty=1.0),
            "accuracy_by_match_method": _accuracy_by_method(predicted_pairs),
            "threshold_sweep": {
                f"{threshold:.2f}": _threshold_metrics(predicted_pairs, threshold)
                for threshold in THRESHOLDS
            },
            "n_key_lines": n_key_lines,
            "extra_predicted_lines": [
                extra
                for item in scored
                for extra in item["extra_lines"]
            ],
        },
    }


def print_report(results: dict[str, Any], scored: list[dict[str, Any]]) -> None:
    metrics = results["additional_metrics"]
    print(f"RFQ evaluation  review threshold {results['threshold']:.2f}")
    print()
    print(f"{'metric':<28}{'value':>8}")
    print("-" * 36)
    for name in ("extraction_accuracy", "match_precision", "match_recall"):
        print(f"{name:<28}{results[name]:>8.3f}")
    print()
    print(f"{'rfq_id':<28}{'predicted':>10}{'expected':>10}{'match':>8}")
    print("-" * 56)
    for rfq_id, counts in metrics["line_count_match"].items():
        label = "yes" if counts["match"] else "no"
        print(f"{rfq_id:<28}{counts['predicted']:>10}{counts['expected']:>10}{label:>8}")
    print()
    print(f"{'metric':<28}{'value':>8}")
    print("-" * 36)
    for name in (
        "abstention_accuracy",
        "auto_accept_rate",
        "auto_accept_precision",
        "review_catch_rate",
    ):
        print(f"{name:<28}{metrics[name]:>8.3f}")
    print(f"{'n_key_lines':<28}{metrics['n_key_lines']:>8}")
    extras = metrics["extra_predicted_lines"]
    print(f"{'extra_predicted_lines':<28}{len(extras):>8}")
    for extra in extras:
        print(f"  {extra['rfq_id']} line {extra['line']}: {extra.get('as_written')}")
    print()
    print(f"{'match_method':<28}{'accuracy':>8}{'n':>6}")
    print("-" * 42)
    for method, stats in metrics["accuracy_by_match_method"].items():
        print(f"{method:<28}{stats['accuracy']:>8.3f}{stats['n']:>6}")
    print()
    print(f"{'threshold':>10}{'auto_accept_rate':>18}{'auto_accept_precision':>22}")
    print("-" * 50)
    for threshold, row in metrics["threshold_sweep"].items():
        print(f"{threshold:>10}{row['auto_accept_rate']:>18.3f}{row['auto_accept_precision']:>22.3f}")
    mismatches = _mismatches(scored)
    if mismatches:
        print()
        print("mismatches")
        for row in mismatches:
            print(f"  {row}")


def _threshold_metrics(
    predicted_pairs: list[tuple[dict[str, Any], dict[str, Any] | None]],
    threshold: float,
) -> dict[str, float]:
    accepted = [
        (predicted, expected)
        for predicted, expected in predicted_pairs
        if _would_auto_accept(predicted, threshold)
    ]
    correct = sum(1 for predicted, expected in accepted if _correct(predicted, expected))
    return {
        "auto_accept_rate": _ratio(len(accepted), len(predicted_pairs)),
        "auto_accept_precision": _ratio(correct, len(accepted), empty=1.0),
    }


def _would_auto_accept(predicted: dict[str, Any], threshold: float) -> bool:
    confidence = predicted.get("confidence")
    if confidence is None or float(confidence) < threshold:
        return False
    return not list(predicted.get("flags") or [])


def _accuracy_by_method(
    predicted_pairs: list[tuple[dict[str, Any], dict[str, Any] | None]],
) -> dict[str, dict[str, float | int]]:
    grouped: dict[str, list[tuple[dict[str, Any], dict[str, Any] | None]]] = {}
    for predicted, expected in predicted_pairs:
        method = predicted.get("match_method") or "null"
        grouped.setdefault(str(method), []).append((predicted, expected))
    return {
        method: {
            "accuracy": _ratio(
                sum(1 for predicted, expected in pairs if _part_match(predicted, expected)),
                len(pairs),
            ),
            "n": len(pairs),
        }
        for method, pairs in grouped.items()
    }


def _mismatches(scored: list[dict[str, Any]]) -> list[str]:
    rows: list[str] = []
    for item in scored:
        for number, expected in item["expected_lines"].items():
            predicted = item["predicted_lines"].get(number)
            if predicted is None:
                rows.append(f"{item['rfq_id']} line {number}: missing")
                continue
            problems = []
            if not _same_quantity(predicted.get("quantity"), expected.get("quantity")):
                problems.append(f"quantity {predicted.get('quantity')} != {expected.get('quantity')}")
            if predicted.get("unit") != expected.get("unit"):
                problems.append(f"unit {predicted.get('unit')} != {expected.get('unit')}")
            if _part(predicted) != _part(expected):
                problems.append(f"part {_part(predicted)} != {_part(expected)}")
            if problems:
                rows.append(f"{item['rfq_id']} line {number}: " + "; ".join(problems))
        for number in sorted(set(item["predicted_lines"]) - set(item["expected_lines"])):
            rows.append(f"{item['rfq_id']} line {number}: extra predicted line")
    return rows


def _extraction_match(predicted: dict[str, Any] | None, expected: dict[str, Any]) -> bool:
    if predicted is None:
        return False
    return _same_quantity(predicted.get("quantity"), expected.get("quantity")) and predicted.get("unit") == expected.get("unit")


def _part_match(predicted: dict[str, Any] | None, expected: dict[str, Any] | None) -> bool:
    if predicted is None or expected is None:
        return False
    return _part(predicted) == _part(expected)


def _correct(predicted: dict[str, Any] | None, expected: dict[str, Any] | None) -> bool:
    if predicted is None or expected is None:
        return False
    return _extraction_match(predicted, expected) and _part_match(predicted, expected)


def _part(line: dict[str, Any] | None) -> str | None:
    if line is None:
        return None
    value = line.get("ridgeline_part_number", line.get("expected_part_number"))
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _same_quantity(predicted: Any, expected: Any) -> bool:
    if predicted is None or expected is None:
        return predicted is None and expected is None
    try:
        return float(predicted) == float(expected)
    except (TypeError, ValueError):
        return predicted == expected


def _ratio(numerator: float, denominator: float, empty: float = 0.0) -> float:
    if denominator == 0:
        return round(float(empty), 3)
    return round(numerator / denominator, 3)


def _by_line(lines: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    return {int(line["line"]): line for line in lines}


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()
