"""Routage du graphe LangGraph, avec un LLM simulé (aucun appel réseau)."""

import json
from contextlib import contextmanager

import pytest

pytest.importorskip("langgraph")  # la version script reste testable sans LangGraph installé

from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402
from langgraph.types import Command  # noqa: E402

from invoice_agent import config  # noqa: E402
from invoice_agent.extractors import BaseExtractor, MockExtractor  # noqa: E402
from invoice_agent.pipeline import Pipeline  # noqa: E402
from invoice_agent.review import correct  # noqa: E402
from invoice_agent.schema import Invoice  # noqa: E402
from langgraph_agent.graphe import apres_validation, construire_graphe  # noqa: E402

INVOICES = config.DATA_DIR / "invoices"
FACTURE_01 = str(INVOICES / "01_fournitures_laval.pdf")
VALID_JSON = (config.DATA_DIR / "expected" / "01_fournitures_laval.json").read_text(encoding="utf-8")
JSON_CASSE = '{"vendor_name": 12, "line_items": "pas une liste"}'


class Transient(Exception):
    pass


class LLMScripte(BaseExtractor):
    """Rejoue des réponses (ou exceptions) prévues d'avance et garde les prompts reçus."""
    name = model = "scripted"

    def __init__(self, script):
        self.script, self.prompts = list(script), []

    def _call(self, pdf_bytes, prompt):
        self.prompts.append(prompt)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item, 100, 50

    def _is_transient(self, exc):
        return isinstance(exc, Transient)


@pytest.fixture
def lancer(store):
    """Construit un graphe (checkpointer mémoire, journal jetable) et l'exécute sur un fichier."""
    def run(extracteur, fichier=FACTURE_01, thread="t1"):
        pipeline = Pipeline(extractor=extracteur, store=store)
        graphe = construire_graphe(pipeline, InMemorySaver())
        cfg = {"configurable": {"thread_id": thread}}
        graphe.invoke({"fichier": str(fichier)}, cfg)
        return graphe, cfg, pipeline.store
    return run


def test_valide_d_emblee_va_direct_a_enregistrer(lancer):
    llm = LLMScripte([VALID_JSON])
    graphe, cfg, store = lancer(llm)
    etat = graphe.get_state(cfg)
    assert etat.next == ()                                   # terminé, pas de pause humaine
    assert etat.values["statut"] == "APPROVED" and etat.values.get("tentatives", 0) == 0
    assert len(llm.prompts) == 1
    assert store.query("SELECT status FROM transactions")[0]["status"] == "APPROVED"


def test_json_reparable_passe_par_reparer_puis_valider(lancer):
    llm = LLMScripte([JSON_CASSE, VALID_JSON])
    graphe, cfg, store = lancer(llm)
    v = graphe.get_state(cfg).values
    assert v["statut"] == "APPROVED" and v["tentatives"] == 1
    assert "did not match the expected JSON schema" in llm.prompts[1]  # erreurs Pydantic renvoyées au LLM
    assert len(v["appels_llm"]) == 2                                   # le réducteur a cumulé les 2 appels
    assert store.query("SELECT input_tokens FROM transactions")[0]["input_tokens"] == 200


def test_irreparable_pause_humaine_puis_reprise(lancer):
    llm = LLMScripte([JSON_CASSE] * 3)
    graphe, cfg, store = lancer(llm)
    etat = graphe.get_state(cfg)
    assert etat.next == ("signaler_humain",)                 # en pause, rien d'enregistré encore
    assert etat.values["tentatives"] == 2 and len(llm.prompts) == 3
    assert store.query("SELECT COUNT(*) AS n FROM transactions")[0]["n"] == 0

    graphe.invoke(Command(resume="rejeter"), cfg)            # reprise depuis le checkpoint
    assert graphe.get_state(cfg).values["statut"] == "REJECTED"
    assert store.query("SELECT status FROM transactions")[0]["status"] == "REJECTED"
    assert len(llm.prompts) == 3                             # la reprise ne rappelle pas le LLM


def test_facture_douteuse_va_a_l_humain_sans_reparation(lancer):
    """Erreur métier (TVQ à 9,5 %) : on ne demande PAS au LLM de « corriger » la facture."""
    graphe, cfg, store = lancer(MockExtractor(), INVOICES / "02_plomberie_st_hubert.pdf")
    etat = graphe.get_state(cfg)
    assert etat.next == ("signaler_humain",) and etat.values.get("tentatives", 0) == 0
    assert "QST_MISMATCH" in {p["code"] for p in etat.tasks[0].interrupts[0].value["problemes"]}

    graphe.invoke(Command(resume="approuver"), cfg)
    row = store.query("SELECT status, issues_json FROM invoices")[0]
    assert row["status"] == "APPROVED" and "HUMAN_DECISION" in row["issues_json"]


