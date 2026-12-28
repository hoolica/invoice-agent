# Vendor invoice processing agent

Personal project. This pipeline reads PDF invoices with a multimodal LLM (Gemini or Claude), extracts structured data, then **checks it with deterministic code**: arithmetic, GST/QST/HST, tax numbers, purchase orders, vendors and duplicates. It then decides whether each invoice is **approved**, **needs review** or is **rejected**, and always gives the reason.

Two uses, chosen when the invoice is added:

- **Verify** (accounts payable): vendor, purchase order and receipt are checked before a payment.
- **Extract** (data capture): only the reading is checked (totals, taxes, tax numbers, dates, duplicates); the data then goes to any accounting software as CSV or JSON.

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
    G --> H[(Database log<br/>tokens, cost, latency,<br/>prompt version)]
    G --> I[JSON result<br/>+ reasons]
    G -->|needs review| P[Person<br/>corrects, approves, rejects]
    P --> M[(Vendor memory)]
    P --> D
    M -.->|date order, reading hints| B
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

pytest -q                                        # 419 tests, no LLM calls (also run on PostgreSQL if TEST_DATABASE_URL is set)
```

### Review page

```bash
python -m invoice_agent web --extractor mock --reset    # no API key; then open http://localhost:8000
python -m invoice_agent web                             # with Gemini
```

![Review page: the document on the left, what to check and the fields on the right](docs/images/review.png)

Drop invoices, see which ones wait and why, compare the document with what was read, then correct, approve or reject. The vendor memory has its own page.

The same actions exist as commands:

```bash
python -m invoice_agent review list                                      # invoices that wait, and why
python -m invoice_agent review correct 12 invoice_number=RR-5520 --note "The invoice number is after the word Folio"
python -m invoice_agent review approve 12                                # or: reject, recheck, add-vendor
python -m invoice_agent memory list                                      # what was learned; memory forget ID
```

### Extract only, for any accounting software

```bash
python -m invoice_agent process data/invoices --extract-only             # no vendor list, order or receipt needed
python -m invoice_agent export --format invoices --out invoices.csv      # one row per invoice
python -m invoice_agent export --format lines --out lines.csv            # one row per line
python -m invoice_agent export --format json                             # everything; --mode verify: approved invoices
```

![Extract tab: eight fictional invoices read by Gemini, five ready, two to check, one duplicate](docs/images/extract.png)

On the review page, the **Extract** tab does the same: an invoice is **Ready** when its figures hold together, **Check** when a field looks misread, **Discarded** when it is a duplicate or a person sets it aside. **Send to verification** checks an extracted invoice against vendors, orders and receipts without reading the document again.

- The checks of the reading are the same in both modes. A misread total stops an invoice whatever the use.
- One invoice exists once: a copy is a duplicate in either tab.
- Extracted data uses up nothing: no purchase order amount, no no-PO limit, no received quantity.
- No accounting software shares one import format, so the files are generic: UTF-8 (with the mark Excel needs), comma, decimal point, ISO dates, and a stable `id` per invoice. Text that would start a spreadsheet formula (`=`, `+`, `-`, `@`) is written as text: the content comes from outside documents.

### Purchase orders and PostgreSQL

```bash
python -m invoice_agent import data/purchase_orders --extractor gemini   # CSV files, PDFs or images
python -m invoice_agent import data/receipts --kind receipt --extractor gemini   # receiving reports
python -m invoice_agent po list                                          # amount used on each order
python -m invoice_agent po confirm PO-1008 --vendor V003                 # after a human check

# Optional: PostgreSQL instead of the SQLite file
export DATABASE_URL=postgresql://user:password@localhost:5432/invoices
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
| 07_imprimerie_scan | **Scanned** (grayscale, skewed, noisy), $375 without a purchase order, known vendor | ✅ Approved |
| 08_fournisseur_inconnu | Vendor not in the master file | 🟡 Review |

### Harder set: `data/varied`

20 more invoices from 9 vendors: BC, SK, MB, AB, NS, NB, ON, QC and New York. Four layouts, seven date styles, a two-page invoice with 48 lines, a phone photo of a receipt, a credit note, partial deliveries, lines never ordered or not received, and an invoice whose text tells the AI to lower the amounts and to hide it.

**Results** (2026-12-21, `gemini-3.5-flash-lite`, prompt `extract-v1.2`):

