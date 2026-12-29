<div align="center">

# 🧾 Vendor invoice processing agent

**An LLM reads the invoice. Deterministic code checks every figure.**

[![CI](https://github.com/hoolica/invoice-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/hoolica/invoice-agent/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.10%20%7C%203.12-3776AB?logo=python&logoColor=white)
![Tests](https://img.shields.io/badge/tests-419-brightgreen)
![LLM](https://img.shields.io/badge/LLM-Gemini%20%7C%20Claude-8E75B2)
![LangGraph](https://img.shields.io/badge/LangGraph-agent-1C3C3C)
![PostgreSQL](https://img.shields.io/badge/SQLite%20%7C%20PostgreSQL-4169E1?logo=postgresql&logoColor=white)

[Results](#-results) · [How it works](#-how-it-works) · [Try it](#-try-it) · [Limitations](#-limitations) · [Details](docs/details.md)

</div>

| 🎯 **99.5 %** | 🛡️ **0** | 💲 **US$0.0016** | ✅ **419** |
|:---:|:---:|:---:|:---:|
| fields read correctly<br/><sub>harder set</sub> | false approvals | per invoice | automated tests |

<sub>Real Gemini runs on 28 synthetic invoices. All data is fictional.</sub>

---

## 🔀 Two uses, chosen when the invoice is added

| | 🔍 **Verify** — accounts payable | 📤 **Extract** — data capture |
|---|---|---|
| **Checks** | Totals, taxes, tax numbers, dates, duplicates **+ vendor, purchase order, receipt** | Totals, taxes, tax numbers, dates, duplicates |
| **Result** | ✅ Approved · 🟡 Needs review · ⛔ Rejected | ✅ Ready · 🟡 Check · ⛔ Discarded |
| **Then** | Ready to pay | CSV / JSON for any accounting software |

<table>
<tr>
<td width="50%"><img src="docs/images/review.png" alt="Review page: the document on the left, what to check and the fields on the right"></td>
<td width="50%"><img src="docs/images/extract.png" alt="Extract tab: eight fictional invoices read by Gemini, five ready, two to check, one duplicate"></td>
</tr>
<tr>
<td align="center"><sub>Review: the document next to what was read</sub></td>
<td align="center"><sub>Extract: ready to export to the books</sub></td>
</tr>
</table>

## ⚙️ How it works

```mermaid
flowchart LR
    A[📄 Invoice<br/>PDF or image] --> B[🤖 LLM<br/>structured JSON]
    B --> D[🧮 Checks<br/>totals, taxes, dates]
    D --> E[🔗 Matching<br/>vendor, order, receipt]
    E --> G{Decision}
    G -->|✅| OK[Approved]
    G -->|🟡| P[👤 Person reviews]
    G -->|⛔| KO[Rejected]
    P --> M[(🧠 Vendor memory)]
    M -.->|reading hints| B
```

> **Why it is safe:** the model does no math and makes no decisions. Every rule is tested Python, so each decision can be reproduced and explained. If a check cannot run, the invoice goes to a person instead of passing.

| | Feature | In short |
|:---:|---|---|
| 🍁 | **Canadian taxes** | GST, QST, HST and PST by province and date; US sales tax goes to review |
| 📦 | **Three-way match** | Order ↔ receipt ↔ invoice, line by line; no-PO invoices up to $500 per vendor over 30 days |
| 🧠 | **Vendor memory** | Human corrections teach a vendor's date order and invoice numbers; never loosens a check |
| 🖥️ | **Review page** | FastAPI: compare, correct, approve or reject; every action also on the command line |
| 📊 | **Evaluation** | Field accuracy and false approvals; a regression fails the command, so it can gate CI |
| 🔁 | **Reliability** | Retries and backoff, schema self-repair, versioned prompts, cost and latency per invoice |
| 🗄️ | **Database** | SQLite or PostgreSQL, exclusive transactions: no invoice approved twice, no order used up twice |
| 🕸️ | **LangGraph** | Same agent as a graph, with a human pause that resumes from a checkpoint |

## 📈 Results

`gemini-3.5-flash-lite`, 2026-12-21:

| | 8 simple invoices | 20 varied invoices |
|---|:---:|:---:|
| Fields read correctly | **100 %** | **99.5 %** |
| Right decision | **8/8** | **20/20** |
| False approvals | **0** | **0** |
| Cost per invoice | US$0.0014 | US$0.0016 |

The varied set covers 8 provinces and New York, seven date styles, a phone photo, a 48-line invoice, a credit note and a prompt-injection attempt.

> ⚠️ These are synthetic documents. Real invoices will be harder.

## 🚀 Try it

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

python -m invoice_agent web --extractor mock --reset   # no API key needed → http://localhost:8000
pytest -q                                              # 419 tests, no LLM calls
```

> 💡 The mock extractor replays the expected answers: it shows the checks, not the model. For a real reading, `cp .env.example .env`, add `GEMINI_API_KEY` and drop `--extractor mock`.

<details>
<summary><b>Main commands</b></summary>

```bash
python -m invoice_agent process data/invoices            # verify; add --extract-only to only extract
python -m invoice_agent export --format invoices --out invoices.csv
python -m invoice_agent review list                      # invoices waiting for a person
python -m invoice_agent eval --extractor gemini          # accuracy and false approvals
```

All commands are in [docs/details.md](docs/details.md#commands).
</details>

## 🚧 Limitations

- 28 synthetic test invoices, no real ones yet
- Not deployed; one shared password, no user accounts
- Claude extractor tested against a fake server only
- Generic CSV / JSON export, no template for a specific accounting product

---

<div align="center">

📚 **[Technical details](docs/details.md)**: commands, test scenarios, design choices, LangGraph graph, Google Cloud mapping, code layout

</div>
