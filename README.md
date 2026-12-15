# JIN Model — Universal Document AI runtime 5.20.0

`RedakArraid/jin-model` contient la couche Docker/UI autour du moteur JIN
empaqueté, ses correctifs métier versionnés et les modèles statistiques CPU.

## État actuel

Les numéros ci-dessous versionnent des éléments différents et ne doivent pas
être confondus :

| Élément | Version actuelle | Rôle |
| --- | --- | --- |
| Runtime JIN | `5.20.0-canonical-contract` | API, UI, annotation nominative, entraînement et contrôle qualité |
| Cœur empaqueté | `5.1.0` | OCR et extraction structurée de base |
| Contrat consommateur | `jin-clean-extraction-v3` | JSON canonique renvoyé avec `view=clean` |
| Routeur PDF CPU | `jin-pdf-fusion-router-v3-cpu` | famille documentaire et décision documentaire |
| Routeur de champs CPU | `jin-field-weak-router-v2-cpu` | suggestions de champs, zones et cellules à revoir |

La version 5.20.0 supprime les projections d'adresse concurrentes du contrat
consommateur et aligne JIN Studio sur cette source unique. Elle conserve les
comptes nominatifs, rôles et garde-fous métier de 5.19 :

- l'annotation humaine des PDF, les révisions immuables et les datasets
  versionnés sont gérés hors de GenieCommande ;
- les masques d'annotation nommés réutilisent les cadres sur les commandes de
  même mise en page, recalent automatiquement les cadres par translation à
  partir d'ancres textuelles concordantes, relisent les nouvelles valeurs et
  imposent une nouvelle validation humaine ;
- les entraînements LayoutLMv3 sont mis en file et exécutés dans un worker
  Docker isolé du runtime d'extraction ;
- chaque dataset fige un split par document et chaque candidat est benchmarké
  sur son holdout contre l'extraction JIN d'origine, sans promotion automatique ;

- le client qui émet le bon de commande est le `buyer`; le destinataire
  commercial du bon est le `supplier`, avec correction uniquement lorsque
  plusieurs signaux de mise en page concordent ;
- la date de commande et la date de livraison souhaitée restent distinctes ;
- les références article client et fournisseur restent séparées, et une
  référence produit ne peut plus devenir un numéro de commande interne ;
- les prix ERP français à quatre à six décimales sont relus depuis leur jeton
  source et les montants ne sont recalculés que s'ils avaient été dérivés par
  JIN ;
- les lignes dérivées qui ne se réconcilient pas avec le total imprimé sont
  déclassées et soumises à revue ;
- les compléments d'adresse propres sont conservés, tandis que les fragments
  de produits, prix, mentions légales et transport sont exclus ;
- une TVA française calculée depuis un SIREN/SIRET validé conserve sa
  provenance et peut être utilisée comme identifiant fiscal fiable.

La documentation courante et l'index des documents historiques sont dans
[docs/README.md](docs/README.md). Les changements détaillés de cette version
sont dans [RELEASE_V5_18_0.md](docs/RELEASE_V5_18_0.md).

## Benchmark open-weight d'extraction

Le dépôt inclut un benchmark reproductible où **JIN est la baseline explicite**. Les extracteurs directs sont évalués sur les mêmes PDF, le même schéma métier et la même vérité terrain revue : **Granite-Docling-258M**, **GLM-OCR**, **PaddleOCR-VL-1.6**, **Qwen3-VL-2B** et **Qwen3-VL-4B**. **EmbeddingGemma 2** reste dans un track séparé de sémantique de zones et utilise les prompts retrieval `encode_query()` / `encode_document()`.

```bash
make benchmark-env
PYTHON_BIN=.venv-open-weight/bin/python make benchmark-preflight
PYTHON_BIN=.venv-open-weight/bin/python make benchmark-qwen2b
PYTHON_BIN=.venv-open-weight/bin/python make benchmark-qwen4b
PYTHON_BIN=.venv-open-weight/bin/python make benchmark-embedding
# ou le panel complet :
PYTHON_BIN=.venv-open-weight/bin/python make benchmark-open-weight
```