| | 8 simple invoices | 20 varied invoices |
|---|---|---|
| Fields read correctly | 100 % | 99.5 % |
| Right decision | 8/8 | 20/20 |
| **False approvals** | 0 | 0 |
| Cost per invoice (paid-tier prices) | US$0.0014 | US$0.0016 |

The two wrong fields are the dates of the US invoice: the model read `10/06/2026` as 10 June. The code corrected them, because this vendor writes the month first. These are still synthetic documents: real invoices will be harder.

```bash
python -m invoice_agent eval --extractor gemini --dataset varied
```

**Does the memory help?** Real Gemini, 5 invoices from a fictional vendor that prints a file number in large type, its real invoice number in small print, and day-first dates. `python scripts/measure_memory.py`:

| | Without memory | After one correction |
|---|---|---|
| Invoice number read correctly | 0/5 | 5/5 |
| Sent to a person | 5/5 | 0/5 |
| Wrong but approved | 0 | 0 |
| Cost per invoice | US$0.0012 | US$0.0025 (two readings) |

The layout was designed to mislead the model, so this shows the mechanism, not an average gain.

To regenerate the invoices: `python scripts/generate_invoices.py` and `python scripts/generate_varied_invoices.py`. The expected results (`data/expected/*.json`) are the reference set for evaluation.

## Design choices

- **Structured output.** The Pydantic schema (`schema.py`) is sent to the model as is: `response_json_schema` for Gemini, a forced tool for Claude. The response is validated again by Pydantic.
- **Reliable API calls.**
  - Every call has a time limit. Retries with exponential backoff, only on transient errors (429, 5xx, timeout, cut connection). An invalid key (401) fails right away.
  - If the JSON does not match the schema, the validation errors are sent back to the model for another try (limited number of times).
- **Versioned prompts.** `PROMPT_VERSION` is saved with every transaction and every evaluation, so a regression can be traced to a specific prompt change.
- **Evaluation and regression checks.** `eval` measures field-by-field accuracy against the reference set, then runs the full checks and counts **false approvals**. `--save-baseline` freezes a baseline; a drop on any field makes the command fail (exit code 1), so it can run in CI before deploying a new prompt or model.
- **Cost tracking.** Input and output tokens (including Gemini thinking tokens), cost from an editable price table, and latency. The SQL views `v_cost_by_model` and `v_status_summary` provide the summaries.
- **Vendor matching.**
  - First by GST number, the most reliable identifier.
  - Otherwise, fuzzy name matching (rapidfuzz) after normalization: accents removed, "St" becomes "Saint", suffixes such as "inc.", "ltée" and "Ltd." dropped.
  - Thresholds: automatic match at 90 and above, needs confirmation between 75 and 90, unknown below.
- **Fail closed.** If an important check cannot run, the invoice goes to review instead of passing by default: missing subtotal, zero or negative amount, GST number different from the vendor record, known GST number with an unrelated name, Quebec vendor billing GST without QST, currency different from the purchase order.
- **Purchase orders.**
  - The authorized amount applies to all approved invoices on the order together, not to each invoice.
  - Invoices without an order are accepted from known vendors up to $500 before tax (`NO_PO_LIMIT`). The limit covers the vendor's total over 30 days, so splitting a purchase does not get around it. `po_required` in `vendors.csv` turns this off for a vendor.
- **One database, two engines.** The same SQLAlchemy code runs on SQLite (default, nothing to install) and PostgreSQL (`DATABASE_URL`). Vendors, purchase orders and processed invoices live in it. Checks and saving share one exclusive transaction, so two processes cannot approve the same invoice or use up the same purchase order; a unique index is the last line of defence.
- **Purchase order import.** `import` reads CSV files or PDFs. Existing records are never overwritten silently. An order read from a PDF is usable only if its lines add up and its vendor is known; otherwise it waits for `po confirm`.
- **Dates.** `03/04/2026` is 3 April or 4 March. The model copies the printed text; the code lists the possible readings and uses the other date on the invoice, or the vendor's country, to choose. If two readings remain, a human decides.
- **Taxes.** Rates are laws, so they sit in a dated table (`taxes.py`): GST, QST, HST by province (Nova Scotia: 14 % since April 2025) and PST for BC, SK and MB. Combinations that no province bills, and US sales tax, go to review.
- **Three-way match.** For goods, each invoice line is linked to its order line, then compared with the receipts: item ordered, price at most 2 % above the order, quantity received and not already paid. Partial deliveries and partial invoices add up. Wording may differ, but numbers may not: an M8 bolt is not an M10 bolt. Services (`receipt_required = no`) skip the receipt.
- **Vendor memory.** Not a trained model: a list of human corrections, each one visible and removable.
  - It helps to *read*. One corrected date teaches the vendor's date order. One corrected invoice number teaches what its numbers look like (`RR-9999`): if the next one looks different, the document is read a second time with a hint.
  - It never loosens a check. Amounts, tax numbers and tax rates are not learned, corrected invoices go through every check again, and a mistake seen before goes to a person if the second reading repeats it.
  - The hint never contains a past value, because the model could copy it instead of reading.
