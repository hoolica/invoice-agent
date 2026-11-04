# Vendor invoice processing agent

Personal project. This pipeline reads PDF invoices with a multimodal LLM (Gemini or Claude), extracts structured data, then **checks it with deterministic code**: arithmetic, GST/QST/HST, tax numbers, purchase orders, vendors and duplicates. It then decides whether each invoice is **approved**, **needs review** or is **rejected**, and always gives the reason.

> All data (vendors, customers, invoices) is fictional.

## Core idea

**The LLM reads, the code checks.** The model does no math and makes no decisions. It copies what it sees into JSON that follows a schema. Every business rule is tested Python: reproducible and explainable. That is what makes it safe to put a non-deterministic model inside a financial process.

```mermaid
flowchart LR
    A[Invoice PDF] --> B[LLM extraction<br/>Gemini / Claude<br/>structured JSON output]
    B -->|invalid schema| B2[Self-repair<br/>errors sent back to the model]
    B2 --> C
    B --> C[Pydantic validation]
    C --> D[Business rules<br/>totals, GST 5 %, QST 9.975 %,<br/>HST, tax numbers, dates]
    D --> E[Matching<br/>fuzzy vendor + purchase order]
    E --> F[Duplicate detection]
    F --> G{Decision}
    G --> H[(SQLite log<br/>tokens, cost, latency,<br/>prompt version)]
    G --> I[JSON result<br/>+ reasons]
```

## Quick start

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # then paste your GEMINI_API_KEY (Google AI Studio)

# No API key: demo with the mock extractor
python -m invoice_agent process data/invoices --extractor mock --reset

# With Gemini
python -m invoice_agent process data/invoices --extractor gemini --reset
python -m invoice_agent report                   # costs and statuses
python -m invoice_agent eval --extractor gemini  # field-by-field accuracy

pytest -q                                        # 29 tests, no network calls
```

## Test invoices

| File | Scenario | Expected status |
|---|---|---|
| 01_fournitures_laval | Clean invoice | ✅ Approved |
| 02_plomberie_st_hubert | Abbreviated name ("St-Hubert"); QST computed at 9.5 % instead of 9.975 % | 🟡 Review |
| 03_imprimerie_rive_nord | Subtotal above the purchase order | 🟡 Review |
| 04_northbridge_supply_en | In English, Ontario, 13 % HST | ✅ Approved |
| 05_nettoyage_express | Lines ≠ subtotal, closed purchase order, malformed QST number | 🟡 Review |
| 06_fournitures_laval_doublon | Same invoice as 01, sent again | ⛔ Rejected |
| 07_imprimerie_scan | **Scanned** (grayscale, skewed, noisy), no purchase order | 🟡 Review |
| 08_fournisseur_inconnu | Vendor not in the master file | 🟡 Review |

To regenerate the invoices: `python scripts/generate_invoices.py`. The expected results (`data/expected/*.json`) are the reference set for evaluation.

## Design choices

- **Structured output.** The Pydantic schema (`schema.py`) is sent to the model as is: `response_json_schema` for Gemini, a forced tool for Claude. The response is validated again by Pydantic.
- **Reliable API calls.**
  - Retries with exponential backoff, only on transient errors (429, 5xx, network). An invalid key (401) fails right away.
  - If the JSON does not match the schema, the validation errors are sent back to the model for another try (limited number of times).
- **Versioned prompts.** `PROMPT_VERSION` is saved with every transaction and every evaluation, so a regression can be traced to a specific prompt change.
- **Evaluation and regression checks.** `eval` measures field-by-field accuracy against the reference set. `--save-baseline` freezes a baseline; a drop on any field makes the command fail (exit code 1), so it can run in CI before deploying a new prompt or model.
- **Cost tracking.** Input and output tokens (including Gemini thinking tokens), cost from an editable price table, and latency. The SQL views `v_cost_by_model` and `v_status_summary` provide the summaries.
- **Vendor matching.**
  - First by GST number, the most reliable identifier.
  - Otherwise, fuzzy name matching (rapidfuzz) after normalization: accents removed, "St" becomes "Saint", suffixes such as "inc.", "ltée" and "Ltd." dropped.
  - Thresholds: automatic match at 90 and above, needs confirmation between 75 and 90, unknown below.
- **Explainable decisions.** CRITICAL means rejected, ERROR means review, warnings only means approved. Every issue has a code, a severity, a field and a message an accounts payable clerk can read.

## Mapping to a Google Cloud deployment

| Here | In production on GCP |
|---|---|
| `data/invoices` folder | Cloud Storage bucket (upload via signed URL) |
| `python -m invoice_agent process` | Cloud Run or Apps Script triggered when a file arrives |
| SQLite (`transactions`, `invoices`, views) | BigQuery tables and views |
| `vendors.csv`, `purchase_orders.csv` | Reference data synced from the ERP |
| `.env` (API key) | Service account + Secret Manager |

## Known limitations and next steps

- The test set is small (8 synthetic invoices). The next step is to add real anonymized invoices and hard cases: multi-page invoices, handwritten invoices, credit notes.
- No three-way match yet (purchase order ↔ receipt ↔ invoice), and no line-by-line check against the purchase order.
- The model price table is maintained by hand.
- Documents are processed one at a time. Higher volume would need batching and concurrency.
- No human review interface yet for invoices that need review.

## Layout

```
invoice_agent/
  schema.py       Extraction schema (Pydantic)
  prompts.py      Versioned prompts
  extractors.py   Gemini, Claude, mock + retries / self-repair / costs
  validation.py   Deterministic business rules
  matching.py     Vendors (fuzzy matching) and purchase orders
  storage.py      SQLite log and tracking views
  pipeline.py     Orchestration and decision
  evaluate.py     Evaluation against the reference set, regression detection
  cli.py          Command line
data/             Invoices, expected results, vendors, purchase orders
scripts/          Test invoice generation and live demo
tests/            29 pytest tests (no network)
```