Le benchmark complet nécessite des entrées volontairement absentes du Git public : le corpus PDF privé, une vérité terrain revue, le moteur JIN complet préparé sous `model/` et les modèles locaux installés sous `data/learning/`. Le préflight bloque proprement si l'une de ces entrées manque et propose des chemins détectés localement. Le panel complet peut installer automatiquement `JIN_MODELS_AVAILABLE.zip` et préparer le cœur si `JIN_CORE_ENGINE=/chemin/engine.zip` est fourni.

Pour vérifier uniquement la plomberie Qwen sans données Bosch :

```bash
make benchmark-smoke
```

Les résultats synthétiques sont explicitement marqués comme non publiables en accuracy métier.

Guide et commandes : [Open-weight information-extraction benchmark](benchmarks/open_weight_comparison/README.md).

## Démarrage immédiat

Le dépôt supporte maintenant un mode **standalone CPU** qui n'a pas besoin du package `uda` pour utiliser les routeurs document/PDF/champs/zones/cellules.

1. Place `JIN_MODELS_AVAILABLE.zip` à la racine du dépôt.
2. Installe et vérifie les modèles :

```bash
./scripts/install-models.sh JIN_MODELS_AVAILABLE.zip
```

Sous PowerShell :

```powershell
.\\scripts\\install-models.ps1 .\\JIN_MODELS_AVAILABLE.zip
```

3. Lance :

```bash
docker compose -f docker-compose.standalone.yml up --build
```

Les Compose utilisent `runc` par défaut afin de rester indépendants d'un
runtime global Docker Desktop incompatible. Surcharge possible avec
`CONTAINER_RUNTIME`. Ils transmettent aussi `HTTP_PROXY`, `HTTPS_PROXY` et
`NO_PROXY` aux builds lorsque ces variables existent sur l'hôte.

4. Teste :

Configure `JIN_EXTRACT_TOKEN` avec un jeton de service disposant du droit
`extraction.run` (voir [JIN Studio](docs/JIN_STUDIO.md)).

```bash
curl http://localhost:8000/health
curl -H "Authorization: Bearer $JIN_EXTRACT_TOKEN" -F "file=@commande.pdf" http://localhost:8000/analyze
```

Pour le mode complet `/extract`, prépare d'abord le moteur cœur avec `./prepare-model.sh <jin-core-engine.zip>`, puis utilise `docker compose up --build`.

Guide complet : [Runtime Setup](docs/RUNTIME_SETUP.md).

JIN peut apprendre à partir de corrections explicitement revues, en plus des
modèles CPU préentraînés et des garde-fous déterministes du runtime.

L'interface protégée **JIN Studio** est disponible sur
`http://localhost:8080/studio.html`. Elle centralise l'annotation humaine des
PDF, les révisions, la création des datasets et les entraînements isolés,
sans alourdir le parcours ADV de GenieCommande. Voir
[la documentation JIN Studio](docs/JIN_STUDIO.md).

Les PDF, annotations, comptes, cœur JIN, modèles appris et feedback peuvent être
sauvegardés sans arrêter l'API, vérifiés par SHA-256 puis externalisés vers un
conteneur Azure Blob privé avec l'identité managée de la VM. La procédure de
test local et de reprise est décrite dans
[Sauvegarde et restauration](docs/BACKUP_AND_RESTORE.md).

L'état de préparation, les critères de validation du premier dataset, le
passage en shadow, la promotion et la checklist VM sont regroupés dans
[Préparation à la production](docs/PRODUCTION_READINESS.md).

Les intégrations distantes disposent aussi d'une API REST authentifiée sous
`/api/studio` et d'un serveur MCP Streamable HTTP sous `/mcp`. Compose les garde
sur `127.0.0.1` par défaut ; l'ouverture réseau doit passer par un VPN ou un
reverse proxy HTTPS. Une annotation sauvegardée ne modifie jamais directement
le runtime : validation humaine, dataset versionné, entraînement candidat,
évaluation et promotion restent des étapes séparées.

## Historique des capacités spatiales et d'apprentissage

Les sections V5.2 à V5.7 ci-dessous décrivent les étapes historiques qui ont
construit les routeurs CPU, les zones et les cellules. Elles ne remplacent pas
le numéro de runtime actuel indiqué plus haut.

## V5.7 - Cell & Sub-Zone Intelligence

V5.7 découpe les zones V5.6 en **colonnes, lignes et cellules sémantiques**. Les tableaux `LINE_ITEMS` exposent désormais `subzones[]`, `rows[]` et `cells[]`; les composants d'adresse, métadonnées commande et totaux reçoivent également un `cell_id`.