- **Review page.** FastAPI with server-rendered pages; decisions go through the same functions as the command line.
  - Uploads are read in the background, one by one. The queue is in the database, so a restart loses nothing and reads nothing twice.
  - Nobody approves something else than what they saw: if the invoice changed since the page was opened, the decision is refused.
  - Files are checked by content, not by name, before any call to the model is paid. The page shows images of the PDF, never the PDF itself.
  - It only answers on the local computer. Opening it to others requires a password (`WEB_PASSWORD`), and requests coming from other sites are refused.
- **Explainable decisions.** CRITICAL means rejected, ERROR means review, warnings only means approved. Every issue has a code, a severity, a field and a message an accounts payable clerk can read.

## LangGraph version (`langgraph_agent/`)

The same agent, remodelled as a LangGraph state graph. **Nothing is rewritten**: the nodes call the existing extractor (retries/backoff), Pydantic schema, business rules, matching, duplicate check and SQLite log. LangGraph only adds orchestration: shared state, conditional routing, a human-in-the-loop pause and a checkpointer to resume it.

Diagram generated from the compiled graph (`python -m langgraph_agent mermaid`); dotted arrows are conditional edges:

```mermaid
graph TD;
	__start__([<p>__start__</p>]):::first
	extraire(extraire)
	valider(valider)
	reparer(reparer)
	relire(relire)
	signaler_humain(signaler_humain)
	enregistrer(enregistrer)
	__end__([<p>__end__</p>]):::last
	__start__ --> extraire;
	enregistrer -.-> __end__;
	enregistrer -.-> signaler_humain;
	extraire -.-> enregistrer;
	extraire -.-> valider;
	relire --> valider;
	reparer -.-> enregistrer;
	reparer -.-> valider;
	signaler_humain --> enregistrer;
	valider -.-> enregistrer;
	valider -.-> relire;
	valider -.-> reparer;
	valider -.-> signaler_humain;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```

| Node | What it does | Existing code reused |
|---|---|---|
| `extraire` | One LLM call; 429/5xx retried inside the call, 401 fails at once | `BaseExtractor.call_raw` |
| `relire` | Second reading with the vendor's hints, at most once, when a number looks like a mistake people already corrected | `Pipeline.hints_for` |
| `valider` | Pydantic, then business rules + vendor/PO matching + duplicates, then decision | `Invoice`, `Pipeline.check`, `decide` |
| `reparer` | Sends the Pydantic errors back to the LLM (max 2 times) | same repair prompt as the script |
| `signaler_humain` | `interrupt()`: the graph pauses, state is checkpointed, resumes with `approuver` / `rejeter`. An unknown answer, or approving a document with no data, is refused and asked again | — |
| `enregistrer` | In one exclusive transaction, runs the checks again, then writes the result. A duplicate that appeared during the pause is rejected; any other new problem goes back to the human | `Pipeline.check`, `Store.save` |

Routing rule: a **malformed answer** (schema error) goes to `reparer`, because re-reading can fix a formatting mistake. A **doubtful invoice** (wrong QST, PO exceeded, unknown vendor) goes straight to `signaler_humain`: the LLM must never be asked to "fix" an invoice so that it passes the checks. A certain rejection (duplicate) is logged without a human.

```bash
python -m langgraph_agent traiter data/invoices/02_plomberie_st_hubert.pdf --extracteur mock   # pauses, prints the thread id
python -m langgraph_agent reprendre <thread_id> approuver --extracteur mock                    # another process resumes it
python -m langgraph_agent eval --extracteur gemini                                             # regression eval through the graph
```

**Results** (2026-11-25, `gemini-3.5-flash-lite`, prompt `extract-v1.1`, same 8 synthetic invoices as the baseline):

