# Extraction seule et export comptable — plan d'implémentation

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** choisir dès le dépôt entre « extraire les données » et « vérifier contre BC et réception », et exporter les factures prêtes en CSV / JSON.

**Architecture:** une colonne `mode` (`verify` | `extract`) sur `documents` (file d'attente) et `transactions`. Le mode choisit les contrôles dans `Pipeline.check` ; statuts internes inchangés, l'interface les nomme selon le mode. Nouveau module `export.py`.

**Tech Stack:** Python 3.10/3.12, SQLAlchemy Core (SQLite + PostgreSQL), FastAPI + Jinja2, pytest.

**Spec:** `docs/superpowers/specs/2026-12-28-extraction-seule-design.md`

## Global Constraints

- Modes : `VERIFY = "verify"`, `EXTRACT = "extract"` (dans `pipeline.py`) ; défaut `verify` partout : le comportement actuel ne change pas.
- Libellés extraction : APPROVED « Ready », NEEDS_REVIEW « Check », REJECTED « Discarded », FAILED « Not read ».
- CSV : UTF-8 avec BOM, virgule, point décimal, dates AAAA-MM-JJ ; texte commençant par `= + - @` (ou tab / retour) préfixé par `'`.
- Une facture extraite ne consomme ni BC, ni limite sans BC, ni quantités reçues.
- Commits sans aucune mention de Claude ni ligne Co-Authored-By.
- Suite complète verte sur SQLite et PostgreSQL (`TEST_DATABASE_URL`) avant chaque commit.

## Review Focus

1. Base créée par la version précédente (sans `mode`) : s'ouvre sans `--reset`, anciennes lignes en `verify`.
2. Facture extraite avec un no de BC approuvée « Ready » : le BC et la limite de 500 $ restent intacts pour les factures vérifiées.
3. Même facture d'abord extraite, puis déposée (autre fichier) en vérification : doublon détecté, aucune erreur d'index unique.
4. Texte hostile dans une facture (`=HYPERLINK(...)`, `-2+3`, `@SUM`) : jamais une formule dans le CSV ; un montant négatif reste un nombre.
5. Double clic sur « Send to verification » ou version périmée : refusé proprement (409), une seule vérification.

---

### Task 1: Stockage — colonne mode, migration, requêtes

**Files:** Modify `invoice_agent/storage.py` · Test `tests/test_storage.py`

**Interfaces — Produces:**
- `transactions.mode` et `documents.mode` : `Text NOT NULL server_default 'verify'`.
- `Store._create()` ajoute par `ALTER TABLE ... ADD COLUMN` toute colonne manquante qui a un `server_default` ; garde l'erreur actuelle pour les autres.
- `Store.save_document(name, content, queue=False, mode="verify") -> str` : enregistre le mode quand le document est mis en file.
- `Store.waiting_documents()` : lignes avec `mode`.
- `Store.invoice(tx_id)` : colonnes de `invoices` + `mode` de la transaction.
- `Store.update_invoice(tx_id, invoice_row, mode=None)` : change aussi `transactions.mode` si donné.
- `approved_on_po`, `approved_without_po`, `order_lines` (quantité facturée) : ne comptent que `mode = 'verify'`.

- [ ] Tests : `test_old_database_gets_the_mode_column` (créer les tables sans `mode` avec SQL brut, ouvrir `Store`, lignes existantes = `verify`) ; `test_queue_keeps_the_mode` ; `test_extracted_invoices_use_up_nothing` (facture `extract` APPROVED avec BC et sans BC → `approved_on_po` et `approved_without_po` = 0).
- [ ] Les voir échouer, implémenter, les voir passer (SQLite puis PostgreSQL).

### Task 2: Pipeline et révision selon le mode

**Files:** Modify `invoice_agent/pipeline.py`, `invoice_agent/review.py` · Create `tests/test_extract.py`

**Interfaces — Consumes:** Task 1. **Produces:**
- `Pipeline.process(path, run_id=None, mode=VERIFY) -> dict` ; `result["mode"]` ; `tx["mode"]`.
- `Pipeline.check(inv, exclude=None, mode=VERIFY)` : en `extract` → `resolve_dates + validate_invoice + memory.check + doublons` ; fournisseur cherché pour la mémoire, sans `check_vendor`, BC ni lignes.
- `Pipeline.invoice_row(inv, vendor_id, status, issues, mode=VERIFY)` : `lines = []` en `extract`.
- `review.correct/approve/reject/recheck` : utilisent `row["mode"]` ; `add_vendor` refusé en `extract`.
- `review.to_verification(pipeline, tx_id) -> Reviewed` : facture `extract` en APPROVED ou NEEDS_REVIEW → `mode = verify`, contrôles complets, `decide`, trace INFO `SENT_TO_VERIFICATION`. Sinon `ValueError`.

- [ ] Tests (`MockExtractor`, données `data/`) : facture 03 (sans BC, fournisseur inconnu ou BC inconnu selon scénario) → `extract` = APPROVED alors que `verify` = NEEDS_REVIEW ; facture avec erreur de total → NEEDS_REVIEW dans les deux modes ; doublon entre modes → REJECTED ; `to_verification` d'une facture Ready → statut identique à un traitement `verify` direct ; `to_verification` deux fois → `ValueError` ; correction en `extract` → reste `extract`.
- [ ] Échec, implémentation, succès ; suite complète.

### Task 3: Export CSV / JSON

**Files:** Create `invoice_agent/export.py` · Test `tests/test_export.py`

**Interfaces — Consumes:** Task 1–2. **Produces:**
- `ready(store, mode) -> list[dict]` : factures APPROVED du mode, plus anciennes d'abord, avec `id`, `file_name`, `vendor_id`, `processed_at` et les champs de `Invoice`.
- `INVOICE_COLUMNS`, `LINE_COLUMNS` (tuples).
- `invoices_csv(rows) -> str`, `lines_csv(rows) -> str`, `as_json(rows) -> str` (le CSV commence par le BOM).

- [ ] Tests : colonnes et valeurs d'une facture connue ; accents relus avec `utf-8-sig` ; `=HYPERLINK("x")` → `'=HYPERLINK("x")` ; montant `-5.0` reste `-5.00` ; une facture NEEDS_REVIEW absente ; JSON relu = mêmes montants.
- [ ] Échec, implémentation, succès.

### Task 4: Ligne de commande

**Files:** Modify `invoice_agent/cli.py` · Test `tests/test_extract.py`

- `process ... --extract-only` ; `export [--mode extract|verify] [--format invoices|lines|json] [--out FILE]` (sortie standard par défaut, `--mode extract` par défaut).
- [ ] Tests via `cli.main([...])` : `process --extract-only` puis `export --format json` contient les factures prêtes.

### Task 5: Interface web

**Files:** Modify `invoice_agent/web/app.py`, `web/reader.py`, `web/templates/{home,invoice}.html`, `web/static/style.css` · Test `tests/test_web.py`

- `GET /?mode=extract|verify` (défaut `verify`) : onglets de mode avec le nombre à traiter, onglets de statut et libellés du mode, liste filtrée, liens d'export.
- `POST /documents` et `POST /samples` : champ `mode` ; redirection vers `/?mode=...`.
- `Reader` passe `doc["mode"]` à `process`.
- Page d'une facture `extract` : Save corrections, Mark as ready, Discard, Send to verification (`action=verify`) ; pas de Check again ni Add vendor ; « Next to review » dans le même mode.
- `GET /export/{invoices|lines}.csv?mode=` et `GET /export/invoices.json?mode=` (`Content-Disposition: attachment`).
- [ ] Tests : dépôt en `extract` → lu en `extract` ; libellés « Ready » ; Send to verification + double clic → 409 ; export CSV téléchargé ; mode inconnu → `verify`.
- [ ] Vérification dans Chrome (mode simulé) : aucun débordement à 375 / 768 / 1360 px.

### Task 6: Documentation

**Files:** Modify `README.md`, `CLAUDE.md` (non versionné).

- [ ] Section « Two uses » du README, commandes, capture si l'interface change visiblement ; commit ; push.
