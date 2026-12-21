"""Routage du graphe LangGraph, avec un LLM simulé (aucun appel réseau)."""

import json

import pytest

pytest.importorskip("langgraph")  # la version script reste testable sans LangGraph installé

from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402
from langgraph.types import Command  # noqa: E402

from invoice_agent import config  # noqa: E402
from invoice_agent.extractors import BaseExtractor, MockExtractor  # noqa: E402
from invoice_agent.pipeline import Pipeline  # noqa: E402
from invoice_agent.storage import Store  # noqa: E402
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


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr("invoice_agent.extractors.time.sleep", lambda s: None)


@pytest.fixture
def lancer(tmp_path):
    """Construit un graphe (checkpointer mémoire, journal jetable) et l'exécute sur un fichier."""
    def run(extracteur, fichier=FACTURE_01, thread="t1"):
        pipeline = Pipeline(extractor=extracteur, store=Store(tmp_path / "t.db"))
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


def test_memes_statuts_que_la_version_script(lancer, tmp_path):
    """Parité : avant décision humaine, le graphe donne le statut prévu par chaque scénario."""
    scenarios = json.loads((config.DATA_DIR / "scenarios.json").read_text(encoding="utf-8"))
    pipeline = Pipeline(extractor=MockExtractor(), store=Store(tmp_path / "p.db"))
    graphe = construire_graphe(pipeline, InMemorySaver())
    for sc in scenarios:  # l'ordre compte : 06 est le doublon de 01
        cfg = {"configurable": {"thread_id": sc["file"]}}
        graphe.invoke({"fichier": str(INVOICES / sc["file"])}, cfg)
        assert graphe.get_state(cfg).values["statut"] == sc["expected_status"], sc["file"]
