# Vendor invoice processing agent

Reads PDF or image invoices with a multimodal LLM (Gemini or Claude), then **checks every figure with deterministic code** and decides: **approved**, **needs review** or **rejected**, always with the reason.

**The LLM reads, the code checks.** The model does no math and makes no decisions: it copies what it sees into JSON that follows a schema. Every business rule is tested Python, so each decision can be reproduced and explained. That is what makes a non-deterministic model safe inside a financial process.

Two uses, chosen when the invoice is added:

- **Verify** (accounts payable): totals, taxes, vendor, purchase order and receipt are checked before payment.
- **Extract** (data capture): only the reading is checked; the data goes to any accounting software as CSV or JSON.

> All data (vendors, invoices) is fictional.

![Review page: the document on the left, what to check and the fields on the right](docs/images/review.png)

## What it does

```mermaid
flowchart LR
    A[Invoice PDF] --> B[LLM extraction<br/>structured JSON]
    B --> D[Checks<br/>totals, GST / QST / HST,<br/>tax numbers, dates]
    D --> E[Vendor, purchase order,<br/>receipt, duplicates]
    E --> G{Decision}
    G -->|needs review| P[Person corrects,<br/>approves or rejects]
    P --> M[(Vendor memory)]
    M -.->|reading hints| B
```

- **Canadian taxes**: GST, QST, HST and PST by province and date; US sales tax goes to review.
- **Three-way match**: order, receipt and invoice compared line by line. Invoices without an order are accepted up to $500 per vendor over 30 days.
- **Fails closed**: if a check cannot run, the invoice goes to a person instead of passing.
- **Vendor memory**: human corrections teach how a vendor writes its dates and invoice numbers. The memory helps to read, never loosens a check.
- **Review page** (FastAPI): see the document next to what was read, correct, approve or reject. Every action also exists on the command line.
- **Production basics**: retries and backoff, schema self-repair, versioned prompts, cost and latency per invoice, SQLite or PostgreSQL with exclusive transactions.
- **Evaluation**: field-by-field accuracy and false approvals against a reference set; a regression fails the command, so it can gate a prompt change in CI.
- **LangGraph version** of the same agent, with a human-in-the-loop pause that resumes from a checkpoint.

## Results

Real Gemini runs (`gemini-3.5-flash-lite`, 2026-12-21) on synthetic invoices:

| | 8 simple invoices | 20 varied invoices |
|---|---|---|
| Fields read correctly | 100 % | 99.5 % |
| Right decision | 8/8 | 20/20 |
| **False approvals** | 0 | 0 |
| Cost per invoice | US$0.0014 | US$0.0016 |

The varied set covers 8 provinces and New York, seven date styles, a phone photo, a 48-line invoice, a credit note and a prompt-injection attempt. These are still synthetic documents: real invoices will be harder.

## Try it

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

python -m invoice_agent web --extractor mock --reset   # no API key needed; open http://localhost:8000
pytest -q                                              # 419 tests, no LLM calls
```

With Gemini: `cp .env.example .env`, add `GEMINI_API_KEY`, then run the same commands without `--extractor mock`. The mock extractor replays the expected answers: it shows the checks, not the model.

Main commands:

```bash
python -m invoice_agent process data/invoices            # verify; add --extract-only to only extract
python -m invoice_agent export --format invoices --out invoices.csv
python -m invoice_agent review list                      # invoices waiting for a person
python -m invoice_agent eval --extractor gemini          # accuracy and false approvals
```

## Limitations

- 28 synthetic test invoices; no real ones yet.
- Not deployed; the review page has one shared password and no user accounts.
- The Claude extractor has only been tested against a fake server.
- The export is generic CSV / JSON, with no template for a specific accounting product.

**More**: all commands, test scenarios, design choices, the LangGraph graph, a Google Cloud mapping and the code layout are in [docs/details.md](docs/details.md).