def test_erreur_api_non_transitoire_journalisee_failed(lancer):
    llm = LLMScripte([ValueError("401 invalid key"), VALID_JSON])
    graphe, cfg, store = lancer(llm)
    assert graphe.get_state(cfg).values["statut"] == "FAILED" and len(llm.prompts) == 1
    assert store.query("SELECT status FROM transactions")[0]["status"] == "FAILED"


def test_429_reessaye_dans_le_noeud_sans_reparation(lancer):
    llm = LLMScripte([Transient("429"), VALID_JSON])
    graphe, cfg, _ = lancer(llm)
    v = graphe.get_state(cfg).values
    assert v["statut"] == "APPROVED" and v.get("tentatives", 0) == 0 and v["appels_llm"][0]["essais"] == 2


@pytest.mark.parametrize("etat, attendu", [
    ({"erreurs_schema": "x", "tentatives": 0}, "reparer"),
    ({"erreurs_schema": "x", "tentatives": 2}, "signaler_humain"),
    ({"statut": "NEEDS_REVIEW"}, "signaler_humain"),
    ({"statut": "APPROVED"}, "enregistrer"),
    ({"statut": "REJECTED"}, "enregistrer"),
])
def test_fonction_de_routage(etat, attendu):
    assert apres_validation(etat) == attendu


def test_memes_statuts_que_la_version_script(store):
    """Parité : avant décision humaine, le graphe donne le statut prévu par chaque scénario."""
    scenarios = json.loads((config.DATA_DIR / "scenarios.json").read_text(encoding="utf-8"))
    pipeline = Pipeline(extractor=MockExtractor(), store=store)
    graphe = construire_graphe(pipeline, InMemorySaver())
    for sc in scenarios:  # l'ordre compte : 06 est le doublon de 01
        cfg = {"configurable": {"thread_id": sc["file"]}}
        graphe.invoke({"fichier": str(INVOICES / sc["file"])}, cfg)
        assert graphe.get_state(cfg).values["statut"] == sc["expected_status"], sc["file"]


# --- Contrôles refaits après une décision humaine ---

FACTURE_02 = str(INVOICES / "02_plomberie_st_hubert.pdf")


@pytest.fixture
def deux_en_attente(store):
    """La même facture douteuse arrive deux fois ; les deux exemplaires attendent un humain."""
    pipeline = Pipeline(extractor=MockExtractor(), store=store)
    graphe = construire_graphe(pipeline, InMemorySaver())
    cfgs = [{"configurable": {"thread_id": t}} for t in "ab"]
    for cfg in cfgs:
        graphe.invoke({"fichier": FACTURE_02}, cfg)
    return graphe, cfgs, pipeline


def test_doublon_apparu_pendant_l_attente_est_rejete(deux_en_attente):
    graphe, (a, b), pipeline = deux_en_attente
    graphe.invoke(Command(resume="approuver"), a)
    graphe.invoke(Command(resume="approuver"), b)
    assert graphe.get_state(a).values["statut"] == "APPROVED"
    assert graphe.get_state(b).values["statut"] == "REJECTED"
    lignes = pipeline.store.query("SELECT status, issues_json FROM invoices ORDER BY transaction_id")
    assert [x["status"] for x in lignes] == ["APPROVED", "REJECTED"]
    assert "DUPLICATE" in lignes[1]["issues_json"] and "HUMAN_DECISION" in lignes[1]["issues_json"]


def test_nouveau_probleme_pendant_l_attente_revient_a_l_humain(lancer):
    graphe, cfg, store = lancer(MockExtractor(), FACTURE_02)
    # Pendant l'attente, une autre facture consomme presque tout le bon de commande PO-1002.
    autre = Pipeline(extractor=MockExtractor(), store=store)
    facture = Invoice(vendor_name="Plomberie Saint-Hubert inc.", invoice_number="AUTRE", po_number="PO-1002",
                      subtotal=1900.0)
    store.save({**autre.new_tx(INVOICES / "02_plomberie_st_hubert.pdf"), "status": "APPROVED"},
               autre.invoice_row(facture, "V002", "APPROVED", []))

    graphe.invoke(Command(resume="approuver"), cfg)
    etat = graphe.get_state(cfg)
    assert etat.next == ("signaler_humain",) and etat.values["statut"] == "NEEDS_REVIEW"
    assert "PO_EXCEEDED" in {p["code"] for p in etat.tasks[0].interrupts[0].value["problemes"]}

    graphe.invoke(Command(resume="approuver"), cfg)          # l'humain a vu le dépassement et l'accepte
    assert graphe.get_state(cfg).values["statut"] == "APPROVED"