Sur les 15 PDF uniques disponibles pour la régression :
- **218/219 composants d'adresse (99,54 %)** sont rematchés à une cellule précise dans leur zone V5.6 ;
- **13/14 PDF natifs** ont un tableau de lignes segmenté ;
- 41 lignes de données et 309 cellules non-header ont été reconstruites.

Ces chiffres mesurent la **couverture de localisation**, pas une accuracy spatiale vérité-terrain. V5.7 ajoute donc aussi un évaluateur IoU/contamination à utiliser dès que des boîtes humaines revues seront disponibles.

Voir [V5.7 Cell & Sub-Zone Intelligence](docs/V5_7_CELL_SUBZONE_INTELLIGENCE.md).

## V5.6 - Spatial Zone Intelligence

JIN segmente maintenant la page en **zones métier explicites** avant d'accepter les champs appris : fournisseur, livraison, facturation, métadonnées commande, tableau de lignes et totaux.

Chaque zone expose séparément `structural_bbox`, `content_bbox`, `content_regions[]` et un `search_bbox` compact. Sur les 15 PDF uniques disponibles pour la régression spatiale, le ratio médian `search_bbox / contenu utile` passe d'environ **6,4x à 2,17x**, soit ~**66 % de surface parasite en moins**.

Les spans statistiques `ADDRESS_*`, `ORDER_*` et `TOTAL_*` sont désormais rejetés lorsqu'ils tombent hors d'une zone compatible détectée.

Voir [V5.6 Spatial Zone Intelligence](docs/V5_6_SPATIAL_ZONE_INTELLIGENCE.md).

## V5.5.2 - généralisation multi-gabarits

Le moteur géométrique ne dépend plus d'une disposition gauche/droite fixe. Il associe maintenant les blocs d'adresse à leurs ancres par proximité, sait lire des tableaux `N° Document / Pièce / N° Commande / Date`, les tableaux de synthèse `NET H.T. / TVA / TTC / NET A PAYER`, et normalise les plages `124 126`, `124,126`, `123 - 125`.

Le nouveau lot représente **17 exécutions sur 15 PDF uniques** : les 9 précédents plus 8 uploads WENDEL, SISCA, GARANKA, ISERBA/GAZ SERVICE RAPIDE et une offre SFCP, dont 2 PDF POISSY déjà présents dans le lot précédent. Les 9 anciens restent stables et les nouveaux champs critiques attendus sont retrouvés sans réintroduire les faux CP monétaires.

Le routeur PDF passe aussi en V3 avec un a priori statistique appris `P(decision | family)` sur le train uniquement. Sur les 396 validations : décision **93,43 % -> 94,19 %**, sans réglage de poids sur le holdout.

Voir [V5.5.2 Template Generalization](docs/V5_5_2_TEMPLATE_GENERALIZATION.md).

## V5.5.1 - durcissement géométrique

Le test sur 9 bons de commande réels a révélé que certains PDF stockent une même ligne visuelle dans plusieurs blocs internes. V5.5.1 reconstruit donc les lignes par coordonnées Y et combine cette géométrie avec le modèle statistique V5.5.

Sur ce lot de régression, les champs auparavant manquants passent à **9/9** pour le n° de commande, la date, le Total HT, le CP/ville fournisseur et le CP/ville livraison. Les faux candidats `RODAS DE` passent de 2 à 0 et les montants pris pour des codes postaux de 7 documents à 0.

Les suggestions restent `requires_review=true`. Voir [V5.5.1 Geometry Hardening](docs/V5_5_1_GEOMETRY_HARDENING.md).

## V5.5 - apprentissage faible des champs

JIN apprend maintenant aussi des **champs token/position** sur les vrais PDF, toujours en CPU. Le modèle V2 est entraîné sur la première page des 1 572 documents train avec des labels faibles déterministes haute précision, puis évalué sur les 396 documents validation.

Sur les 372 PDF validation disposant de texte natif, l'accord avec les labels faibles atteint **98,97 % token accuracy** et **97,82 % macro-F1**. Ces métriques ne sont pas présentées comme une accuracy terrain : chaque sortie reste `requires_review=true`.

