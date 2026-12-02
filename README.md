# NetEthic – Agents IA de prospection (Data For Ethic)

Chaîne d'agents IA qui automatise la prospection du programme NetEthic (prévention du harcèlement) auprès des
établissements scolaires : référentiel des établissements, classification, intégration au CRM Odoo, etc.

**Déployer sur un serveur : tout tourne dans Docker avec `docker compose up -d` (MongoDB, Odoo, Airflow et leurs bases) : voir `docs/DEPLOIEMENT.md`.** Les commandes `python -m outils.xxx` ci-dessous s'écrivent `docker compose run --rm agents -m outils.xxx` dans Docker.

| Agent | Rôle | État |
|---|---|---|
| **Référentiel** | Tous les établissements de France (sources officielles + vérification web), import de fichiers (PDF, Excel…) | ✅ |
| **Enregistrement CRM** | Enregistrement des établissements, contacts et opportunités dans Odoo, sans doublon ; tags statut, type, secteur et nature | ✅ |
| **Classification** | Classement Chaud / Tiède / Froid de toute la France depuis 2000, score de 0 à 1 pour les Chauds : presse (Google News + Bing), sites officiels, agent vérificateur, recherche approfondie, fiche d'un établissement à la demande | ✅ |
| **Enrichissement** | Décideurs des établissements Chauds (direction, vie scolaire), avec source et date | ✅ |
| **Messages** | Brouillons d'emails personnalisés pour les Chauds, modifiables et validables dans Odoo (n'envoie jamais rien) | ✅ |
| **Alerte email** | Un email par jour avec les nouveaux cas Chauds (score, type, UAI, téléphone, responsable, sources) | ✅ |
| **Agent principal** | Une seule discussion pour tout le travail : il regarde nos données, appelle Référentiel, Enrichissement, Classification, Enregistrement CRM et Messages pour ce qui manque, vérifie et rend compte | ✅ (à tester en conditions réelles) |
| Envoi et relance | Envoyer les messages validés et relancer (après le RGPD) | à venir |
| Scoring et affectation | Noter selon les réponses reçues et affecter à un commercial | à venir |

Les fichiers et les commandes gardent les anciens codes : `a1a` = Référentiel, `a1b` = Enrichissement, `a2` = Classification, `a3` = Enregistrement CRM, `a4` = Messages.

**État des données** : 73 800 établissements de France (dont 20 100 dans le périmètre : collèges, lycées, universités, IUT, grandes écoles, publics et privés) ; 100 % du supérieur et ~75 % des collèges/lycées ont leur site officiel.

**Technologies** : Claude Agent SDK (orchestration), Groq puis Kaisens (LLM gratuits, en premier), Claude (relais
et agent vérificateur),
MongoDB (base des établissements), Odoo 17 (CRM). Toutes les règles métier sont dans `config.yaml`.

---

## 1. Prérequis

- **Docker Desktop** installé et démarré.
- **Odoo** : le projet `workysafe-business` lancé sur la machine, avec une base contenant l'application CRM
  et une **clé API** (Odoo → Préférences → Sécurité du compte → Nouvelle clé API). Si Odoo n'est pas encore
  installé : voir la section 9. Indiquer son port dans `.env` (`ODOO_PORT`, 8018 ou 8069).
  Le Référentiel fonctionne sans Odoo ; seul l'Enregistrement CRM en a besoin.
- **Clés API** : Claude (Anthropic) et Kaisens. Elles ne sont **jamais** envoyées par mail ni mises dans Git :
  chacun utilise les siennes, ou les reçoit par un canal sécurisé.

## 2. Installation (une seule fois)

```bash
# 1. Récupérer le projet (GitLab ou dossier partagé), puis dans le dossier du projet :
copy .env.example .env          # Windows   (Linux / Mac : cp .env.example .env)
#    -> ouvrir .env et remplir : ANTHROPIC_API_KEY, VLLM_API_KEY, ODOO_DB, ODOO_LOGIN, ODOO_API_KEY

# 2. Construire l'image des agents et démarrer MongoDB
docker compose build
docker compose up -d mongo

# 3. Vérifier les connexions (MongoDB, Odoo, Kaisens, Claude)
docker compose run --rm agents

# 4. Charger les ~70 000 établissements de France (gratuit, environ 2 minutes)
docker compose run --rm agents -m agents.a1a --mise-a-jour
```

