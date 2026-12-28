# Extraction seule et export comptable

Statut : validé le 2026-12-28 (« ok faisons ça »).

## But

Deux usages bien distincts, choisis dès le dépôt de la facture :

- **Extraction** (saisie comptable) : on scanne la facture pour récupérer ses données sous une forme
  qu'un logiciel comptable peut importer. Pas de fournisseur à apparier, pas de bon de commande (BC),
  pas de décision de paiement.
- **Vérification** (comptes fournisseurs) : le parcours actuel, inchangé : BC, réception, limite
  sans BC, décision APPROVED / NEEDS_REVIEW / REJECTED.

Pour le portfolio : montrer que le même moteur sert la saisie automatique (le besoin d'une
comptable) et le contrôle avant paiement (le besoin d'une entreprise).

## Hors de cette étape

Modèle d'import propre à un logiciel (QuickBooks, Sage, Acomba, Xero) : aucun logiciel n'a été
nommé, on livre un format générique. Marquage « déjà exporté ». Mode extraction dans la version
LangGraph. Création d'un fournisseur depuis une facture en mode extraction.

## Approches considérées

1. **Un mode par facture, mêmes statuts internes (retenue).** Une colonne `mode` (`verify` /
   `extract`) sur le document en attente et sur la transaction. En extraction, on lance seulement les
   contrôles de lecture, puis la même fonction `decide`. L'interface traduit les statuts :
   APPROVED = « Ready », NEEDS_REVIEW = « Check », REJECTED = « Discarded ». Toute la révision
   (corriger, accepter, écarter, mémoire, verrou de version, doublons) est réutilisée telle quelle.
2. Des statuts propres à l'extraction (READY, CHECK...). Plus lisible dans la base, mais il faudrait
   dupliquer la révision et toutes les requêtes : plus de code, plus de risques.
3. Un outil d'extraction à part (la commande `annotate`). Pas de révision, pas de mémoire, pas
   d'interface : ne répond pas au besoin.

## Règles

- **Contrôles en extraction** : mise en forme, lecture des dates (dates ambiguës),
  `validate_invoice` (champs requis, calculs, taxes, nos de taxes, total), mémoire du fournisseur,
  doublons. Le fournisseur est cherché seulement pour la mémoire, sans contrôle (`check_vendor`
  n'est pas lancé). Pas de BC, pas de réception, pas de limite de 500 $.
- **Doublons communs aux deux modes** : une facture n'existe qu'une fois dans le système, quel que
  soit son mode. Doublon → écartée (REJECTED), comme aujourd'hui.
- **Une facture extraite ne consomme rien** : ni montant de BC, ni limite sans BC, ni quantités
  reçues. Les requêtes qui additionnent les factures approuvées ne comptent que le mode `verify`,
  et aucune ligne `invoice_lines` n'est enregistrée en extraction.
- **Envoyer en vérification** : une facture extraite (Ready ou Check) peut passer en vérification,
  sans nouvelle lecture par l'IA (donc sans coût). Tous les contrôles sont relancés et donnent la
  décision. Pas de retour en arrière.
- **Export** des factures prêtes (Ready en extraction, Approved en vérification), pour le mode
  affiché :
  - CSV « une ligne par facture » ;
  - CSV « une ligne par article » ;
  - JSON complet (une facture et ses lignes par objet).

  UTF-8 avec BOM (Excel lit les accents), virgule comme séparateur, point décimal, dates
  AAAA-MM-JJ, un identifiant stable par facture. Les textes qui commencent par `=`, `+`, `-`, `@`
  sont neutralisés : le contenu vient d'un document externe et ne doit jamais devenir une formule
  dans un tableur. Une facture en « Check » n'est pas exportée : l'accepter (« Mark as ready »)
  est la confirmation.
- **Bases existantes** : les colonnes ajoutées (avec valeur par défaut) sont créées
  automatiquement. Pas besoin de `--reset`.

## Interface

- **Page d'accueil** : deux onglets en haut, « Verify » et « Extract », chacun avec son nombre de
  factures à traiter. La zone de dépôt envoie les fichiers dans le mode de l'onglet affiché
  (« Add invoices to verify » / « Add invoices to extract »). Les onglets de statut et leurs libellés
  suivent le mode. Liens d'export en bas de la liste.
- **Page d'une facture extraite** : Save corrections, Mark as ready, Discard, Send to verification.
  Pas de « Check again » ni d'« Add vendor ». « Next to review » reste dans le même mode.
- Libellés en anglais, comme le reste de l'interface.

## Ligne de commande

- `process FICHIERS --extract-only`
- `export [--mode extract|verify] [--format invoices|lines|json] [--out FICHIER]`

## Laissé à l'implémentation

Noms exacts des colonnes du CSV, mise en page des onglets, messages.