def test_document_sans_donnees_ne_peut_pas_etre_approuve(lancer):
    graphe, cfg, store = lancer(LLMScripte([JSON_CASSE] * 3))
    graphe.invoke(Command(resume="approuver"), cfg)
    etat = graphe.get_state(cfg)
    assert etat.next == ("signaler_humain",)                 # toujours en pause, avec l'explication
    assert "aucune donnée" in etat.tasks[0].interrupts[0].value["refus"]
    assert store.query("SELECT COUNT(*) AS n FROM transactions")[0]["n"] == 0

    graphe.invoke(Command(resume="rejeter"), cfg)
    assert store.query("SELECT status FROM transactions")[0]["status"] == "REJECTED"


def test_decision_inconnue_est_redemandee(lancer):
    graphe, cfg, _ = lancer(MockExtractor(), FACTURE_02)
    graphe.invoke(Command(resume="aprouver"), cfg)
    etat = graphe.get_state(cfg)
    assert etat.next == ("signaler_humain",)
    assert "aprouver" in etat.tasks[0].interrupts[0].value["refus"]
    graphe.invoke(Command(resume="approuver"), cfg)
    assert graphe.get_state(cfg).values["statut"] == "APPROVED"


def test_arret_brutal_juste_apres_l_enregistrement(store, monkeypatch):
    """La base a enregistré, mais LangGraph n'a pas eu le temps de le savoir : il relance le nœud."""
    pipeline = Pipeline(extractor=MockExtractor(), store=store)
    graphe = construire_graphe(pipeline, InMemorySaver())
    cfg = {"configurable": {"thread_id": "t"}}
    vraie, pannes = store.transaction, ["une seule fois"]

    @contextmanager
    def transaction_puis_panne():
        with vraie() as c:
            yield c
        dehors = getattr(store._local, "conn", None) is None  # la transaction complète est bien terminée
        if pannes and dehors and store.query("SELECT 1 FROM transactions"):
            pannes.pop()
            raise KeyboardInterrupt

    monkeypatch.setattr(store, "transaction", transaction_puis_panne)
    with pytest.raises(KeyboardInterrupt):
        graphe.invoke({"fichier": FACTURE_01}, cfg)
    graphe.invoke(None, cfg)                                 # reprise après la panne
    assert graphe.get_state(cfg).values["statut"] == "APPROVED"
    assert [r["status"] for r in store.query("SELECT status FROM transactions")] == ["APPROVED"]


def test_relecture_guidee_par_la_memoire(store):
    """Erreur déjà corrigée par un humain pour ce fournisseur : le graphe relit une seule fois, avec l'indice."""
    pipeline = Pipeline(extractor=MockExtractor(), store=store)
    pipeline.process(INVOICES / "02_plomberie_st_hubert.pdf")            # attend un humain
    correct(pipeline, 1, {"invoice_number": "PSH-7799"}, note="Sous Folio")

    mauvaise = json.loads((config.DATA_DIR / "expected" / "02_plomberie_st_hubert.json").read_text(encoding="utf-8"))
    bonne = {**mauvaise, "invoice_number": "PSH-7802"}
    for reponses, attendu, codes in (([mauvaise, bonne], "PSH-7802", {"READ_AGAIN"}),
                                     ([mauvaise, mauvaise], "PSH-7781", {"READ_AGAIN", "LOOKS_MISREAD"})):
        llm = LLMScripte([json.dumps(r) for r in reponses])
        graphe = construire_graphe(Pipeline(extractor=llm, store=store), InMemorySaver())
        cfg = {"configurable": {"thread_id": attendu}}
        graphe.invoke({"fichier": FACTURE_02}, cfg)
        v = graphe.get_state(cfg).values
        assert v["facture"]["invoice_number"] == attendu and codes <= {p["code"] for p in v["problemes"]}
        assert len(llm.prompts) == 2 and "Sous Folio" in llm.prompts[1] and len(v["appels_llm"]) == 2
