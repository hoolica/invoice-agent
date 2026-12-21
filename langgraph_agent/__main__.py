"""Script d'exemple : python -m langgraph_agent {traiter,reprendre,eval,mermaid} ..."""

from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from invoice_agent import config
from invoice_agent.evaluate import BASELINE, EVAL_DIR, find_regressions, run_eval
from invoice_agent.extractors import ExtractionError, ExtractionResult, MockExtractor, get_extractor
from invoice_agent.importing import import_path
from invoice_agent.pipeline import Pipeline
from invoice_agent.schema import Invoice
from invoice_agent.storage import Store

from .graphe import construire_graphe


def graphe_persistant(extracteur: str | None):
    # Checkpointer persistant : l'état survit à l'arrêt du programme → on peut reprendre plus tard.
    store = Store()
    if store.is_sqlite:
        conn = sqlite3.connect(config.OUTPUT_DIR / "checkpoints.db", check_same_thread=False)
        saver = SqliteSaver(conn)
    else:  # même base que les factures : une pause peut être reprise depuis une autre machine
        import psycopg
        from langgraph.checkpoint.postgres import PostgresSaver

        url = store.url.set(drivername="postgresql").render_as_string(hide_password=False)
        saver = PostgresSaver(psycopg.connect(url, autocommit=True, row_factory=psycopg.rows.dict_row))
        saver.setup()
    return construire_graphe(Pipeline(get_extractor(extracteur), store), saver)


def afficher(graphe, thread: str) -> None:
    etat = graphe.get_state({"configurable": {"thread_id": thread}})
    v = etat.values
    if etat.next:  # graphe en pause dans signaler_humain
        print(f"⏸  {Path(v['fichier']).name} attend une décision humaine :")
        if refus := etat.tasks[0].interrupts[0].value.get("refus"):
            print(f"   ⚠ {refus}")
    else:
        print(f"✔ {v['statut']} — {len(v.get('appels_llm', []))} appel(s) LLM, "
              f"{v.get('tentatives', 0)} réparation(s), décision humaine : {v.get('decision_humaine')}")
    for p in v.get("problemes", []):
        if p["severity"] != "WARNING":
            print(f"   - [{p['severity']}] {p['code']} — {p['message']}")
    if v.get("erreurs_schema") or v.get("erreur"):
        print(f"   - {v.get('erreur') or 'réponse du modèle toujours invalide après réparations'}")
    if etat.next:
        print(f"   → python -m langgraph_agent reprendre {thread} approuver|rejeter")


class ExtracteurViaGraphe:
    """Adaptateur pour réutiliser run_eval tel quel : chaque facture traverse TOUT le graphe."""

    def __init__(self, extracteur: str | None):
        base = get_extractor(extracteur)
        self.name, self.model, self.statuts = f"langgraph+{base.name}", base.model, {}
        journal = Store(Path(tempfile.mkdtemp()) / "eval.db")  # l'éval ne pollue pas la vraie base
        import_path(journal, config.DATA_DIR)
        self.graphe = construire_graphe(Pipeline(base, journal), InMemorySaver())

    def extract(self, doc: Path) -> ExtractionResult:
        cfg = {"configurable": {"thread_id": doc.name}}
        self.graphe.invoke({"fichier": str(doc)}, cfg)  # rend la main à la fin OU à la pause humaine
        v = self.graphe.get_state(cfg).values
        self.statuts[doc.name] = v.get("statut")
        if not v.get("facture"):
            raise ExtractionError(v.get("erreur") or "JSON invalide après réparations")
        a = v.get("appels_llm", [])
        return ExtractionResult(data=Invoice(**v["facture"]), model=self.model,
                                input_tokens=sum(x["entree"] for x in a), output_tokens=sum(x["sortie"] for x in a),
                                latency_ms=sum(x["ms"] for x in a), api_attempts=sum(x["essais"] for x in a),
                                schema_repairs=v.get("tentatives", 0))


def evaluer(extracteur: str | None) -> None:
    ad = ExtracteurViaGraphe(extracteur)
    r = run_eval(ad)
    base = json.loads(BASELINE.read_text(encoding="utf-8"))
    attendus = {s["file"]: s["expected_status"]
                for s in json.loads((config.DATA_DIR / "scenarios.json").read_text(encoding="utf-8"))}
    r["statuts"] = ad.statuts
    r["statuts_conformes"] = sum(ad.statuts.get(f) == s for f, s in attendus.items())
    print(f"{'':16}{'baseline (script)':>24}{'graphe':>24}")
    for cle in ("model", "prompt_version", "documents", "overall_accuracy", "cost_usd", "input_tokens",
                "output_tokens", "duration_s"):
        print(f"{cle:16}{base.get(cle)!s:>24}{r.get(cle)!s:>24}")
    print(f"statuts conformes : {r['statuts_conformes']}/{len(attendus)} ; régressions de champs : "
          f"{find_regressions(r, base) or 'aucune'}")
    for d in r["documents_detail"]:
        for champ, mm in d.get("mismatches", {}).items():
            print(f"  ≠ {d['file']} · {champ}: attendu {mm['expected']!r}, obtenu {mm['got']!r}")
    chemin = EVAL_DIR / f"{datetime.now():%Y%m%d-%H%M%S}_langgraph_{r['model']}_{r['prompt_version']}.json"
    chemin.write_text(json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Rapport : {chemin}")


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="langgraph_agent")
    sub = p.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("traiter")
    t.add_argument("fichier")
    r = sub.add_parser("reprendre")
    r.add_argument("thread")
    r.add_argument("decision", choices=["approuver", "rejeter"])
    e = sub.add_parser("eval")
    sub.add_parser("mermaid")
    for s in (t, r, e):
        s.add_argument("--extracteur", choices=["gemini", "claude", "mock"])
    a = p.parse_args(argv)

    if a.cmd == "traiter":
        graphe, thread = graphe_persistant(a.extracteur), f"{Path(a.fichier).stem}-{datetime.now():%H%M%S}"
        graphe.invoke({"fichier": a.fichier}, {"configurable": {"thread_id": thread}})
        afficher(graphe, thread)
    elif a.cmd == "reprendre":  # reprendre avec le même --extracteur que pour traiter
        graphe = graphe_persistant(a.extracteur)
        graphe.invoke(Command(resume=a.decision), {"configurable": {"thread_id": a.thread}})
        afficher(graphe, a.thread)
    elif a.cmd == "eval":
        evaluer(a.extracteur)
    else:
        print(construire_graphe(Pipeline(MockExtractor(), Store(Path(":memory:")))).get_graph().draw_mermaid())


if __name__ == "__main__":
    main()