Le runtime préfère le texte/les coordonnées PDF natives et bascule sur Tesseract OCR pour les scans. Il propose notamment numéro, type/nom de voie, code postal, ville, CEDEX, BP/CS/TSA, n°/date de commande et certains totaux. Les suggestions sont exposées dans `weak_field_suggestions` et **ne remplacent jamais silencieusement les champs du moteur cœur**.

Modèle attendu :

```text
data/learning/jin-field-weak-router-v2-cpu.joblib
```

Endpoint :

```bash
curl -F "file=@commande.pdf" http://localhost:8080/api/learning/field-route
```

Voir [V5.5 Weak Field Learning](docs/V5_5_WEAK_FIELD_LEARNING.md).

## V5.4 - apprentissage sur les vrais PDF

Le corpus complet est maintenant matérialisé et utilisé réellement : **1 572 PDF d'entraînement + 396 PDF de validation = 1 968 PDF réels**, soit **2 877 pages**. Aucun pointeur Git LFS ne reste dans le corpus utilisé pour le benchmark et aucun SHA-256 identique ne traverse train/validation.

La baseline de production est désormais **CPU-only** : texte PDF natif + géométrie des mots/pages + représentation visuelle 16×16 de la première page. Aucun GPU n'est requis.

Résultats sur les 396 PDF de validation, jamais utilisés pour ajuster les poids :

- famille documentaire : **99,75 %** (395/396), macro-F1 **99,30 %** ;
- `keep/review/remove` : **93,43 %**, macro-F1 **88,12 %**.

Le classifieur famille est calibré par validation croisée uniquement sur le split d'entraînement ; le classifieur de décision conserve le modèle brut, qui est plus précis sur ce corpus.

Le modèle attendu par le runtime :

```text
data/learning/jin-pdf-fusion-router-v3-cpu.joblib
```

Voir [V5.4 - entraînement vrais PDF](docs/V5_4_REAL_PDF_TRAINING.md).

## V5.2

La mémoire statistique apprend :

- les rôles d'adresse (`ship_to`, `bill_to`, `supplier`, `buyer`, etc.) ;
- les composants structurés d'une adresse : bâtiment, numéro, suffixe, type/nom de voie, zones, BP/TSA/CS, code postal, ville, CEDEX, INSEE, région, pays, etc.

Seules les corrections explicitement validées par un humain sont envoyées à
`POST /feedback`. Elles sont persistées localement puis intégrées par un
entraînement en lot avant d'être réutilisées sur les extractions suivantes.

La couche reste prudente : elle complète d'abord les champs manquants, ne remplace un rôle que si le signal existant est faible et ne positionne jamais `is_verified_real_address=true`. La validation d'existence reste du ressort de la BAN/Géoplateforme ou d'un référentiel officiel approuvé.

Voir [la documentation statistique](docs/STATISTICAL_LEARNING.md).

## Layout / vision

La voie de production ne dépend plus d'un GPU : le routeur V5.4 apprend directement les vrais PDF avec PyMuPDF, une représentation visuelle basse résolution, la géométrie et le texte natif.

Le code LayoutLMv3 reste disponible comme piste de recherche, mais il n'est plus une dépendance de déploiement. Pour apprendre les **champs** eux-mêmes (adresses, lignes, totaux), le blocage restant est la présence de labels région/token revus, pas la puissance de calcul.

## Architecture

```text
Moteur JIN empaqueté (model/ local)
        |
        v
jin_runtime.app
  |-- proxy des routes cœur
  |-- réconciliation déterministe métier 5.17
  |-- enrichissement statistique de /extract
  |-- contrat canonique jin-clean-extraction-v3
  |-- porte qualité CHECKS_PASSED / REVIEW_REQUIRED
  |-- POST /feedback
  |-- GET /learning/status
        |
        v
Docker Compose / Nginx

Corrections JSON -----------------> mémoire statistique adresses
Vrais PDF + labels documentaires -> routeur multimodal CPU V5.4
JSON corrigés + vrais PDF --------> pré-annotations champs à revoir
Annotations revues ---------------> futur extracteur champ-par-champ CPU
```

## Installation

```bash
git clone https://github.com/RedakArraid/jin-model.git
cd jin-model
./prepare-model.sh <jin-engine.zip>
docker compose up --build
```

Accès :

- UI : http://localhost:8080
- santé : http://localhost:8080/api/health
- apprentissage : http://localhost:8080/api/learning/status
- routeur PDF CPU : POST http://localhost:8080/api/learning/pdf-route
- suggestions champs CPU : POST http://localhost:8080/api/learning/field-route

