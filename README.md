# Ridgeline Quote Desk

## Repository

https://github.com/pedrohrbarros/ridgeline-quote-desk

## How to Run

- `python -m venv .venv`
- Activate: `.\.venv\Scripts\Activate.ps1` (Windows) or `source .venv/bin/activate` (macOS/Linux)
- `pip install -r requirements.txt`
- `python -m src.pipeline` writes `outputs/`
- `python -m src.evaluate` prints metrics and writes `evaluation/results.json`
- `python check_submission.py`

## Approach

- One loader per format (email text, PDF table via pdfplumber, Excel via openpyxl) feeds one shared row parser and a pydantic schema. Table columns are mapped by header name, not position (the RPA bot failed on layout changes). Unparseable or vague lines are flagged, never guessed. The photo (`rfq_04`) is a stub.
- Matching order: Ridgeline part number (1.0), then the cross-reference sheet (0.95 clean; 0.7 with a sheet note; 0.5 if the competitor part is duplicated; 0.75 when discontinued, using `replaced_by`, and flagged), then a description fallback. Spec tokens must match; rapidfuzz ranks the rest. An ambiguous match is capped at 0.6. Below 0.6 the item is not carried.
- Most important decision: flag, don't guess. The pipeline is optimized for precision of auto-accepted lines, not coverage.
- No LLM in v1. Rules only, inside Ridgeline's US environment, and no data leaves. Planned fallback: Claude on AWS Bedrock `us-east-1` for free-text extraction, and a vision model in a US region for photos.
- The pipeline never outputs prices. Pricing and stock stay in existing systems. Every quote is approved by a person.
- Stubs: photo OCR/vision, "same as last order" (needs ERP order history), and the LLM fallback.

## Evaluation

`src/evaluate.py` is the only code that reads `data/answer_key/`. It aligns `outputs/rfq_01_email.json`, `rfq_02_clearwater.json`, and `rfq_03_tricounty.json` to those keys by line number. A line is correct when quantity, unit, and part all match. From `evaluation/results.json` (19 key lines, no extra predicted lines; line counts 5/5, 6/6, 8/8):

- `extraction_accuracy` (1.000): key lines whose quantity and unit match exactly, divided by all key lines. A missing line is wrong.
- `match_precision` (1.000): predicted non-null parts that equal `expected_part_number`, divided by predicted non-null parts.
- `match_recall` (1.000): key lines with a non-null expected part that we predicted, divided by key lines with a non-null expected part.
- `abstention_accuracy` (1.000): key lines with a null expected part where we predicted null and `needs_review` is true, divided by key lines with a null expected part.
- `auto_accept_rate` (0.684): lines with `needs_review` false, divided by all predicted lines. `auto_accept_precision` (1.000): auto-accepted lines that are correct, divided by auto-accepted lines.
- `review_catch_rate` (1.000): wrong lines with `needs_review` true, divided by wrong lines (1.0 when there are no wrong lines).
- `accuracy_by_match_method`: description 1.000 (n=5), `ridgeline_part_number` 1.000 (n=1), cross-reference 1.000 (n=11), null 1.000 (n=2).
- Threshold sweep (confidence at or above t and no flags): auto-accept precision stays 1.000 from 0.50 through 0.95. The rate is 0.684 through 0.80, 0.579 at 0.85 and 0.90, and 0.474 at 0.95.
- Operating threshold is 0.80. Precision is already 1.0 at the lowest sweep point (0.50) on this set; 0.80 adds a margin because only 19 lines are labeled. A wrong auto-accept costs more than a review.
- Growing the set: join 6-12 months of past RFQs to the quotes actually sent in the ERP, auto-align lines, have specialists verify a stratified sample (about 200 RFQs by format, customer, and competitor), add every reviewer correction, and keep a holdout of new formats.

## Production

```mermaid
flowchart LR
    Inbox["Inbox (email + attachments)"] --> Router["Format router (txt / pdf / xlsx / image / unknown)"]
    Router --> Extract["Extractors (rules; LLM fallback US region; OCR/vision for images)"]
    Extract --> Schema["Schema validation"]
    Schema --> Match["Matching (RL# to cross-reference to description to optional LLM rerank)"]
    Match --> Conf["Confidence + threshold"]
    Conf --> Review["Review UI (quote specialist)"]
    Review --> ERP["ERP pricing and stock (existing systems)"]
    ERP --> Sent["Quote approved and sent by a person"]
    Router -->|unknown format| Manual["Manual queue with reason and original file"]
    Schema -->|validation fail| Manual
    Review -->|corrections| Store["Corrections store"]
    Store --> Updates["cross-reference updates, labeled eval set, threshold re-tuning"]
    Updates --> Match
    Inbox --> Mon["Monitoring"]
    Router --> Mon
    Extract --> Mon
    Schema --> Mon
    Match --> Mon
    Conf --> Mon
    Review --> Mon
    ERP --> Mon
    Sent --> Mon
    Manual --> Mon
    Mon --> Alerts["Alerts"]
```

### Extraction failures and new formats

- Never dropped: failed lines are flagged; a failed RFQ goes whole to the manual queue with the reason and the original file attached.
- Columns are mapped by header names and quantity patterns, so layout changes do not break extraction.
- An unknown format or a parse-failure spike sends samples to the eval set. Add a loader or route those files to the LLM fallback. A regression eval runs before deploy.

### Monitoring and alerts

- Track review rate, override rate of auto-accepted lines (the main quality signal), parse failures by format and sender, and cross-reference hit rate.
- Track time per quote, latency, and queue backlog. Every stage feeds the monitoring node.
- Alert when the override rate of auto-accepted lines is above 2% in a week, or parse failures are above 10% for a format or sender in a day.
- Alert when the review rate jumps by more than 20 points, on any pipeline error, or when backlog exceeds 1 hour.

### Cost and latency per RFQ

- Rules path: under 1 second and close to $0 per RFQ.
- An LLM fallback on about 30% of RFQs (about 4k tokens) is roughly $0.01-0.03 and 3-8 seconds on those RFQs.
- Photos via vision are about $0.01-0.05 each.
- About 400 RFQs a week is roughly $10-20 a week, against about 75 specialist minutes per RFQ today.

### Learning from reviewer corrections

- Every accept or edit in the review UI is stored with `as_written`, customer, competitor part, and the chosen Ridgeline part.
- Confirmed competitor-to-Ridgeline pairs (2 or more confirmations) are proposed as new cross-reference rows. Duplicates and stale rows get cleaned.
- Customer aliases ("same grease as last order") are learned per customer.
- Every correction becomes a labeled eval example. The threshold is re-tuned monthly from override rates.

### With two more weeks

- LLM extraction fallback (Claude on Bedrock `us-east-1`) with schema-constrained output for free text and email threads.
- Vision/OCR for photos, and an ERP order-history lookup for "same as last order".
- Build the 200-RFQ labeled set from past quotes, add embedding search over the catalog, and integrate with the review UI.