Résultat attendu à l'étape 3 : `OK` pour MongoDB, Odoo et Claude (Kaisens peut être indisponible : Claude prend
alors le relais automatiquement ; Groq est facultatif).

## 3. Lancer un agent

```bash
docker compose run --rm agents -m agents.a3     # agent Enregistrement CRM (Odoo)
docker compose run --rm agents -m agents.a1a    # agent Référentiel
```

On discute en français (ou dans une autre langue) ; écrire `quitter` pour sortir.
Le coût Claude de la session est affiché après chaque réponse.

## 4. Scénarios de test

### Agent Enregistrement CRM (Odoo)

| # | Message | Résultat attendu |
|---|---|---|
| 1 | `Enregistre le lycée Victor Hugo à Lyon, statut chaud, score 0.9, cas de cyberharcèlement signalé dans la presse, contact Paul Martin, CPE, paul.martin@exemple.fr` | Demande le code UAI (n'invente rien) |
| 2 | `0699905E` | Crée société + contact + opportunité (visible dans Odoo → CRM, étiquette Chaud, étoiles) |
| 3 | `Ajoute le numéro 04 72 55 66 77 à Paul Martin du lycée Victor Hugo, UAI 0699905E` | Met à jour le contact, sans doublon |
| 4 | `Est-ce que le lycée Victor Hugo (UAI 0699905E) est dans Odoo ? Qui sont ses contacts ?` | Établissement, contacts, statut, score |
| 5 | `Is it registered in Odoo?` | Répond en anglais |
| 6 | `Combien font 2 + 2 ?` | Refuse : « Ce n'est pas mon rôle… » |

### Agent Référentiel

| # | Message | Résultat attendu |
|---|---|---|
| 0 | `Mets à jour le référentiel, en simulation d'abord` | Télécharge les sources officielles, montre nouveaux / modifiés / fermés sans écrire |
| 1 | `Combien d'établissements sont dans la base ?` | Nombre par type, date de mise à jour |
| 1 bis | `Cherche les lycées de Villeurbanne` | Liste avec UAI, type, site web |
| 2 | `Vérifie cette liste : INSA Lyon à Villeurbanne, Lycée inexistant à Paris` | INSA reconnu (sigle compris), l'autre introuvable |
| 3 | Copier `exemples/test_etablissements.xlsx` dans `donnees/imports/`, puis `Importe le fichier test_etablissements.xlsx, sans enregistrer` | 5 reconnus (dont INSA Lyon par son sigle), « Lycée Imaginaire » inconnu ; téléphones comparés à la base |
| 3 bis | Même chose avec n'importe quel PDF, Word ou Excel listant des établissements | Établissements reconnus / inconnus, informations identiques / plus anciennes / non vérifiées, personnes en attente |
| 4 | `Enregistre` | N'écrit que ce qui est vérifié |
| 5 | `Combien font 2 + 2 ?` | Refuse : « Ce n'est pas mon rôle… » |

La mise à jour du référentiel se fait aussi **sans discussion** (à programmer chaque semaine si besoin) :
`docker compose run --rm agents -m agents.a1a --mise-a-jour`. L'agent la relance aussi tout seul au
démarrage si la dernière date de plus de 7 jours (`config.yaml` → `a1a.frequence_maj_jours`).

### Agent Classification (Chaud / Tiède / Froid)

```bash
python -m agents.a2                                              # discussion : « combien de Chauds dans le Rhône ? »
python -m agents.a2 --chauds "69 - Rhône" --simulation --excel   # un département, sans rien enregistrer
python -m agents.a2 --france --excel                             # toute la France, enregistré (1 à 2 nuits la 1re fois)
python -m agents.a2 --importer-a-verifier FICHIER.xlsx --par "Prénom Nom"   # appliquer l'onglet « À vérifier »
python -m agents.a2 --etablissement "Lycée Jean Moulin, Lyon"    # fiche : la base, puis les nouveautés
python -m tests.diag_google_liens                                # vérifier le décodage des liens Google News
python -m agents.a2 --reinitialiser                              # effacer les résultats de la classification avant une collecte complète
python -m outils.mode_ia claude                                  # IA : Claude seul, sans secours ; « complet » (défaut) = Claude d'abord, puis Groq, puis Kaisens en secours
python -m agents.a2 --enregistrer-dernier                        # réessayer seulement l'enregistrement de la dernière collecte
```

Arrêt à tout moment avec `Ctrl + C` ; relancer **la même commande** reprend où elle s'était arrêtée (mémoire 30 jours).

**Comment la Classification trouve les cas** : recherche dans la presse depuis 2000 (Google News + Bing, recherche adaptative
redécoupée jusqu'au mois là où il y a beaucoup d'articles, archives d'une trentaine de journaux) ; lecture des titres
(Groq, puis Kaisens, puis Claude) ; lecture du texte des articles quand le titre ne nomme pas l'établissement
(liens Google décodés) ; rattachement à la base ; recherche approfondie quand plusieurs établissements sont
possibles ; enquête sur les établissements **introuvables** (lecture de l'article, puis vérification web et ajout à la
base) ; **agent vérificateur** indépendant (Claude) qui contrôle établissement, type, relation et nature ;
**sites officiels** des établissements pour les actions de prévention.

**Fichier Excel** (`donnees/exports`) : **Résumé**, **Chauds** et **Tièdes** (une ligne par établissement, tous ses
cas et tous ses articles), **À vérifier** (ce que l'agent n'a pas pu classer seul, avec sa proposition et une
colonne Décision).

### Agent principal (orchestrateur)

```bash
python -m agents.principal        # une seule discussion ; « quitter » pour sortir
python -m outils.justification --voir UAI     # voir / changer à la main une justification (sauvegarde + annulation)
```

Exemples de demandes (dans la langue de votre dernier message) :
- « Voici une liste d'établissements : vérifie-les, classe-les et cherche les décideurs des Chauds. »
- « Prépare un message pour le lycée X » : il regarde d'abord nos données, ne lance que les étapes manquantes (Classification, Enrichissement, fiche, Messages).
- « Voici un message, change ceci » : l'agent Messages enregistre une nouvelle version (jamais d'envoi, jamais de validation sans demande).
- « Y a-t-il de nouveaux articles aujourd'hui ? » : rapport du matin de la Classification (gratuit) ; nouveau passage seulement avec accord.
- « Pourquoi est-il Chaud ? » / « Je n'aime pas cette justification » : explication, puis changement du TEXTE seulement, avec votre nom, une raison, une sauvegarde JSON et une commande d'annulation.
- Une demande hors sujet (devoirs, etc.) est refusée.

Garde-fous dans le code : aucun outil d'envoi ni outil intégré ; au-delà de `principal.grosse_tache_etablissements` établissements (config.yaml), l'écriture est refusée tant que le même lot n'a pas été montré (plan ou simulation) et que l'agent n'a pas demandé « Êtes-vous sûr ? ». La Classification ne réécrit plus une justification changée à la main. Tests : `python -m tests.test_principal`.

### Messages et coordonnées manquantes

Générer tous les messages, puis les déposer dans Odoo par lots (le dépôt dans Odoo ne s'annule pas par script) :

```bash
python -m agents.a4 --preparer --sans-site --ecrire          # tous les Chauds ; MongoDB seulement, annulable
python -m agents.a4 --deposer-odoo --limite 100              # 100 notes Odoo par commande ; relancer jusqu'à « il en reste 0 »
```

Chercher sur le web les coordonnées manquantes (Chauds sans email ou sans téléphone d'établissement), plafond de dépense 4 $ :

```bash
python -m agents.a1b --manquants --compter                   # combien, coût maximal estimé : aucune recherche
python -m agents.a1b --manquants                             # lance les recherches (plafond 4 $, jamais dépassé) ; chaque matin le pipeline le lance, plafond 1 $
python -m outils.sauvegarde_mongo                            # sauvegarde JSON complète avant une grosse opération
```

Le **message dans Odoo** (onglet « Message NetEthic » de l'opportunité : statut, objet, texte, modifiables par l'équipe) et le **pipeline quotidien** : voir `docs/PIPELINE.md`.

```bash
python -m outils.odoo_message --preparer --ecrire        # UNE fois : crée les champs, l'onglet et deux filtres dans Odoo (simulation sans --ecrire)
python -m outils.odoo_message --remplir --ecrire --limite 100     # écrit les brouillons existants dans les champs (relancer jusqu'à « 0 »)
python -m outils.odoo_message --relire --ecrire          # enregistre les corrections faites dans Odoo (chaque matin dans le pipeline)
python -m outils.odoo_presentation --doublons-notes      # notes « Brouillon de message » posées deux fois (simulation ; --ecrire pour supprimer, avec sauvegarde)
```

## 5. Règles importantes (pour comprendre les réponses)

- **Chaud** : un cas de harcèlement ou de violence (même une agression unique) entre membres de l'établissement,
  rapporté par la presse ; **un seul article suffit**, plus il y a de journaux, plus le score est haut.
- **Tiède** : une action de prévention (presse ou site officiel), ou un incident qui n'est pas du harcèlement
  (incendie, dégradation, intrusion ; police, drogue aux abords). La colonne **Nature** les distingue.
- **Froid** : rien trouvé. Le statut ne peut que **monter** (Froid → Tiède → Chaud).
- Le **site de l'établissement** ne prouve jamais un cas Chaud (seulement ses actions de prévention).
- Les sites qui republient (Yahoo, MSN…) ne comptent pas comme des journaux.
- **Justification** structurée (pourquoi, quoi, qui envers qui, où, quand) et **aucun nom de personne**.
- Ce que l'agent ne peut pas trancher seul va dans **À vérifier** : une personne décide, et la décision est gardée.
- Toutes les règles et tous les réglages sont dans `config.yaml` ; les clés dans `.env` (jamais partagé).

## 6. Commandes utiles

```bash
docker compose run --rm agents -m agents.a1a --mise-a-jour --simulation   # voir sans écrire
docker compose run --rm agents -m agents.a1a --inspecter                  # colonnes des sources
docker compose run --rm agents -m agents.a1a --liens                      # part des établissements avec un site
docker compose run --rm agents -m tests.test_llm                          # test du relais LLM
docker compose run --rm agents -m tests.test_a3                           # test des outils Odoo (simulation)
docker compose run --rm agents tests/diag_odoo.py                         # diagnostic connexion Odoo
docker compose down                                                              # arrêter (les données restent)
```

MongoDB Compass : `mongodb://localhost:27018`, base `netethic_agent`.

## 7. Problèmes fréquents

| Message | Cause | Solution |
|---|---|---|
| `Odoo : authentification refusée` | Clé API Odoo expirée ou login différent | Recréer la clé dans Odoo, mettre à jour `.env` |
| Odoo injoignable | Odoo pas démarré, ou port différent de 8018 | Lancer `workysafe-business` ; adapter `ODOO_URL` dans `docker-compose.yml` |
| `Kaisens … Connection error` | Serveur Kaisens indisponible | Rien à faire : Claude prend le relais |
| `plafond de N recherches web atteint` | Protection du coût | Augmenter `plafond_par_lancement` si le budget le permet |

## 8. Organisation du code

```
agents/      agents (a1a.py Référentiel, a1b.py Enrichissement, a2.py Classification, a3.py Enregistrement CRM, a4.py Messages) et fonctions communes (commun.py)
outils/      outils sans LLM : Odoo, référentiel, import de fichiers, recherche web, mémoire, relais LLM
prompts/     consignes des agents et des extractions (texte, modifiables)
contrats.py  format JSON des fiches échangées entre agents
config.yaml  toutes les règles métier (modèles, seuils, sources, plafonds...)
tests/       scripts de test et de diagnostic
exemples/    fichier d'exemple à importer (test_etablissements.xlsx)
```

## 9. Installer Odoo en local (si besoin, pour tester l'Enregistrement CRM)

1. Récupérer le projet `workysafe-business` (GitLab Data For Ethic).
2. Copier `docker-compose.local.yml` (fourni à part) à la racine de `workysafe-business`, à côté de son `Dockerfile`.
3. Dans ce dossier :
   ```bash
   docker compose -f docker-compose.local.yml up -d --build
   ```
   (première fois : plusieurs minutes). Odoo s'ouvre sur `http://localhost:8069`.
4. Sur `http://localhost:8069/web/database/manager` : créer la base **`netethic_agent`** (mot de passe principal :
   valeur `admin_passwd` du fichier `config/odoo.conf` du projet), langue Français, **sans données de démo**.
5. Se connecter, installer l'application **CRM**, créer une **clé API** (Préférences → Sécurité du compte).
6. Dans le `.env` des agents : `ODOO_PORT=8069`, `ODOO_DB=netethic_agent`, `ODOO_LOGIN=<email de connexion>`,
   `ODOO_API_KEY=<clé>`. Puis vérifier : `docker compose run --rm agents` (Odoo doit être OK).

## Nouveautés du 14/11/2026

```powershell
python -m agents.a2 --quotidien [--simulation]      # veille : nouveaux articles depuis le dernier passage + rapport du matin
python -m agents.a1a                                # « liste des établissements de Tunis » : fichier Excel au-delà de 5 résultats
python -m agents.a3                                 # « affiche les cas Chauds dans le CRM à Lyon »
python -m tests.test_lot                            # tests du lot (sans réseau)
```

- **Airflow (Classification : lundi à vendredi à 9 h 30 ; Référentiel : lundi à 9 h 30)** : dossier `airflow/`, procédure pas à pas dans `airflow/LISEZMOI.md`.
- **Établissements du monde (Référentiel)** : France = base officielle (gratuit) ; autre pays = recherche web par Claude, marquée
  « web, à vérifier », la ville est obligatoire (coût), rien n'est enregistré sans demande, et toujours hors périmètre.
- **Sortie** : jusqu'à `sortie.seuil_fichier` (5) résultats affichés, au-delà un fichier Excel dans `donnees/exports`.
- **Arabe** : `affichage.arabe_terminal: true` lie les lettres et remet le sens de lecture dans le terminal.
- **Modèle des discussions** : `modeles.agents_discussion` (Sonnet) ; les traitements en masse restent sur Haiku.
- **Enregistrement CRM** : nouvel outil `lister_dans_odoo` (par ville, statut, nom). **Classification** : outil `rapport_du_matin`.
- **Classification hors de France** : outil `harcelement_hors_france` (recherche web en arabe, anglais, français ; Chaud, Tiède ou Froid avec les
  sources ; 10 établissements au plus par demande ; résultats gardés à part dans `verifications_monde`, jamais dans la base française).
- **Classification, cas par ville** : outil `harcelement_par_ville` (« y a-t-il des cas au Caire depuis 12 mois ? », sans liste ; date, source et
  établissement nommé pour chaque cas). **Classification, toute une liste** : `harcelement_hors_france` accepte une liste, un fichier du Référentiel (lot
  suivant avec `a_partir_de`) ou directement pays + ville ; au-delà de 10 établissements, le coût est annoncé et l'accord exigé.

## Google Maps (établissements du monde : nom, adresse, téléphone, site web)

Hors de France, le Référentiel utilise Google Maps (Places API « New ») quand la clé est configurée ; sinon il garde la recherche web.
1. Google Cloud (console.cloud.google.com) : créer un projet, **ouvrir la facturation**, activer **Places API (New)**.
2. Créer une **clé API** et la restreindre à « Places API (New) » (restriction d'API) ; créer une **alerte de budget**.
3. Dans `.env` : `GOOGLE_MAPS_API_KEY=...` (jamais dans Git ni dans un message).
4. Coût : téléphone et site web = niveau « Enterprise » (environ 35 $ pour 1 000 requêtes ; 1 000 gratuites par mois, d'après la grille
   Google à vérifier dans la console) ; 20 établissements par requête ; plafond `google_maps.plafond_requetes` par lancement.
5. Google ne donne pas l'email : `contacts = true` le lit sur le site officiel de l'établissement (adresses génériques seulement ;
   adresses nominatives et personnelles jamais retenues, `robots.txt` respecté).
6. Conditions de Google : seuls le `place_id` (sans limite) et les coordonnées (30 jours) sont conservables. Les lignes portent
   `a_supprimer_avant` et ne sont pas enregistrées dans la base (`google_maps.conserver_contenu: false`) tant que le juridique n'a pas validé.

## OpenStreetMap (gratuit, sans clé ni carte bancaire)

Hors de France, sans clé Google, le Référentiel utilise OpenStreetMap (API Overpass) : `source = auto` choisit Google si la clé existe, sinon
OpenStreetMap, sinon la recherche web ; `source = osm` le force. Aucune configuration obligatoire ; mettre son email dans
`osm.contact` (config.yaml) est recommandé. Licence ODbL : citer « © les contributeurs d'OpenStreetMap » ; les données peuvent
être enregistrées. Limite : la liste est souvent partielle (couverture par des bénévoles), téléphone, site et email rarement
renseignés (`contacts = true` complète l'email depuis le site officiel). Écoles primaires et maternelles écartées.