Le ZIP moteur doit contenir `requirements.txt` et le package `uda/`. `prepare-model.sh` accepte une archive V4.8 ou V5.x.

## API

```bash
curl http://localhost:8080/api/health
curl -H "Authorization: Bearer ${JIN_EXTRACT_TOKEN}" -F "file=@commande.pdf" http://localhost:8080/api/extract
curl -H "Authorization: Bearer ${JIN_STUDIO_REMOTE_TOKEN}" http://localhost:8080/api/learning/status
curl -X POST http://localhost:8080/api/feedback \
  -H "Authorization: Bearer ${JIN_FEEDBACK_TOKEN}" \
  -H "Content-Type: application/json" \
  --data-binary @feedback-v1.json
```

`POST /feedback` est désactivé tant que `JIN_FEEDBACK_TOKEN` n'est pas
configuré. Il accepte uniquement le
[contrat de feedback humain v1](docs/FEEDBACK_CONTRACT_V1.md). Le
réentraînement est exécuté en batch dans Docker par défaut, afin que l'ingestion
reste rapide lorsque l'historique grandit.

## Entraînement CPU sur les vrais PDF

```bash
pip install -r requirements-pdf-training.txt

python training/pdf/train_cpu_multimodal.py \
  --corpus-root /chemin/vers/corpus \
  --metadata-dir /chemin/vers/metadata \
  --output data/learning/jin-pdf-fusion-router-v3-cpu.joblib \
  --metrics data/learning/jin-pdf-fusion-router-v3-cpu-metrics.json
```

Le dossier corpus doit contenir `test/` et `validation/`. Le script vérifie les labels par SHA-256 lorsque le manifeste le permet.

Test direct d'un PDF via l'API :

```bash
curl -F "file=@commande.pdf" http://localhost:8080/api/learning/pdf-route
```

## Préparer les labels champ-par-champ

Le corpus actuel fournit des labels documentaires, pas des boîtes revues pour chaque champ. V5.4 ajoute donc un bootstrap à partir des **sorties JIN corrigées** :

```bash
python training/annotations/bootstrap_from_extractions.py \
  --pdf-root /chemin/vers/corpus \
  --extractions-dir /chemin/vers/json-corriges \
  --output-dir corpus/annotations \
  --report data/annotation_bootstrap_report.json
```

Le script retrouve les valeurs structurées dans les mots/coordonnées du PDF et produit des boîtes normalisées avec :

```json
{
  "annotation_source": "jin_structured_output_weak_label",
  "requires_review": true
}
```

Ces pré-annotations ne sont **pas** considérées comme vérité terrain avant revue. Elles servent à construire le dataset nécessaire pour apprendre ensuite les adresses, lignes, dates, références et totaux au niveau champ.

## Entraînement statistique

```bash
python training/train_statistical.py --feedback feedback/learning_feedback.jsonl --model-dir data/learning
```

Seuils runtime par défaut :

```text
JIN_ROLE_OVERRIDE_THRESHOLD=0.93
JIN_COMPONENT_FILL_THRESHOLD=0.88
JIN_ALLOW_ROLE_OVERRIDE=1
JIN_FILL_MISSING_COMPONENTS=1
```

## Corpus PDF Git LFS

Les PDF réels doivent être placés sous `corpus/pdfs/` et suivis via `.gitattributes`.

```bash
git lfs install
./scripts/materialize-lfs-corpus.sh
pip install -r requirements-vision.txt
python training/vision/prepare_layout_dataset.py --manifest corpus/manifest.jsonl --output data/layout
python training/vision/train_layoutlmv3.py --data data/layout --output artifacts/layoutlmv3-jin
```

Le workflow GitHub Actions **Train layout vision model** peut préparer les données et lancer le fine-tuning une fois le vrai corpus LFS disponible.

## Tests

La suite Python complète cible Linux (CI, WSL ou conteneur), notamment parce
que le benchmark de ressources utilise le module standard Unix `resource`.
Après installation des dépendances runtime :

```bash
pip install -r runtime-requirements.txt "pytest>=8,<10"
PYTHONPATH=tests/support:core_overrides:. python -m pytest tests -q
node --test tests/test_*.js
```

Après construction du mode complet, la régression du cœur superposé se lance
dans l'image finale. `pytest` est installé uniquement comme outil de test dans
le conteneur en cours :

