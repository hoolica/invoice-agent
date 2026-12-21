# Étape 1 — Contrôles fiables et factures sans bon de commande

Statut : validé et réalisé le 2026-12-20.

## But

Aucune facture douteuse ne doit être approuvée par défaut, et une facture correcte ne doit plus
partir en révision seulement parce qu'elle n'a pas de bon de commande (BC).

Principe : **si un contrôle important est impossible, la facture part en révision.**

## Hors de cette étape

PostgreSQL et l'import des BC (étape 2), taxes hors Québec et dates ambiguës (étape 3), réceptions
(étape 4), mémoire par fournisseur (étape 5). Le prompt et le schéma d'extraction ne changent pas :
aucun appel payant à Gemini.

## Approches considérées

1. **Compléter les règles existantes (retenue).** Mêmes modules, mêmes codes d'erreur, peu de risque.
2. Écrire un moteur de règles configurable. Trop lourd pour une dizaine de règles.
3. Demander au LLM de juger les cas douteux. Contraire au principe « le LLM lit, le code vérifie ».

## Failles à corriger

Toutes ont été reproduites le 2026-12-20.

| # | Situation | Aujourd'hui | Après | Code |
|---|---|---|---|---|
| 1 | Sous-total absent | Approuvée | Révision | `MISSING_FIELD` |
| 2 | Bon nom, no TPS différent du dossier | Approuvée | Révision | `GST_NUMBER_MISMATCH` |
| 3 | Plusieurs factures dépassent ensemble le BC | Approuvées | Révision dès le dépassement | `PO_EXCEEDED` |
| 4 | Fournisseur québécois : TPS facturée sans TVQ | Approuvée | Révision | `QST_MISSING` |
| 5 | Devise différente de celle du BC | Approuvée | Révision | `PO_CURRENCY_MISMATCH` |
| 6 | LangGraph : même facture deux fois en attente | Approuvée 2 fois | 2e rejetée | `DUPLICATE` |
| 7 | LangGraph : document illisible approuvé | Approuvé sans données | Approbation refusée | — |
| 8 | Bon no TPS, mais nom sans rapport | Approuvée | Révision | `VENDOR_NAME_CONFLICT` |
| 9 | Montant négatif ou nul (note de crédit) | Approuvée | Révision | `NON_POSITIVE_AMOUNT` |
| 10 | LangGraph : décision mal saisie | Facture bloquée pour toujours | Décision redemandée | — |

Les failles 8 à 10 ont été trouvées pendant la rédaction de ce plan.

## Factures sans bon de commande

| Cas | Décision | Code |
|---|---|---|
| BC indiqué et trouvé | Contrôles du BC | codes `PO_*` |
| BC indiqué, introuvable | Révision | `PO_UNKNOWN` |
| Sans BC, fournisseur inconnu | Révision | `UNKNOWN_VENDOR` |
| Sans BC, BC exigé pour ce fournisseur | Révision | `PO_MISSING` |
| Sans BC, devise autre que CAD | Révision | `PO_MISSING` |
| Sans BC, limite dépassée | Révision | `PO_MISSING` |
| Sans BC, dans la limite | Approuvée si le reste est correct | `NO_PO_ACCEPTED` (avertissement) |

- **Limite : 500 $ avant taxes**, réglable par `NO_PO_LIMIT`. Un montant de 500,00 $ pile est accepté.
- **Elle porte sur le cumul des factures sans BC approuvées du même fournisseur sur 30 jours**, date de
  traitement faisant foi. Sinon, une dépense de 2 000 $ passerait en quatre factures de 499 $.
- `vendors.csv` reçoit une colonne `po_required` (`yes` / `no`, `no` pour les fournisseurs actuels).
- `purchase_orders.csv` reçoit une colonne `currency` (`CAD` pour les BC actuels).

## Règles précises

- **Cumul d'un BC** : sous-totaux des factures `APPROVED` sur ce BC, plus la facture en cours. La
  tolérance de 2 % s'applique au total du BC, une seule fois. Les numéros de BC sont comparés sans
  espaces autour ni différence de casse.
- **Devises différentes** : on signale l'écart de devise et on ne compare pas les montants.
- **Conflit de nom** : fournisseur trouvé par no TPS, mais ressemblance des noms sous 75/100 (seuil
  existant). Au-dessus, le simple avertissement actuel demeure.
- **Montant non positif** : sous-total ou total inférieur ou égal à zéro.

## LangGraph

Un nœud `reverifier` s'ajoute après une approbation humaine et relance les contrôles juste avant
l'enregistrement, car d'autres factures ont pu être approuvées pendant l'attente.

    signaler_humain -- rejeter ------------------------------> enregistrer
    signaler_humain -- approuver --> reverifier
    reverifier -- doublon apparu --------------------------> enregistrer (REJECTED)
    reverifier -- problème que l'humain n'a pas vu ---------> signaler_humain
    reverifier -- rien de nouveau --------------------------> enregistrer (APPROVED)

- « Nouveau » veut dire : problème `ERROR` dont le code ou le message n'était pas affiché à l'humain.
- Le nœud `signaler_humain` redemande une décision, avec la raison, si elle est inconnue ou si on tente
  d'approuver un document sans données. Il ne lève plus d'exception : l'essai a montré que LangGraph
  rejoue ensuite l'ancienne réponse, ce qui bloque la facture.

## Effet sur la démo

**La facture 07 passe de « révision » à « approuvée »** : 375 $, sans BC, fournisseur connu. C'est l'effet
voulu et elle sert de démonstration. Les sept autres gardent leur statut.

## Plan de réalisation

Pour chaque tâche : écrire le test, le voir échouer, corriger, relancer toute la suite.

1. **Règles de la facture** (failles 1, 4, 9) — `validation.py` pour 1 et 9 ; `matching.py` pour 4, qui
   dépend de la province du fournisseur.
2. **Identité du fournisseur** (failles 2, 8) — `matching.py`.
3. **Bon de commande** (failles 3, 5) — `matching.py`, `storage.py` (cumul), `pipeline.py`,
   `purchase_orders.csv`.
4. **Factures sans BC** — `config.py`, `matching.py`, `storage.py` (cumul 30 jours), `vendors.csv`. Mise à
   jour du scénario 07 dans `scenarios.json` et `generate_invoices.py`, sans régénérer les PDF.
5. **LangGraph** (failles 6, 7, 10) — `graphe.py`, message affiché dans `__main__.py`.
6. **Documentation** — README : règles, scénario 07, schéma du graphe, nombre de tests, limites.
   Les résultats Gemini déjà publiés restent datés : les statuts 8/8 valaient pour les anciennes règles.

## C'est terminé quand

- chaque faille et chaque ligne du tableau « sans BC » a au moins un test ;
- les tests couvrent les limites : 500,00 $ et 500,01 $, cumul de 30 jours, tolérance de 2 % ;
- les 41 tests actuels passent, sauf les attentes changées volontairement (07 et `PO_MISSING`) ;
- la démo hors ligne et le graphe donnent les mêmes statuts sur les 8 factures.

## Limites acceptées

- Une facture sans TVQ peut être légitime (article exonéré, livraison hors Québec) : un humain tranche.
- Une facture sans aucune taxe reste un simple avertissement, comme aujourd'hui.
- La version script n'a pas de décision humaine : une facture en révision n'y compte jamais dans les cumuls.
- Deux programmes lancés exactement en même temps pourraient encore se croiser. PostgreSQL réglera ce
  point à l'étape 2, avec une contrainte d'unicité et des transactions.