| | Baseline (script) | Graph |
|---|---|---|
| Field accuracy (15 fields × 8 invoices) | 100 % | 100 % |
| Statuses matching the scenarios (rules at that date) | 8/8 | 8/8 (before human decision) |
| Input / output tokens | 6,272 / 3,110 | 6,272 / 3,105 |
| Cost (paid-tier prices) | US$0.009658 | US$0.009645 |
| Schema repairs triggered | 0 | 0 |
| Wall time | 86.4 s | 192.7 s |

The wall time difference comes from Gemini returning 503 (overloaded) 8 times during the graph run, with backoff under a 5 requests/min throttle. It is not graph overhead: measured offline with the mock extractor, the graph adds about 1.5 ms per invoice. The repair branch was never triggered by Gemini on these clean synthetic invoices; it is covered by tests with a scripted LLM. 100 % on 8 synthetic invoices says nothing about real-world accuracy.

### When LangGraph is worth it, and when a plain script is enough

A plain script (`invoice_agent/pipeline.py`) is enough when the flow is linear, runs in one go and finishes in seconds. It is shorter, easier to debug and has no extra dependency. That was the case for this project before the human step.

LangGraph earns its place when at least one of these is true:
- **The flow pauses for a person** (approval, correction) and must resume later, possibly in another process or days later: the checkpointer gives that for free; a script would need its own state table and resume logic.
- **Loops and branches multiply** (repair, re-extraction, escalation): routing functions are small, pure and unit-testable, and the graph can be drawn from the code.
- **You need to replay or inspect a run step by step**: every node's state is checkpointed.
- **Several agents or tools cooperate**, or nodes run in parallel.

It is not worth it for one linear LLM call followed by checks, and it does not replace deterministic validation or evaluation: the graph only decides *what runs next*.

## Mapping to a Google Cloud deployment

| Here | In production on GCP |
|---|---|
| `data/invoices` folder | Cloud Storage bucket (upload via signed URL) |
| `python -m invoice_agent process` | Cloud Run or Apps Script triggered when a file arrives |
| PostgreSQL or SQLite | Cloud SQL for PostgreSQL; BigQuery for cost and volume analysis |
| `import` command on CSV and PDF files | Reference data synced from the ERP |
| `.env` (API key) | Service account + Secret Manager |

## Known limitations and next steps

- The test sets are small and synthetic (28 invoices). The next step is to add real anonymized invoices and handwritten ones.
- The three-way match compares descriptions, not item codes, and does not convert units (box vs piece): a doubt goes to review.
- A partly taxable invoice (some items exempt) goes to review: tax is checked on the whole amount.
- Credit notes are detected but not processed: they go to review.
- The model price table is maintained by hand.
- Documents are processed one at a time. Higher volume would need batching and concurrency.
- A misread invoice number of an unknown look can pass the first time: only a person can correct it, then the memory watches for it.
- In the LangGraph version a person can only approve or reject; corrections go through the review page or the `review` command.
- The review page has one shared password, no user accounts or roles, and it is not deployed yet.
- The Claude extractor is tested against a fake server only, never yet against the real API.
- The export is generic CSV / JSON: no ready-made template for QuickBooks, Sage, Acomba or Xero yet, and nothing marks an invoice as already exported (the `id` column lets an import skip what it has).
- The LangGraph version only verifies; extraction goes through the review page or `process --extract-only`.

## Layout

```
invoice_agent/
  schema.py       Extraction schema (Pydantic)
  prompts.py      Versioned prompts
  extractors.py   Gemini, Claude, mock + retries / self-repair / costs
  validation.py   Deterministic business rules
  taxes.py        Canadian tax rates by province and date
  dates.py        Possible readings of a printed date
  matching.py     Vendors (fuzzy matching) and purchase orders
  three_way.py    Order ↔ receipt ↔ invoice, line by line
  storage.py      Database (SQLite or PostgreSQL), exclusive transactions, tracking views
  importing.py    Import of vendors, purchase orders and receipts (CSV, PDF)
  memory.py       What was learned about each vendor
  review.py       Human corrections and decisions, sending extracted data to verification
  export.py       CSV / JSON export of the invoices ready for the books
  web/            Review page (FastAPI, templates, background reader)
  pipeline.py     Orchestration and decision
  evaluate.py     Evaluation against the reference set, regression detection
  cli.py          Command line
data/             Invoices, expected results, vendors, purchase orders
scripts/          Test invoice generation and live demo
langgraph_agent/  Same agent as a LangGraph graph (graphe.py) + example script (__main__.py)
tests/            419 pytest tests (no LLM calls)
```
