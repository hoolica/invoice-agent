Put sample invoices found online (PDF) here, then:
  python -m invoice_agent process data/samples --extractor gemini
  python -m invoice_agent annotate data/samples --out data/samples_expected
  (check and fix each JSON, then delete the _status line)
  python -m invoice_agent eval --extractor gemini --invoices data/samples --expected data/samples_expected