```bash
docker build --target test -t jin-model-test .
docker run --rm --init jin-model-test
```

Cette image de test exécute aussi `core_overrides/tests`. Elle exige le cœur
local 5.1.0 préparé sous `model/`; ce moteur et ses PDF privés sont absents du
dépôt Git. Le test `test_v41_real_layout.py` s'ignore explicitement si sa
fixture privée est absente, au lieu d'échouer dès la collecte. Le test PDF
synthétique versionné couvre la lecture des montants imprimés en fragments.
La CI du dépôt exécute tous les tests suivis du runtime et de l'interface,
mais ne prétend pas valider le cœur absent du dépôt.

Pour une régression locale sur des PDF revus, `scripts/benchmark_cpu.py`
accepte `--expected` avec des valeurs par document, dont `order_date`,
`line_items` (liste ordonnée avec référence, quantité, prix et montant),
`total_net`, `total_vat` et `total_gross`. Utiliser `--file-list` pour rejouer
exactement les PDF attendus. Une attente non évaluée fait échouer le benchmark.
Ne pas versionner les PDF clients ni les valeurs privées sans gouvernance
appropriée; les données synthétiques ne prouvent pas la précision métier.

## Données

`model/`, `data/`, `feedback/`, `artifacts/` et les ZIP locaux sont ignorés par Git.
Les PDF clients et annotations restent dans un stockage privé approuvé, hors
Git. Les volumes peuvent être externalisés avec `JIN_DATA_ROOT`,
`JIN_FEEDBACK_ROOT`, `JIN_CORE_ROOT` et `JIN_BACKUP_ROOT`. Le script
`scripts/jin_release.py` exporte/contrôle une image runtime complète identifiée
par son empreinte ; les sauvegardes incluent désormais la BAN et les réglages
fonctionnels non secrets par défaut. Voir [la procédure de migration,
sauvegarde et restauration](docs/BACKUP_AND_RESTORE.md).

## Extraction locale CPU et contrôle qualité

Le Compose complet active `JIN_OFFLINE=1` : backend local, pas de géocodage
Internet, pas de moteur Azure ni de modèle distant. L'API rejoint uniquement
le réseau Docker interne `inference`; l'interface reste sur
http://localhost:8080. La construction initiale de l'image et l'installation
des dépendances nécessitent encore Internet.

Les correctifs du moteur empaqueté sont versionnés dans `core_overrides/`.
Ils sont appliqués par `prepare-model.sh` et au build Docker, même si `model/`
reste ignoré par Git. Ces correctifs sont validés avec le cœur local 5.1.0 ;
une autre version d'archive doit repasser les tests avant utilisation.
Ils couvrent notamment les libellés d'adresse sur
plusieurs lignes, les contacts liés à leur rôle, le routage commande/devis/CGV,
les tableaux multipages et les PDF hybrides texte + en-têtes raster.

`/extract` expose `extraction_decision` après tous les enrichissements :

- `REVIEW_REQUIRED` : champs manquants, conflits ou contrôles non satisfaits,
  avec des codes et chemins explicites ;
- `CHECKS_PASSED` : contrôles automatiques satisfaits, **pas une garantie
  d'exactitude ni une autorisation d'intégration automatique**.

Les rôles livraison/facturation sont requis pour passer ces contrôles ; leur
absence peut être légitime dans la source mais nécessite alors une revue.
Le numéro de commande client reste dans `purchase_order.number`, distinct de
`customer_reference` (référence client), `quote_number` (devis) et des codes
produit. `order_number_check` conserve sa preuve page/coordonnées/texte,
signale les preuves manquantes, les dates suspectes et les candidats
contradictoires, sans modifier le numéro ni supprimer ses zéros initiaux.
Les adresses ne sont pas déclarées réelles/vérifiées sans référentiel local
approprié. Les corrections financières n'inventent ni ne remplacent un montant
imprimé : elles peuvent normaliser un jeton source sans ambiguïté et recalculer
seulement un montant que JIN avait lui-même dérivé. Aucun apprentissage n'est
fait sur les prédictions non revues.

### Référentiel d'adresses local

La BAN peut être indexée localement sans conserver les CSV décompressés :

```powershell
python scripts/build_ban_index.py --all --output data/reference/ban
```

