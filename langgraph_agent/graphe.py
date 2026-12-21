"""L'agent de factures remodelé en graphe LangGraph.

Rien n'est réécrit : les nœuds appellent le code existant (extracteur avec reprises/backoff,
Pydantic, règles métier, appariement, doublons, journal en base). LangGraph ne fait que
l'orchestration : état partagé, routage conditionnel, pause humaine, reprise.
"""

from __future__ import annotations

import hashlib
import json
import operator
from pathlib import Path
from typing import Annotated, Literal, Optional, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import ValidationError

from invoice_agent.extractors import ExtractionError, estimate_cost
from invoice_agent.pipeline import APPROVED, FAILED, READ_AGAIN, REJECTED, REVIEW, Pipeline, blocking, decide
from invoice_agent.schema import Invoice
from invoice_agent.validation import CRITICAL

MAX_REPARATIONS = 2  # au-delà, un humain regarde : on borne le coût et on évite les boucles infinies


class EtatFacture(TypedDict, total=False):
    """Tout ce qui circule entre les nœuds ; c'est aussi ce que le checkpointer sauvegarde."""
    fichier: str                      # chemin du PDF / de l'image
    reponse_brute: object             # sortie du LLM (str JSON pour Gemini, dict pour Claude)
    facture: Optional[dict]           # Invoice validée par Pydantic (dict : sérialisable par le checkpointer)
    erreurs_schema: Optional[str]     # erreurs Pydantic/JSON → ce que le nœud reparer renvoie au LLM
    indices: str                      # mémoire du fournisseur, si la lecture semble fausse
    relu: bool                        # deuxième lecture déjà faite
    problemes: list[dict]             # résultats des règles métier (Issue.to_dict())
    fournisseur_id: Optional[str]
    tentatives: int                   # nombre de réparations déjà faites
    statut: str                       # APPROVED / NEEDS_REVIEW / REJECTED / FAILED
    decision_humaine: Optional[str]   # "approuver" ou "rejeter", fournie à la reprise
    erreur: Optional[str]             # échec d'appel API non récupérable (401, quota…)
    # Réducteur operator.add : chaque appel LLM AJOUTE sa ligne au lieu d'écraser la précédente.
    appels_llm: Annotated[list[dict], operator.add]


# --- Arêtes conditionnelles : fonctions pures (état → nom du nœud suivant), testables sans LLM ---

def apres_llm(etat: EtatFacture) -> Literal["valider", "enregistrer"]:
    return "enregistrer" if etat.get("erreur") else "valider"  # échec API → on journalise FAILED


def apres_validation(etat: EtatFacture) -> Literal["reparer", "relire", "signaler_humain", "enregistrer"]:
    if etat.get("erreurs_schema"):  # le LLM a mal FORMATÉ : une relecture peut corriger
        return "reparer" if etat.get("tentatives", 0) < MAX_REPARATIONS else "signaler_humain"
    if etat.get("indices") and not etat.get("relu"):  # erreur déjà corrigée par un humain pour ce fournisseur
        return "relire"
    if etat["statut"] == REVIEW:    # la FACTURE est douteuse : le LLM ne doit pas la « corriger »
        return "signaler_humain"
    return "enregistrer"            # APPROVED, ou REJECTED certain (doublon) : pas besoin d'humain


def apres_enregistrement(etat: EtatFacture) -> Literal["signaler_humain", "__end__"]:
    return "signaler_humain" if etat["statut"] == REVIEW else END  # rien n'a été enregistré : l'humain revoit


