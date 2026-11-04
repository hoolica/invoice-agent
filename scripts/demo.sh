#!/usr/bin/env bash
# Live demo: 3 invoices on a fresh log, about 1 minute.
#   ./scripts/demo.sh          → Gemini (3 requests)
#   ./scripts/demo.sh mock     → offline fallback (simulated, say so out loud)
set -e
cd "$(dirname "$0")/.."
export OUTPUT_DIR="${OUTPUT_DIR:-output/demo}"
EXTRACTOR="${1:-gemini}"
echo "=== Demo: clean invoice, wrong QST, duplicate (extractor: $EXTRACTOR) ==="
echo
python -m invoice_agent process \
  data/invoices/01_fournitures_laval.pdf \
  data/invoices/02_plomberie_st_hubert.pdf \
  data/invoices/06_fournitures_laval_doublon.pdf \
  --extractor "$EXTRACTOR" --reset
echo
python -m invoice_agent report