L'index est reprenable, construit une empreinte exacte des adresses et un
dictionnaire départemental des voies/communes. Une correspondance exacte peut
valider l'existence d'une adresse française ; une voie proche reste une simple
suggestion avec revue obligatoire. Le référentiel ne change jamais le rôle
`ship_to`, `bill_to`, `buyer` ou `supplier`. Source : Base Adresse Nationale,
Licence Ouverte 2.0. Une absence BAN n'est jamais présentée comme preuve que
l'adresse est fausse (cas possibles : CEDEX, BP, donnée récente ou incomplète).
La BAN publiant des fichiers quotidiens, relancer la commande avec `--force`
reconstruit les départements à partir de la version courante.

### JSON métier propre

La réponse complète contient `normalized_output` avec le contrat canonique
`jin-clean-extraction-v3` : document, commande, parties, adresses,
lignes, frais, totaux, qualité et preuves. Les détails OCR restent dans la
réponse historique pour le diagnostic. Pour recevoir uniquement le contrat :

```bash
curl -H "Authorization: Bearer ${JIN_EXTRACT_TOKEN}" -F "file=@commande.pdf" "http://localhost:8080/api/extract?view=clean"
```

Le schéma JSON formel du contrat courant est disponible sur
`http://localhost:8080/api/schemas/jin-clean-extraction-v3` et dans
`jin_runtime/schemas/jin-clean-extraction-v3.schema.json`. Le schéma V2 reste
exposé uniquement pour valider ou migrer des archives ; il n'est plus produit.

Le bouton de téléchargement de l'interface exporte cette vue propre.

Les valeurs métier de cette vue utilisent un seul espace horizontal entre les
groupes : `dse  g idn  47` devient `dse g idn 47` (y compris les tabulations et
espaces insécables). Les retours à la ligne des libellés postaux sont conservés.
Les valeurs brutes et les preuves source restent disponibles sans cette
normalisation, de même que le nom du fichier. Aucun espace n'est ajouté autour
des séparateurs : dans un PDF natif, des fragments d'identifiant qui se touchent
réellement sont réunis dès la lecture. Ainsi `5889382/ 8742` ne devient pas
`5889382 / 8742`. Les espaces visibles ne sont pas supprimés et les coordonnées
OCR seules ne justifient pas cette reconstruction native.

Le contrat V3 possède un propriétaire unique pour chaque information :
`order.parties.<role>` contient l'identité, les contacts et les immatriculations,
tandis que `order.addresses.<role>.selected` contient uniquement l'adresse
postale sélectionnée. `alternatives` n'est présent qu'en cas d'ambiguïté et ne
répète jamais `selected`. Les anciens alias `parties.*.address`,
`order.delivery_address` et `delivery_address_selection` ont été supprimés.
Plusieurs candidats `ship_to` ne sont jamais départagés silencieusement : le
statut du rôle passe à `AMBIGUOUS` et la décision demande une revue.

Les codes d'agence, de site ou de succursale du client sont exposés séparément
dans `order.customer_agency_code` et, lorsqu'ils sont liés à la livraison, dans
`order.parties.ship_to.customer_agency_code`. Un code non explicitement
libellé n'est promu que s'il est corroboré dans l'en-tête et le bloc de
livraison ; il est alors exclu du libellé postal propre mais conservé dans la
preuve source.

Benchmark local reproductible, depuis un environnement ayant les dépendances
du moteur et du runtime ainsi que Tesseract :

```powershell
python scripts/benchmark_cpu.py ARCHIVES_CDES_ESKER_PDF_002001-005000 --limit 20 --seed 42 --output data/evaluation/cpu-sample.json
```

Le script déduplique par SHA-256, interdit le réseau dans le processus et ne
modifie pas les PDF. `--file-list liste.json` rejoue une sélection précise ;
`--expected attendus.json` compare uniquement des valeurs relues explicitement
fournies (numéro, type, nombre de lignes, total HT, composants par rôle et
contacts). Les rapports mesurent couverture, alertes et temps CPU ; ils ne
prétendent pas mesurer une précision terrain sans annotations indépendantes.
Les fichiers de résultats et les valeurs client attendues restent dans
`data/evaluation/`, ignoré par Git.

## Version

- Runtime : `5.20.0-canonical-contract`
- Cœur : `5.1.0`
- Contrat propre : `jin-clean-extraction-v3`