def construire_graphe(pipeline: Pipeline, checkpointer=None):
    ext = pipeline.extractor

    def appeler_llm(etat: EtatFacture, erreurs: str | None = None) -> dict:
        # Reprises/backoff (429/503 oui, 401 non) restent DANS l'extracteur : un seul endroit.
        try:
            brut, t_in, t_out, essais, ms = ext.call_raw(Path(etat["fichier"]), erreurs)
        except ExtractionError as exc:
            if exc.fatal:  # quota journalier épuisé : inutile de continuer le lot
                raise
            return {"erreur": str(exc), "statut": FAILED}
        return {"reponse_brute": brut,
                "appels_llm": [{"entree": t_in, "sortie": t_out, "ms": ms, "essais": essais}]}

    # --- Nœuds : chacun reçoit l'état et renvoie seulement les clés qu'il modifie ---

    def extraire(etat: EtatFacture) -> dict:
        return appeler_llm(etat)

    def reparer(etat: EtatFacture) -> dict:
        # Même prompt de réparation que la version script : on renvoie les erreurs Pydantic au LLM.
        return {**appeler_llm(etat, etat["erreurs_schema"]), "tentatives": etat.get("tentatives", 0) + 1}

    def relire(etat: EtatFacture) -> dict:
        # Une seule relecture, guidée par les corrections humaines. En cas d'échec on garde la première
        # lecture : le contrôle LOOKS_MISREAD l'enverra à un humain.
        try:
            brut, t_in, t_out, essais, ms = ext.call_raw(Path(etat["fichier"]), hints=etat["indices"])
        except ExtractionError:
            return {"relu": True}
        return {"relu": True, "reponse_brute": brut,
                "appels_llm": [{"entree": t_in, "sortie": t_out, "ms": ms, "essais": essais}]}

    def valider(etat: EtatFacture) -> dict:
        brut = etat["reponse_brute"]
        try:
            facture = Invoice.model_validate(json.loads(brut) if isinstance(brut, str) else brut)
        except (json.JSONDecodeError, ValidationError) as exc:
            return {"erreurs_schema": str(exc)[:2000], "facture": None, "statut": FAILED}
        indices = "" if etat.get("relu") else pipeline.hints_for(facture)
        problemes, appariement = pipeline.check(facture)  # règles métier + fournisseur + BC + doublons
        problemes += [READ_AGAIN] if etat.get("relu") else []
        return {"erreurs_schema": None, "indices": indices, "facture": facture.model_dump(),
                "problemes": [p.to_dict() for p in problemes], "statut": decide(problemes),
                "fournisseur_id": appariement.vendor.vendor_id if appariement.vendor else None}

    def signaler_humain(etat: EtatFacture) -> dict:
        # interrupt() met le graphe en pause : l'état est sauvegardé, le programme peut s'arrêter.
        # À la reprise, CE NŒUD REDÉMARRE DU DÉBUT et interrupt() renvoie la décision humaine :
        # donc aucun effet de bord avant cet appel.
        # Décision refusée → nouvelle pause, pas d'exception : LangGraph rejouerait l'ancienne réponse
        # à chaque reprise et la facture resterait bloquée.
        refus = None
        while True:
            decision = interrupt({
                "fichier": Path(etat["fichier"]).name,
                "erreurs_schema": etat.get("erreurs_schema"),
                "problemes": blocking(etat.get("problemes", [])),
                "refus": refus,
            })
            if decision not in ("approuver", "rejeter"):
                refus = f"Décision inconnue : {decision!r} (attendu : approuver / rejeter)"
            elif decision == "approuver" and not etat.get("facture"):
                refus = "Impossible d'approuver : aucune donnée n'a pu être extraite du document"
            else:
                return {"decision_humaine": decision, "statut": APPROVED if decision == "approuver" else REJECTED}

    def enregistrer(etat: EtatFacture, config: RunnableConfig) -> dict:
        # Une seule transaction exclusive : on refait les contrôles PUIS on enregistre. D'autres factures ont
        # pu être approuvées depuis valider ou pendant la pause (doublon, bon de commande consommé).
        fichier = Path(etat["fichier"])
        thread = config.get("configurable", {}).get("thread_id")
        run_id = f"{thread}:{hashlib.sha256(fichier.read_bytes()).hexdigest()}" if thread else None
        with pipeline.store.transaction():
            # Si le programme s'est arrêté juste après l'enregistrement, LangGraph relance ce nœud :
            # sans ce test, la facture serait vue comme un doublon d'elle-même.
            if run_id and (statut := pipeline.store.saved_status(run_id)):
                return {"statut": statut}
            etat = {**etat, **(refaire_controles(etat) if etat["statut"] == APPROVED else {})}
            if etat["statut"] != REVIEW:
                journaliser(etat, run_id)
        return {k: etat.get(k) for k in ("statut", "problemes", "decision_humaine")}

    def refaire_controles(etat: EtatFacture) -> dict:
        problemes = [p.to_dict() for p in pipeline.check(Invoice(**etat["facture"]))[0]]
        if any(p["severity"] == CRITICAL for p in problemes):
            return {"problemes": problemes, "statut": REJECTED}
        if blocking(problemes, seen=etat.get("problemes", [])):
            return {"problemes": problemes, "statut": REVIEW, "decision_humaine": None}
        return {}

    def journaliser(etat: EtatFacture, run_id: str | None) -> None:
        appels = etat.get("appels_llm", [])
        t_in, t_out = sum(a["entree"] for a in appels), sum(a["sortie"] for a in appels)
        tx = pipeline.new_tx(Path(etat["fichier"]))
        tx.update(status=etat["statut"], error=etat.get("erreur") or etat.get("erreurs_schema"),
                  run_id=run_id,
                  input_tokens=t_in, output_tokens=t_out, cost_usd=estimate_cost(ext.model, t_in, t_out),
                  latency_ms=sum(a["ms"] for a in appels), api_attempts=sum(a["essais"] for a in appels),
                  schema_repairs=etat.get("tentatives", 0))
        ligne = None
        if etat.get("facture"):
            problemes = list(etat.get("problemes") or [])
            if etat.get("decision_humaine"):  # trace d'audit : qui a tranché
                problemes.append({"code": "HUMAN_DECISION", "severity": "INFO",
                                  "message": etat["decision_humaine"], "field": None})
            ligne = pipeline.invoice_row(Invoice(**etat["facture"]), etat.get("fournisseur_id"),
                                         etat["statut"], problemes)
        pipeline.store.save(tx, ligne)

    g = StateGraph(EtatFacture)
    for noeud in (extraire, valider, reparer, relire, signaler_humain, enregistrer):
        g.add_node(noeud.__name__, noeud)
    g.add_edge(START, "extraire")
    g.add_conditional_edges("extraire", apres_llm)
    g.add_conditional_edges("reparer", apres_llm)
    g.add_edge("relire", "valider")
    g.add_conditional_edges("valider", apres_validation)
    g.add_edge("signaler_humain", "enregistrer")
    g.add_conditional_edges("enregistrer", apres_enregistrement)
    return g.compile(checkpointer=checkpointer)
