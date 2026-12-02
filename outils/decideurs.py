"""
PILOTE A1b – DÉCIDEURS des établissements Chauds (France) – SIMULATION : rien n'est écrit dans MongoDB (find seulement), aucun texte de page n'est gardé sur disque.

    python -m outils.decideurs --pilote --limite 3          -> premier essai sur 3 établissements (2 collèges ou lycées, 1 du supérieur)
    python -m outils.decideurs --pilote                      -> 10 collèges ou lycées + 10 établissements du supérieur, tous Chauds avec un site web
    python -m outils.decideurs --pilote --etablissement 0691675W 0692345X   -> des établissements précis
    python -m outils.decideurs --tous --budget 2                -> TOUS les Chauds avec un site, par priorité, par lots, plafond de dépense cumulé, reprise après arrêt (voir plus bas)

Cible : les DÉCIDEURS seulement – direction (proviseur, principal, directeur, président), adjoints, CPE, vie scolaire ou vie étudiante, référent harcèlement ou
égalité, RH du supérieur. Jamais un simple enseignant, un élève, un étudiant, un surveillant ou une secrétaire.

Source unique : les pages du SITE OFFICIEL de l'établissement (accueil + 4 pages : équipe, direction, vie scolaire, organigramme, contact... ; tant que la direction et la vie scolaire ne sont pas toutes deux trouvées : 3 rubriques du menu au plus (« Établissement », « La vie au collège »...), puis 3 pages de plus au plus trouvées dans les pages lues), lues avec
contacts_site._telecharger (adresse sûre, robots.txt respecté, délai). Les PDF et les images ne sont pas lus.

Si la page écrit une civilité suivie d'un nom (« Mme Dubois, CPE ») et que l'IA gratuite ne propose personne, un second essai est fait avec le modèle plus fort (Claude, plafond de
dépense du projet). `--diagnostic` affiche page par page ce qui a été lu et envoyé à l'IA (aucun nom).

Avec --recherche, les établissements où la direction ET la vie scolaire manquent (site illisible compris) passent par une RECHERCHE WEB (Claude, plafonnée) qui cherche les personnes
cibles (nom, fonction, email, téléphone, WhatsApp, LinkedIn, réseaux) sur le web public, sans limite de sources, et l'établissement (LinkedIn, réseaux, numéros de téléphone). Le CODE garde pour chaque
information l'adresse de sa source (réellement renvoyée par la recherche) et sa date de lecture, et relit le nom et la fonction sur la page quand elle est lisible. LinkedIn n'est jamais lu automatiquement :
les coordonnées LinkedIn passent par un fichier de saisie manuelle. Règle changée le 2026-11-24 sur décision de l'utilisateur (RGPD à traiter avant tout usage réel).

Qui fait quoi :
  - le CODE choisit les pages, et n'envoie à l'IA que de courts EXTRAITS autour des mots de fonction (minimisation : le reste de la page, avec ses autres noms, ne sort pas) ;
  - l'IA propose des couples nom / prénom / fonction ;
  - le CODE vérifie : le nom est écrit tel quel dans la page, la fonction est une fonction cible ET écrite près du nom. Ce que l'IA invente est rejeté ;
  - email, téléphone et LinkedIn ne sont PAS demandés à l'IA : le code les lit sur la page, à côté du nom (même fiche, avant le nom suivant).
    Ils sont gardés tels quels, étiquetés : email « nominatif » ou « générique ou fonction », téléphone « fixe » ou « mobile ». Seules les adresses factices sont refusées.
  - WhatsApp, Facebook et autres réseaux d'une PERSONNE sont gardés quand ils sont publiés, avec leur source et leur date. Les réseaux de l'ÉTABLISSEMENT (LinkedIn, Instagram, Facebook, YouTube, X, TikTok)
    sont lus sur son site officiel, adresses seulement.

Résultat : un Excel de TRAVAIL INTERNE sous donnees/exports (noms de personnes : ne jamais le commiter ni le partager) et un résumé à l'écran qui ne contient que des
TOTAUX (aucun nom). Le texte des extraits est envoyé aux fournisseurs d'IA du projet (Groq, Kaisens, Claude) : à faire entrer dans la vérification juridique.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from string import Template
from urllib.parse import quote_plus, urljoin, urlparse

import pandas as pd
import phonenumbers
from bs4 import BeautifulSoup
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from pydantic import BaseModel

from config import CONFIG, RACINE
from outils import contacts_site, controles, llm, numeros, recherche_web, referentiel
from outils.completer_web import _LIEN_REFUSE, _RESEAUX

GRAINE, PAUSE_S, PAGES_MAX = 2026, 1.0, 5            # accueil + 4 pages au plus
EXTRAIT_AUTOUR, EXTRAIT_MAX = 250, 6000               # caractères autour d'un mot de fonction ; total envoyé à l'IA par page
CONTACT_APRES, PREUVE_AVANT, PREUVE_APRES = 300, 250, 300      # les coordonnées sont lues APRÈS le nom, jamais avant (sinon on prendrait celles de la fiche précédente)
PAGES_RUBRIQUES = 3                                  # rien trouvé : jusqu'à 3 rubriques du menu (« Établissement », « La vie au collège »...)
PAGES_IA = 3                                         # pages choisies par l'IA à partir des libellés du menu (dernier recours)
PAGES_PROFONDEUR, SCORE_PROFONDEUR = 3, 4        # aucun décideur trouvé : jusqu'à 3 pages de plus, prises dans les pages déjà lues, seulement les liens bien notés
PANNES_PASSAGERES = ("délai dépassé", "erreur réseau", "erreur du serveur")
PARTAGE_MIN = 3                                       # même numéro ou même adresse sur 3 personnes d'une page : c'est un standard, pas une personne
SECONDAIRE = list(CONFIG["perimetre"]["secondaire"]["types"])
SUPERIEUR = list(CONFIG["perimetre"]["superieur"]["types"])

_ACCENTS = {a: b for a, b in zip("àâäáãåçéèêëíìîïñóòôöõúùûüýÿœæ’‘´`", "aaaaaaceeeeiiiinooooouuuuyyoa''''")}


def _n(texte: str) -> str:
    """Minuscules sans accents, de la MÊME longueur que le texte (les positions restent valables)."""
    return (texte or "").lower().translate(str.maketrans(_ACCENTS))


# ---------------------------------------------------------------------------
# Fonctions cibles
# ---------------------------------------------------------------------------
CATEGORIES = ["Direction", "Adjoint(e)", "CPE", "Vie scolaire / vie étudiante", "Référent harcèlement / égalité", "RH (supérieur)"]
_REFERENT = re.compile(r"referent(?:e)?s?\b.*(?:harcelement|phare|egalite|3018|violence)|(?:harcelement|phare|3018).*referent|\bphare\b|charge(?:e)? de mission.*egalite")
_CPE = re.compile(r"\bcpe\b|conseill(?:er|ere)s? principa(?:l|ux|le|les)? d.?education")
_ADJOINT_NON = re.compile(r"adjoint(?:e)? (?:d.?education|administratif|technique|gestionnaire|de gestion)")
_ADJOINT = re.compile(r"adjoint")
_VIE = re.compile(r"(?:direct(?:eur|rice)|responsable|vice[- ]president(?:e)?|\bvp\b|charge(?:e)?|chef|coordinat(?:eur|rice)).{0,30}vie (?:scolaire|etudiante)|vie (?:scolaire|etudiante).{0,20}(?:direct(?:eur|rice)|responsable)")
_RH = re.compile(r"\bdrh\b|direct(?:eur|rice) des ressources humaines|responsable.*ressources humaines|\bcsrh\b")
_DIRECTION = re.compile(r"^(?:proviseur(?:e)?|principal(?:e)?|chef d.?etablissement|chef de l.?etablissement|direct(?:eur|rice)|president(?:e)?|doyen(?:ne)?)"
                        r"(?: (?:general(?:e)?|de l.?etablissement|de l.?universite|de l.?institut|de l.?ecole(?: .+)?|du lycee(?: .+)?|du college(?: .+)?|du campus(?: .+)?|"
                        r"de campus(?: .+)?|de la faculte(?: .+)?|de l.?iut(?: .+)?))?$")
_EXCLUSIONS = re.compile(r"enseignant|professeur|\bprof\b|eleve|(?<!vie )etudiant|surveillant|assistant(?:e)? d.?education|\baed\b|aesh|secretaire|gestionnaire|intendant|infirmi|psycholog|"
                         r"documentaliste|\bagent\b|stagiaire|doctorant|chercheur|maitre de conferences|parent|association|journaliste|communication")
_PREUVE = {"Direction": r"proviseur|principal|direct(?:eur|rice)|chef d.?etablissement|president|doyen", "Adjoint(e)": r"adjoint",
           "CPE": r"\bcpe\b|conseill\w* principa\w* d.?education", "Vie scolaire / vie étudiante": r"vie scolaire|vie etudiante",
           "Référent harcèlement / égalité": r"referent|\bphare\b|harcelement|3018|egalite", "RH (supérieur)": r"\bdrh\b|ressources humaines|\bcsrh\b"}
_MOTS = re.compile(r"proviseur|(?<!menu )(?<!page )(?<!contenu )(?<!batiment )(?<!entree )(?<!acces )(?<!site )(?<!objectif )(?<!bureau )principal(?:e)?\b|"
                   r"direct(?:eur|rice)(?! de la publication)|chef d.?etablissement|adjoint|\bcpe\b|conseill\w* principa\w* d.?education|vie scolaire|vie etudiante|referent|\bphare\b")
_MOTS_SUP = re.compile(_MOTS.pattern + r"|president|doyen|\bdrh\b|ressources humaines|\bcsrh\b")


_CIVILITE_NOM = re.compile(r"(?:\b(?:Mme|Mlle|Madame|Monsieur|Mr|Dr|Pr)\b\.?|\bM\.)\s+[A-ZÀ-Ý][\wÀ-ÿ'’\-]+")


def signe_de_personne(texte: str) -> bool:
    """Le texte écrit une civilité suivie d'un nom (« Mme Dubois », « M. Martin ») : une personne y est probablement nommée."""
    return bool(_CIVILITE_NOM.search(texte))


def classer_fonction(fonction: str, superieur: bool = False) -> str | None:
    """Catégorie de décideur d'une fonction écrite sur le site, ou None (enseignant, élève, secrétaire, hors liste...)."""
    f = re.sub(r"\s+", " ", _n(fonction)).strip()
    f = re.sub(r"^(?:le |la |l')", "", f)
    if not f:
        return None
    if _REFERENT.search(f):
        return "Référent harcèlement / égalité"
    if _EXCLUSIONS.search(f) or _ADJOINT_NON.search(f):
        return None
    if _CPE.search(f):
        return "CPE"
    if _ADJOINT.search(f):
        return "Adjoint(e)"
    if _VIE.search(f):
        return "Vie scolaire / vie étudiante"
    if _RH.search(f):
        return "RH (supérieur)" if superieur else None
    if _DIRECTION.match(f):
        return "Direction" if superieur or not re.match(r"(?:president|doyen)", f) else None
    return None


# ---------------------------------------------------------------------------
# Choix des établissements du pilote (lecture seule)
# ---------------------------------------------------------------------------
def _repartir(docs: list[dict], n: int, graine: int) -> list[dict]:
    """n établissements, plusieurs départements d'abord ; même graine = même tirage."""
    docs = sorted(docs, key=lambda d: str(d["_id"]))
    random.Random(graine).shuffle(docs)
    pris, departements = [], set()
    for d in docs:
        if len(pris) < n and d.get("departement") not in departements:
            pris.append(d)
            departements.add(d.get("departement"))
    for d in docs:
        if len(pris) < n and d not in pris:
            pris.append(d)
    return pris


def choisir(col=None, secondaire: int = 10, superieur: int = 10, graine: int = GRAINE, uai: list[str] | None = None) -> list[dict]:
    """Chauds avec un site web : `secondaire` collèges ou lycées + `superieur` établissements du supérieur (ou les UAI demandés). Ne fait que lire."""
    col = col if col is not None else referentiel.collection()
    filtre: dict = {"classification.statut": "chaud", "site_web": {"$nin": ["", None]}}
    if uai:
        filtre["_id"] = {"$in": list(uai)}
    docs = list(col.find(filtre, {"uai": 1, "nom": 1, "ville": 1, "departement": 1, "type": 1, "site_web": 1, "telephone": 1}))
    if uai:
        return sorted(docs, key=lambda d: str(d["_id"]))
    return _repartir([d for d in docs if d.get("type") in SECONDAIRE], secondaire, graine) + _repartir([d for d in docs if d.get("type") in SUPERIEUR], superieur, graine)


# ---------------------------------------------------------------------------
# Lecture des pages
# ---------------------------------------------------------------------------
_MOTS_LIENS = [("direction", 5), ("equipe", 5), ("organigramme", 5), ("vie-scolaire", 4), ("vie scolaire", 4), ("viescolaire", 4), ("vie-etudiante", 4), ("vie etudiante", 4),
               ("cpe", 4), ("referent", 4), ("phare", 4), ("mot du principal", 5), ("mot de la principale", 5), ("mot du proviseur", 5), ("mot de la proviseure", 5), ("mot du directeur", 5), ("mot de la directrice", 5), ("mot du chef", 5), ("mot du president", 5), ("mot de la presidente", 5), ("annuaire", 3), ("gouvernance", 3), ("administration", 3), ("harcelement", 2), ("qui sommes", 3), ("staff", 3),
               ("team", 3), ("presentation", 2), ("personnel", 2), ("contact", 2), ("mentions", 1)]
_FICHIERS = (".pdf", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".zip", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".mp4", ".mp3")


def _hote(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


def _meme_site(hote: str, url: str) -> bool:
    h = _hote(url)
    return bool(h) and (h == hote or h.endswith("." + hote) or hote.endswith("." + h))


def _liens_du_site(base: str, html: str, deja: set[str], hote: str):
    """(adresse, chemin, texte du lien) des liens du MÊME site. Pas de fichier, de mailto, de téléphone, ni de lien externe."""
    for a in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        href = a["href"].strip()
        if href.lower().startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        lien = urljoin(base, href).split("#")[0]
        chemin = urlparse(lien).path.lower()
        if lien in deja or not lien.startswith(("http://", "https://")) or not _meme_site(hote, lien) or chemin.endswith(_FICHIERS):
            continue
        yield lien, chemin, a.get_text(" ", strip=True)


def _scores_liens(base: str, html: str, deja: set[str], hote: str) -> dict[str, tuple[int, str]]:
    """{adresse : (score, texte du lien)} des liens qui ressemblent à une page d'équipe, de direction ou de vie scolaire."""
    trouves: dict[str, tuple[int, str]] = {}
    for lien, chemin, texte_lien in _liens_du_site(base, html, deja, hote):
        cible = _n(chemin + " " + texte_lien).replace("_", "-")
        score = sum(p for m, p in _MOTS_LIENS if m in cible)
        if score and score > trouves.get(lien, (0, ""))[0]:
            trouves[lien] = (score, texte_lien)
    return trouves


# Rubriques du menu qui ne disent pas « équipe » ni « direction » mais où se trouvent les pages de l'équipe et de la vie scolaire (« Établissement », « La vie au collège »...).
# Elles ne sont suivies que si rien n'a été trouvé, et leurs propres liens sont ensuite notés comme les autres.
_RUBRIQUES = ["etablissement", "fonctionnement", "organisation", "vie de l'etablissement", "le college", "le lycee", "vie au college", "vie du college", "vie au lycee", "vie du lycee", "presentation", "a propos", "scolarite", "infos pratiques"]


def _rubriques(base: str, html: str, deja: set[str], hote: str) -> dict[str, tuple[int, str]]:
    """{adresse : (priorité, texte du lien)} des rubriques du menu, la plus générale d'abord. Un lien déjà bien noté n'est pas une rubrique."""
    trouves: dict[str, tuple[int, str]] = {}
    for lien, chemin, texte_lien in _liens_du_site(base, html, deja, hote):
        cible = _n(chemin + " " + texte_lien).replace("_", "-")
        priorite = next((len(_RUBRIQUES) - k for k, m in enumerate(_RUBRIQUES) if m in cible), 0)
        if priorite and sum(p for m, p in _MOTS_LIENS if m in cible) < SCORE_PROFONDEUR and priorite > trouves.get(lien, (0, ""))[0]:
            trouves[lien] = (priorite, texte_lien)
    return trouves


def _classer(scores: dict[str, tuple[int, str]]) -> list[str]:
    return [l for l, _ in sorted(scores.items(), key=lambda x: (-x[1][0], len(x[0])))]


def liens_utiles(base: str, html: str, deja: set[str], hote: str) -> list[str]:
    """Liens du MÊME site qui ressemblent à une page d'équipe ou de direction, les mieux placés d'abord."""
    return _classer(_scores_liens(base, html, deja, hote))


def texte_balise(html: str) -> str:
    """Texte de la page, avec en ligne les adresses mailto:, tel:, LinkedIn de personne, WhatsApp et réseaux (Facebook, Instagram, X, TikTok, YouTube), pour les retrouver à côté du nom."""
    soupe = BeautifulSoup(html, "html.parser")
    for t in soupe(["script", "style", "noscript"]):
        t.decompose()
    for a in soupe.find_all("a", href=True):
        h = a["href"].strip()
        if h.lower().startswith("mailto:"):
            a.append(f" [[email:{h[7:].split('?')[0]}]] ")
        elif h.lower().startswith("tel:"):
            a.append(f" [[tel:{h[4:]}]] ")
        elif re.search(r"linkedin\.com/in/", h, re.I):
            a.append(f" [[linkedin:{h.split('?')[0]}]] ")
        elif re.search(r"wa\.me/|whatsapp\.com/send|whatsapp://send", h, re.I):
            a.append(f" [[whatsapp:{h}]] ")
        elif _reseau_personne(h):
            texte_lien = " ".join(x for x in [a.get_text(" ", strip=True), a.get("aria-label"), a.get("title"), *[i.get("alt") for i in a.find_all("img")]] if x)
            a.append(f" [[reseau:{_reseau_personne(h)[1]}|{re.sub(r'[\[\]|]', ' ', texte_lien)[:80].strip()}]] ")
    return soupe.get_text("\n", strip=True)


def extraits(texte: str, superieur: bool = False) -> str:
    """Seulement les passages autour des mots de fonction (minimisation : le reste de la page n'est pas envoyé à l'IA). « Président » et les RH : supérieur seulement."""
    fenetres: list[list[int]] = []
    for m in (_MOTS_SUP if superieur else _MOTS).finditer(_n(texte)):
        a, b = max(0, m.start() - EXTRAIT_AUTOUR), min(len(texte), m.end() + EXTRAIT_AUTOUR)
        if fenetres and a <= fenetres[-1][1]:
            fenetres[-1][1] = max(fenetres[-1][1], b)
        else:
            fenetres.append([a, b])
    return "\n…\n".join(texte[a:b] for a, b in fenetres)[:EXTRAIT_MAX]


RESEAUX_ETAB = {"LinkedIn": ("linkedin.com",), "Instagram": ("instagram.com",), "Facebook": ("facebook.com",), "YouTube": ("youtube.com",), "X": ("x.com", "twitter.com"),
                "TikTok": ("tiktok.com",)}
_REFUS_RESEAU = ("/sharer", "share", "/intent/", "/dialog", "/plugins", "/embed", "/tr?")        # partage et plugins : jamais le réseau de quelqu'un
_WHATSAPP = re.compile(r"(?:wa\.me/|[?&]phone=)\+?(\d{6,15})", re.I)
FOOTER_COMMUN = "lien de l'établissement (accueil ou pied de page)"


def _aujourdhui() -> str:
    return datetime.now().strftime("%Y-%m-%d")


M_ANCIENNE = "source de plus de 18 mois"
_ANNEE_DANS_URL = re.compile(r"/((?:19|20)\d{2})/(?:0?[1-9]|1[0-2])(?:/|$)")


def _annee_courante() -> int:
    return datetime.now().year


def annee_source(date_source=None, url: str = "") -> int | None:
    """Année de la page qui nomme la personne : la date lue par la recherche (« 13 mars 2020 », « 2026-03-02 », « 2025 »...), sinon le motif /AAAA/MM/ de l'adresse ; None si elle est inconnue."""
    annees = [int(x) for x in re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", str(date_source or ""))]
    if annees:
        return max(annees)
    m = _ANNEE_DANS_URL.search(url or "")
    return int(m.group(1)) if m else None


def source_ancienne(annee: int | None) -> bool:
    """Une source de l'année précédente est gardée ; une source plus ancienne (2024 ou avant en 2026) est rejetée : le principal a pu changer."""
    return annee is not None and annee < _annee_courante() - 1


_RESERVES = {
    "Instagram": {"p", "reel", "reels", "stories", "tv", "explore", "accounts", "direct", "about", "legal", "developer", "web", "challenge", "directory", "oauth", "privacy", "share", "popular"},
    "Facebook": {"sharer", "sharer.php", "share", "share.php", "dialog", "plugins", "tr", "watch", "groups", "events", "photo", "photo.php", "photos", "permalink.php", "story.php", "login", "login.php",
                 "policies", "help", "hashtag", "marketplace", "gaming", "reel", "reels", "videos", "video", "stories", "public", "l.php", "ads", "business", "about", "settings", "recover",
                 "r.php", "pg", "post", "posts", "notes"},
    "X": {"share", "intent", "home", "i", "hashtag", "search", "explore", "notifications", "messages", "settings", "login", "signup", "compose", "tos", "privacy", "status", "about", "download",
          "jobs", "widgets.js"},
}
_LINKEDIN_ETAB_PROFIL = re.compile(r"^https?://(?:[a-z]{2,3}\.)?linkedin\.com/(?:school|company)/[\w\-%]+/?$", re.I)


def profil_reseau(href: str, etablissement: bool = False) -> tuple[str, str] | None:
    """(réseau, adresse du PROFIL) ; None si l'adresse n'est pas un profil : publication (Instagram /reel et /p/, Facebook /posts, X /status), vidéo (YouTube /watch, /shorts), partage, plugin
    ou simple page d'accueil du réseau. L'adresse est contrôlée AVANT d'en retirer les paramètres : youtube.com/watch?v=... n'est jamais accepté sous la forme « /watch ».
    LinkedIn n'est accepté que pour un ÉTABLISSEMENT (/school/ ou /company/) : le LinkedIn d'une personne ne se déduit jamais d'un lien."""
    h = (href or "").strip()
    if not h.lower().startswith("http") or any(m in h.lower() for m in _REFUS_RESEAU):
        return None
    analyse = urlparse(h)
    hote = analyse.netloc.lower()
    segments = [x for x in analyse.path.split("/") if x]
    premier = segments[0].lower() if segments else ""
    base = f"{analyse.scheme}://{analyse.netloc}"
    for nom, domaines in RESEAUX_ETAB.items():
        if not any(hote.removeprefix("www.") == x or hote.endswith("." + x) for x in domaines):
            continue
        adresse = f"{base}{analyse.path}".rstrip("/")
        if nom == "LinkedIn":
            return (nom, adresse) if etablissement and _LINKEDIN_ETAB_PROFIL.match(adresse) else None
        if nom == "Facebook" and analyse.path.lower().endswith("profile.php"):
            identifiant = re.search(r"(?:^|&)id=(\d+)", analyse.query)         # un profil Facebook sans nom d'utilisateur ne tient que par son identifiant
            return (nom, f"{adresse}?id={identifiant.group(1)}") if identifiant else None
        if nom == "Instagram":
            profil = len(segments) == 1 and premier not in _RESERVES[nom] and bool(re.fullmatch(r"[A-Za-z0-9._]{1,30}", segments[0]))
        elif nom == "Facebook":
            profil = (len(segments) == 1 and premier not in _RESERVES[nom]) or (len(segments) == 3 and premier in ("people", "pages"))
        elif nom == "X":
            profil = len(segments) == 1 and premier not in _RESERVES[nom] and bool(re.fullmatch(r"[A-Za-z0-9_]{1,15}", segments[0]))
        elif nom == "TikTok":
            profil = len(segments) == 1 and segments[0].startswith("@") and len(segments[0]) > 1
        else:                                                                    # YouTube : /@nom, /channel/…, /c/…, /user/…
            profil = (len(segments) == 1 and segments[0].startswith("@") and len(segments[0]) > 1) or (len(segments) == 2 and premier in ("channel", "c", "user"))
        return (nom, adresse) if profil else None
    return None


def _reseau_personne(href: str) -> tuple[str, str] | None:
    """(réseau, adresse du profil) pour un lien Facebook, Instagram, X, TikTok ou YouTube ; None pour LinkedIn, une publication, une vidéo, un partage ou un plugin."""
    return profil_reseau(href)


def _compact(texte: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _n(texte))


M_SANS_NOM = "réseau sans lien avec le nom"


def _porte_le_nom(adresse: str, texte_lien: str, c: dict) -> bool:
    """Le réseau n'est celui de la personne que si son nom (3 lettres au moins) ou son prénom (4 lettres au moins) figure dans l'adresse ou dans le texte du lien, sans tenir compte des accents ni des majuscules."""
    cible = _compact(urlparse(adresse).path + " " + (texte_lien or ""))
    nom, prenom = _compact(c.get("nom") or ""), _compact(c.get("prenom") or "")
    return (len(nom) >= 3 and nom in cible) or (len(prenom) >= 4 and prenom in cible)


def _cle_lien(url: str) -> str:
    """Clé de comparaison de deux liens (sans http, sans www, sans barre finale)."""
    a = urlparse((url or "").strip().lower())
    return (a.netloc.removeprefix("www.") + a.path).rstrip("/") + (("?" + a.query) if a.path.endswith("profile.php") else "")


def whatsapp_normalise(lien: str) -> str | None:
    """Numéro international écrit « +33 6 12 34 56 78 » depuis un lien wa.me/33612345678 ou api.whatsapp.com/send?phone=33612345678 (sans le signe +) ; None si le lien ne contient pas de numéro."""
    m = _WHATSAPP.search(lien or "")
    if not m:
        return None
    chiffres = m.group(1)
    if chiffres.startswith("0") and len(chiffres) == 10:                         # numéro écrit à la française, sans indicatif
        chiffres = "33" + chiffres[1:]
    try:
        return phonenumbers.format_number(phonenumbers.parse("+" + chiffres), phonenumbers.PhoneNumberFormat.INTERNATIONAL)
    except phonenumbers.NumberParseException:
        return None


def liens_personne(html: str) -> set[str]:
    """Clés des liens WhatsApp et réseaux d'une page (pour repérer ceux qui figurent sur toutes les pages : pied de page, icônes de l'établissement)."""
    cles: set[str] = set()
    for a in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        h = a["href"].strip()
        if re.search(r"wa\.me/|whatsapp\.com/send|whatsapp://send", h, re.I):
            numero = whatsapp_normalise(h)
            if numero:
                cles.add("wa:" + numero)
        elif _reseau_personne(h):
            cles.add(_cle_lien(_reseau_personne(h)[1]))
    return cles


def reseaux_etablissement(pages: list[tuple[str, str]]) -> dict[str, str]:
    """Pages officielles de l'ÉTABLISSEMENT lues sur son site (adresses de PROFILS seulement : jamais une publication, un reel, une vidéo, un partage ni le profil d'une personne)."""
    trouves: dict[str, str] = {}
    for _, html in pages:
        for a in BeautifulSoup(html, "html.parser").find_all("a", href=True):
            h = a["href"].strip()
            if any(m in h.lower() for m in _LIEN_REFUSE):
                continue
            info = profil_reseau(h, etablissement=True)
            if info and info[0] not in trouves:
                trouves[info[0]] = info[1]
    return trouves


# ---------------------------------------------------------------------------
# IA : propose, ne décide pas
# ---------------------------------------------------------------------------
class PersonneTrouvee(BaseModel):
    civilite: str | None = None
    nom: str
    prenom: str | None = None
    fonction: str


class Decideurs(BaseModel):
    personnes: list[PersonneTrouvee] = []


class ChoixPages(BaseModel):
    choix: list[int] = []


def choisir_pages_ia(textes: list[str], superieur: bool) -> list[int]:
    """Aide de l'IA quand les mots-clés ne suffisent pas : parmi les LIBELLÉS du menu (« Fonctionnement », « Le mot du Principal »...), les numéros des pages qui nomment probablement la direction,
    les adjoints, le CPE ou la vie scolaire. Aucun nom de personne n'est envoyé, seulement des libellés de menu. Le code ne garde que des numéros qui existent."""
    systeme = (RACINE / "prompts" / "choix_pages_decideurs.md").read_text(encoding="utf-8")
    liste = "\n".join(f"{i}. {t[:80]}" for i, t in enumerate(textes))
    reponse = llm.appeler_llm("extraction", [{"role": "user", "content": liste}], systeme=systeme, schema=ChoixPages)
    if reponse.donnees is None:
        raise llm.EchecLLM("réponse de l'IA non conforme")
    return list(dict.fromkeys(i for i in reponse.donnees.choix if 0 <= i < len(textes)))[:PAGES_IA]


def complet(trouvees: list[dict], superieur: bool) -> bool:
    """On s'arrête quand on a la direction ET quelqu'un de la vie scolaire (CPE, vie étudiante) ou un référent : sinon on cherche plus loin, dans la limite du nombre de pages."""
    categories = {p["fonction"] for p in trouvees}
    return "Direction" in categories and bool(categories & {"CPE", "Vie scolaire / vie étudiante", "Référent harcèlement / égalité"})


def extraire_ia(texte_extraits: str, superieur: bool, fournisseurs: list[str] | None = None) -> list[dict]:
    fonctions = "direction (proviseur, principal, directeur, président), adjoints, CPE, directeur de la vie scolaire, référent harcèlement (pHARe), " + \
        ("référent égalité, VP vie étudiante, responsable CSRH, DRH de campus" if superieur else "responsable de la vie scolaire")
    systeme = Template((RACINE / "prompts" / "extraction_decideurs.md").read_text(encoding="utf-8")).substitute(fonctions=fonctions)
    reponse = llm.appeler_llm("extraction", [{"role": "user", "content": texte_extraits}], systeme=systeme, schema=Decideurs, fournisseurs=fournisseurs)
    if reponse.donnees is None:                                            # réponse qui ne respecte pas le schéma : une panne, pas « personne trouvée »
        raise llm.EchecLLM("réponse de l'IA non conforme")
    return [p.model_dump() for p in reponse.donnees.personnes]


# ---------------------------------------------------------------------------
# Vérification par le code
# ---------------------------------------------------------------------------
def _jetons(texte: str) -> list[str]:
    jetons = [j for j in re.split(r"[^a-z0-9]+", _n(texte)) if j]
    return [j for j in jetons if len(j) >= 3] or jetons


def _mot(texte_n: str, jeton: str, debut: int = 0, fin: int | None = None):
    return re.compile(rf"(?<![a-z0-9]){re.escape(jeton)}(?![a-z0-9])").search(texte_n, debut, len(texte_n) if fin is None else fin)


def localiser(texte_n: str, nom: str, prenom: str | None) -> tuple[int, int] | None:
    """Position (début, fin) du nom dans la page : tous les mots du nom (et du prénom) à moins de 60 caractères. None si le nom n'est pas écrit tel quel."""
    jetons = _jetons(nom) + (_jetons(prenom) if prenom else [])
    if not jetons or not _jetons(nom):
        return None
    for m in re.finditer(rf"(?<![a-z0-9]){re.escape(_jetons(nom)[0])}(?![a-z0-9])", texte_n):
        a, b = max(0, m.start() - 60), min(len(texte_n), m.end() + 60)
        trouves = [_mot(texte_n, j, a, b) for j in jetons]
        if all(trouves):
            return min(t.start() for t in trouves), max(t.end() for t in trouves)
    return None


_PERSO_PLUS = ("orange.fr", "free.fr", "sfr.fr", "wanadoo.", "laposte.net", "neuf.fr", "bbox.fr", "aol.", "msn.", "gmx.", "yandex.", "proton.me", "pm.me")
_EMAIL = re.compile(r"[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+")
_TEL = re.compile(r"(?<![\d+])(?:(?:\+|00)33[\s.\-]?|0)[1-9](?:[\s.\-]?\d{2}){4}(?!\d)")
_LINKEDIN = re.compile(r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/[\w\-%]+", re.I)


def email_publie(adresse: str, hote: str) -> tuple[str, str] | None:
    """(adresse, type) si l'adresse publiée est gardée, sinon None. Seuls les adresses factices et le bruit de page sont refusés : une messagerie grand public (gmail, orange...) est gardée."""
    e = adresse.strip().strip(".").lower()
    if not _EMAIL.fullmatch(e):
        return None
    local, _, domaine = e.partition("@")
    if (re.search(r"\.(png|jpe?g|gif|svg|webp)$", e) or domaine in ("example.com", "domain.com", "sentry.io") or "wixpress" in domaine
            or controles._factice(domaine) or local in getattr(controles, "_LOCAUX_FACTICES", ()) or re.fullmatch(r"(.)\1{3,}", local) or local.isdigit()):
        return None
    if any(p in domaine for p in contacts_site._PERSO) or any(p in domaine for p in _PERSO_PLUS):
        return e, "messagerie grand public"
    return e, ("générique ou fonction" if contacts_site._nature(e, hote) == "retenu" else "nominatif ou individuel")


def telephone_publie(brut: str) -> tuple[str, str] | None:
    """(numéro international, « fixe » ou « mobile ») si le numéro est valide pour la France."""
    numero, motif = numeros.normaliser(brut, "FR")
    if motif or not numero:
        return None
    genre = phonenumbers.number_type(phonenumbers.parse(numero))
    return numero, "mobile" if genre == phonenumbers.PhoneNumberType.MOBILE else "fixe" if genre == phonenumbers.PhoneNumberType.FIXED_LINE else "autre"


MOTIF_PARTAGE = "partagé par plusieurs personnes de la page (standard ou boîte commune)"


def telephone_refuse(brut: str) -> tuple[str, str] | None:
    """(numéro tel qu'écrit, motif) pour un numéro qui ressemble à un numéro français mais que les contrôles refusent (invalide, chiffres répétés, suite…)."""
    numero, motif = numeros.normaliser(brut, "FR")
    return (re.sub(r"\s+", " ", brut.strip()), motif) if motif else None


def valider_page(url: str, texte: str, candidats: list[dict], superieur: bool, hote: str, rejets: Counter | None = None, communs: set[str] | None = None) -> list[dict]:
    """Personnes de la page, vérifiées par le code, avec les contacts publiés à côté de leur nom (chacun avec l'adresse de la page et la date de lecture). Tout ce que l'IA a inventé ou mal classé
    est rejeté et COMPTÉ dans `rejets` (nom absent de la page, fonction hors liste, fonction écrite loin du nom) : des totaux, jamais des noms.
    `communs` : clés des liens de l'établissement (réseaux de l'accueil, liens présents sur toutes les pages) : jamais attribués à une personne."""
    rejets = Counter() if rejets is None else rejets
    communs = communs or set()
    date = _aujourdhui()
    if not _meme_site(hote, url):
        rejets["page hors du site"] += len(candidats)
        return []
    annee = annee_source(None, url)
    if source_ancienne(annee):
        rejets[M_ANCIENNE] += len(candidats)
        return []
    texte_n = _n(texte)
    localisees = []
    for c in candidats:                                                   # toutes les personnes proposées (même rejetées) servent de bornes entre deux fiches
        position = localiser(texte_n, c.get("nom", ""), c.get("prenom"))
        if position:
            localisees.append((position, c))
        else:
            rejets["nom absent de la page"] += 1
    localisees.sort(key=lambda x: x[0][0])
    personnes = []
    for i, ((debut, fin), c) in enumerate(localisees):
        categorie = classer_fonction(c.get("fonction", ""), superieur)
        if not categorie:
            rejets["fonction hors liste (enseignant, administratif...)"] += 1
            continue
        if not re.search(_PREUVE[categorie], texte_n[max(0, debut - PREUVE_AVANT):fin + PREUVE_APRES]):
            rejets["fonction non écrite près du nom"] += 1
            continue
        borne = localisees[i + 1][0][0] if i + 1 < len(localisees) else len(texte)
        zone = texte[debut:min(borne, fin + CONTACT_APRES)]
        emails, telephones, whatsapp, reseaux, ecartes, vus = [], [], [], [], [], set()
        for brut in _EMAIL.findall(zone):
            e = email_publie(brut, hote)
            if e and e[0] not in vus:
                vus.add(e[0])
                emails.append({"adresse": e[0], "type": e[1], "source": url, "date": date})
        vus = set()
        for brut in _TEL.findall(zone) + re.findall(r"\[\[tel:([^\]]+)\]\]", zone):
            brut = brut.replace("tel:", "")
            t = telephone_publie(brut)
            if t and t[0] not in vus:
                vus.add(t[0])
                telephones.append({"numero": t[0], "type": t[1], "source": url, "date": date})
            elif not t:                                                              # numéro refusé (invalide, chiffres répétés…) : gardé À PART, avec son motif
                refus = telephone_refuse(brut)
                if refus and refus[0] not in vus:
                    vus.add(refus[0])
                    ecartes.append({"type": "téléphone", "valeur": refus[0], "motif": refus[1]})
        vus = set()
        for brut in re.findall(r"\[\[whatsapp:([^\]]+)\]\]", zone):                  # lien wa.me/33612345678 : mis en « +33 6 12 34 56 78 » AVANT la validation
            numero = whatsapp_normalise(brut)
            if not numero or numero in vus:
                continue
            vus.add(numero)
            if "wa:" + numero in communs:
                rejets[FOOTER_COMMUN] += 1
                continue
            t = telephone_publie(numero)
            if t:
                whatsapp.append({"numero": t[0], "source": url, "date": date})
            else:
                refus = telephone_refuse(numero)
                if refus:
                    ecartes.append({"type": "WhatsApp", "valeur": refus[0], "motif": refus[1]})
        vus = set()
        for brut, texte_lien in re.findall(r"\[\[reseau:([^\]|]+)(?:\|([^\]]*))?\]\]", zone):
            info = _reseau_personne(brut)
            if not info or _cle_lien(info[1]) in vus:
                continue
            vus.add(_cle_lien(info[1]))
            if _cle_lien(info[1]) in communs:                                         # icône de l'établissement (accueil, pied de page) : jamais attribuée à la dernière personne de la page
                rejets[FOOTER_COMMUN] += 1
                continue
            if not _porte_le_nom(info[1], texte_lien, c):                             # un réseau écrit à côté d'un nom n'est pas forcément le sien (partenaire, compte d'élève, publication partagée)
                rejets[M_SANS_NOM] += 1
                ecartes.append({"type": "réseau", "valeur": info[1], "motif": M_SANS_NOM})
                continue
            reseaux.append({"reseau": info[0], "adresse": info[1], "source": url, "date": date})
        linkedin = _LINKEDIN.search(zone)
        personnes.append({"civilite": c.get("civilite") or "", "nom": c["nom"].strip(), "prenom": (c.get("prenom") or "").strip(), "fonction_ecrite": c["fonction"].strip(),
                          "fonction": categorie, "emails": emails, "telephones": telephones, "whatsapp": whatsapp, "reseaux": reseaux, "ecartes": ecartes,
                          "linkedin": linkedin.group(0).split("?")[0] if linkedin else "", "linkedin_source": url if linkedin else "", "linkedin_date": date if linkedin else "", "source": url,
                          "date_source": str(annee) if annee else ""})
    for cle, champ, seuil, genre in (("adresse", "emails", 2, "email"), ("numero", "telephones", PARTAGE_MIN, "téléphone"),
                                     ("numero", "whatsapp", PARTAGE_MIN, "WhatsApp"), ("adresse", "reseaux", PARTAGE_MIN, "réseau")):   # un standard partagé n'est pas à une personne : écarté, mais gardé À PART
        compte = Counter(x[cle] for p in personnes for x in p[champ])
        for p in personnes:
            p["ecartes"] += [{"type": genre, "valeur": x[cle], "motif": MOTIF_PARTAGE} for x in p[champ] if compte[x[cle]] >= seuil]
            p[champ] = [x for x in p[champ] if compte[x[cle]] < seuil]
    return personnes


_LIBELLE_RETIRE = re.compile(r"(?i)\b(?:t[ée]l(?:[ée]phone)?|phone|n°|num[ée]ro(?: de)?)\b\.?")


def _libelle_propre(brut: str) -> str:
    """Mot lu à côté d'un numéro (« Standard », « Scolarité », « Fax »...) ; vide si c'est une phrase, une adresse, un email ou seulement « Tél. »."""
    if _TEL.search(brut):                                                   # une ligne qui contient un autre numéro n'est jamais le libellé de celui-ci
        return ""
    lib = _LIBELLE_RETIRE.sub(" ", re.sub(r"\[\[[^\]]*\]\]", " ", brut))
    lib = re.sub(r"\s+", " ", lib).strip(" :-–—/|•·.,;()[]")
    return "" if (not lib or len(lib) > 60 or re.search(r"\d{4}|@|http", lib)) else lib


def libelle_numero(texte: str, debut: int) -> str:
    """Libellé lu dans la page, juste avant le numéro qui commence à `debut` : le texte qui le précède sur la même ligne (après un éventuel autre numéro), sinon la ligne précédente."""
    lignes = texte[max(0, debut - 140):debut].split("\n")
    courante = lignes[-1]
    autres = list(_TEL.finditer(courante))
    if autres:
        courante = courante[autres[-1].end():]
    return _libelle_propre(courante) or (_libelle_propre(lignes[-2]) if len(lignes) > 1 else "")


def libelle_dans_texte(texte: str, chiffres: str) -> str:
    """Libellé du numéro (ses 9 derniers chiffres) tel qu'il est écrit dans le texte d'une page ; vide s'il n'y est pas ou sans libellé."""
    for m in sorted(list(_TEL.finditer(texte)) + list(re.finditer(r"\[\[tel:([^\]]+)\]\]", texte)), key=lambda x: x.start()):
        if re.sub(r"\D", "", m.group(0))[-9:] == chiffres:
            return libelle_numero(texte, m.start())
    return ""


def telephones_etablissement(pages: list[tuple[str, str]], personnes: list[dict], telephone_base: str = "") -> list[dict]:
    """Numéros de l'ÉTABLISSEMENT lus sur les pages de son site (standard, secrétariat, vie scolaire...), sans ceux des personnes ni les numéros spéciaux (0 800, surtaxés).
    « nouveau » = différent du numéro déjà en base."""
    des_personnes = {re.sub(r"\D", "", t["numero"])[-9:] for p in personnes for t in p["telephones"]}
    connu = re.sub(r"\D", "", telephone_base or "")[-9:]
    vus: dict[str, dict] = {}
    for page_url, html in pages:
        texte = texte_balise(html)
        trouves = sorted(list(_TEL.finditer(texte)) + list(re.finditer(r"\[\[tel:([^\]]+)\]\]", texte)), key=lambda x: x.start())
        for m in trouves:
            t = telephone_publie(m.group(0).replace("[[tel:", "").replace("]]", ""))
            if not t or t[1] == "autre":
                continue
            chiffres = re.sub(r"\D", "", t[0])[-9:]
            if chiffres not in des_personnes and chiffres not in vus:
                vus[chiffres] = {"numero": t[0], "type": t[1], "source": page_url, "date": _aujourdhui(), "origine": "site officiel", "page_relue": "oui", "nouveau": chiffres != connu,
                                 "libelle": libelle_numero(texte, m.start())}
    return list(vus.values())[:10]


# Adresses de FONCTION de l'établissement (vie scolaire, direction, secrétariat) : faites pour qu'on leur écrive, jamais attribuées à une personne. Une adresse partagée par plusieurs personnes d'une page
# (écartée des personnes) en fait partie : c'est une boîte commune de l'établissement, pas une personne. Une adresse nominative (prenom.nom@) ou une messagerie grand public n'en est JAMAIS une.
FONCTIONS_EMAIL = (("Vie scolaire", re.compile(r"vie[-_.]?scolaire|viescolaire|vie[-_.]?etudiant|^cpe\b|[-_.]cpe\b|surveillance|^vs$")),
                   ("Direction", re.compile(r"direction|proviseur|principal|chef|^ce$|^ce\.|^dir$|^dir[-_.]")),
                   ("Secrétariat / accueil", re.compile(r"secretariat|accueil|contact|scolarite|administration|standard|reception|^info")))
_BOITE_CHEF = re.compile(r"^ce\.\d{7}[a-z]$", re.I)
EMAILS_ETAB_MAX = 12


def fonction_email(adresse: str) -> str:
    """La fonction que désigne une adresse générique, d'après ce qui précède le @ (vie-scolaire@ → Vie scolaire)."""
    local = adresse.partition("@")[0].lower()
    for nom, motif in FONCTIONS_EMAIL:
        if motif.search(local):
            return nom
    return "Autre adresse de l'établissement"


def emails_etablissement(pages: list[tuple[str, str]], personnes: list[dict], hote: str, email_base: str = "") -> list[dict]:
    """Adresses génériques ou de fonction lues sur les pages du site (mailto ou texte), plus les adresses écartées des personnes parce que partagées. `nouveau` = différente de l'email déjà en base."""
    des_personnes = {e["adresse"].lower() for p in personnes for e in p["emails"]}
    partages = {x["valeur"].strip().lower(): p.get("source", "") for p in personnes for x in p.get("ecartes", []) if x["type"] == "email" and x["motif"] == MOTIF_PARTAGE}
    connu = (email_base or "").strip().lower()
    vus: dict[str, dict] = {}

    def ajouter(brut: str, source: str) -> None:
        valide = email_publie(brut, hote)
        if not valide or valide[1] != "générique ou fonction" or valide[0] in des_personnes or valide[0] in vus:
            return
        local = valide[0].partition("@")[0]
        vus[valide[0]] = {"adresse": valide[0], "fonction": fonction_email(valide[0]), "type": "boîte du chef d'établissement" if _BOITE_CHEF.match(local) else "adresse de fonction", "source": source,
                          "date": _aujourdhui(), "origine": "site officiel", "page_relue": "oui", "nouveau": valide[0] != connu, "partagee": valide[0] in partages}

    for page_url, html in pages:
        texte = texte_balise(html)
        for brut in re.findall(r"\[\[email:([^\]]+)\]\]", texte) + _EMAIL.findall(texte):
            ajouter(brut, page_url)
    for brut, source in partages.items():
        ajouter(brut, source)
    ordre = [nom for nom, _ in FONCTIONS_EMAIL] + ["Autre adresse de l'établissement"]
    return sorted(vus.values(), key=lambda e: ordre.index(e["fonction"]))[:EMAILS_ETAB_MAX]


def _fusionner(trouvees: list[dict]) -> list[dict]:
    """La même personne vue sur plusieurs pages : une seule ligne, contacts réunis."""
    uniques: dict[tuple, dict] = {}
    for p in trouvees:
        cle = (_n(p["nom"]), _n(p["prenom"]), p["fonction"])
        if cle not in uniques:
            uniques[cle] = dict(p, sources=[p["source"]])
            continue
        u = uniques[cle]
        u["sources"] = list(dict.fromkeys(u["sources"] + [p["source"]]))
        u["emails"] = u["emails"] + [e for e in p["emails"] if e["adresse"] not in {x["adresse"] for x in u["emails"]}]
        u["telephones"] = u["telephones"] + [t for t in p["telephones"] if t["numero"] not in {x["numero"] for x in u["telephones"]}]
        u["ecartes"] = u.get("ecartes", []) + [x for x in p.get("ecartes", []) if (x["type"], x["valeur"]) not in {(y["type"], y["valeur"]) for y in u.get("ecartes", [])}]
        u["whatsapp"] = u.get("whatsapp", []) + [w for w in p.get("whatsapp", []) if w["numero"] not in {x["numero"] for x in u.get("whatsapp", [])}]
        u["reseaux"] = u.get("reseaux", []) + [x for x in p.get("reseaux", []) if x["adresse"] not in {y["adresse"] for y in u.get("reseaux", [])}]
        if not u["linkedin"] and p["linkedin"]:
            u["linkedin"], u["linkedin_source"], u["linkedin_date"] = p["linkedin"], p.get("linkedin_source", ""), p.get("linkedin_date", "")
        if p.get("page_relue") == "oui":
            u["page_relue"] = "oui"
    return list(uniques.values())


# ---------------------------------------------------------------------------
# Un établissement
# ---------------------------------------------------------------------------
def traiter(etab: dict, telecharger=None, extraire=None, pause: float | None = None, choisir=None) -> dict:
    telecharger = telecharger or contacts_site._telecharger
    extraire = extraire or extraire_ia
    choisir = choisir or choisir_pages_ia
    pause = PAUSE_S if pause is None else pause
    url = contacts_site._normaliser(etab.get("site_web", ""))
    hote = _hote(url)
    superieur = etab.get("type") in SUPERIEUR
    r = {"uai": etab.get("uai") or etab["_id"], "nom": etab.get("nom", ""), "ville": etab.get("ville", ""), "departement": etab.get("departement", ""), "type": etab.get("type", ""),
         "site": url, "pages_lues": 0, "pages_avec_fonction": 0, "appels_ia": 0, "echecs_ia": 0, "personnes": [], "reseaux": {}, "motif": "", "echecs_pages": [], "candidats": 0, "rejets": Counter(), "tentatives": 1, "pages_detail": [], "secours": 0, "choix_ia": 0, "telephone_base": etab.get("telephone", "") or "", "telephones_etab": [], "recherche": "", "recherches": 0, "reseaux_origine": {},
         "web_proposees": 0, "rejets_web": Counter(), "reseaux_accueil": {}, "emails_etab": [], "email_base": etab.get("email") or ""}
    if not url:
        r["motif"] = "pas de site web connu"
        return r
    accueil = telecharger(url)
    if accueil is None and any(m in contacts_site.ECHECS.get(url, "") for m in PANNES_PASSAGERES):   # panne passagère : une seconde tentative, pas plus
        time.sleep(pause * 2)
        r["tentatives"] = 2
        accueil = telecharger(url)
    if accueil is None:
        r["motif"] = "site illisible : " + contacts_site.ECHECS.get(url, "page introuvable")
        return r
    pages, deja, trouvees = [(url, accueil)], {url}, []
    scores = _scores_liens(url, accueil, deja, hote)
    r["liens_candidats"] = [(sc, txt, l) for l, (sc, txt) in sorted(scores.items(), key=lambda x: (-x[1][0], len(x[0])))[:12]]
    r["liens_menu"] = [(txt, l) for l, _, txt in list(_liens_du_site(url, accueil, set(), hote))[:60] if l not in scores][:25]

    def lire(liens: list[str]) -> list[tuple[str, str]]:
        lues = []
        for lien in liens:
            if lien in deja:                                              # une page n'est jamais lue deux fois
                continue
            time.sleep(pause)
            deja.add(lien)
            html = telecharger(lien)
            if html is None:
                r["echecs_pages"].append(contacts_site.ECHECS.get(lien, "illisible"))
            else:
                pages.append((lien, html))
                lues.append((lien, html))
        return lues

    r["reseaux_accueil"] = reseaux_etablissement([(url, accueil)])

    def communs() -> set[str]:
        """Liens de l'établissement, jamais attribués à une personne : ses réseaux relevés sur l'accueil, et tout lien présent sur TOUTES les pages lues (pied de page, icônes)."""
        cles = {_cle_lien(a) for a in r["reseaux_accueil"].values()}
        if len(pages) >= 2:
            cles |= set.intersection(*[liens_personne(html) for _, html in pages])
        return cles

    def analyser(liste: list[tuple[str, str]], niveau: int) -> None:
        for page_url, html in liste:
            texte = texte_balise(html)
            morceaux = extraits(texte, superieur)
            detail = {"url": page_url, "niveau": niveau, "caracteres": len(texte), "extrait": len(morceaux), "proposees": 0, "gardees": 0, "secours": False}
            r["pages_detail"].append(detail)
            if not morceaux:                                              # aucune fonction citée : rien n'est envoyé à l'IA
                continue
            r["pages_avec_fonction"] += 1
            try:
                candidats = extraire(morceaux, superieur)
                r["appels_ia"] += 1
            except llm.EchecLLM:
                r["echecs_ia"] += 1
                continue
            if not candidats and signe_de_personne(morceaux):             # « Mme Dubois, CPE » écrit et l'IA gratuite ne trouve rien : second essai avec un modèle plus fort
                detail["secours"] = True
                r["secours"] += 1
                try:
                    candidats = extraire(morceaux, superieur, fournisseurs=["claude"])
                    r["appels_ia"] += 1
                except llm.EchecLLM:
                    r["echecs_ia"] += 1
                    candidats = []
            r["candidats"] += len(candidats)
            detail["proposees"] = len(candidats)
            gardees = valider_page(page_url, texte, candidats, superieur, hote, r["rejets"], communs())
            detail["gardees"] = len(gardees)
            trouvees.extend(gardees)

    premiere = [(url, accueil)] + lire(_classer(scores)[:PAGES_MAX - 1])
    r["reseaux"] = reseaux_etablissement(premiere)
    analyser(premiere, 1)
    if not complet(trouvees, superieur):                                  # direction ET vie scolaire pas encore trouvées : les rubriques du menu (« Fonctionnement », « La vie au collège »...)
        niveau2 = lire(_classer(_rubriques(url, accueil, deja, hote))[:PAGES_RUBRIQUES])
        analyser(niveau2, 2)
        if not complet(trouvees, superieur):                              # toujours pas : les liens « vie scolaire », « équipe », « direction » trouvés dans les pages lues
            profonds: dict[str, tuple[int, str]] = {}
            for page_url, html in premiere + niveau2:
                for lien, (sc, txt) in _scores_liens(page_url, html, deja, hote).items():
                    if sc >= SCORE_PROFONDEUR and sc > profonds.get(lien, (0, ""))[0]:
                        profonds[lien] = (sc, txt)
            analyser(lire(_classer(profonds)[:PAGES_PROFONDEUR]), 3)
            if not complet(trouvees, superieur):                          # dernier recours : l'IA choisit, parmi les libellés du menu, les pages qui nomment la direction ou la vie scolaire
                menu: dict[str, str] = {}
                for page_url, html in pages:
                    for lien, _, txt in _liens_du_site(page_url, html, deja, hote):
                        if txt and lien not in menu:
                            menu[lien] = txt
                propositions = list(menu.items())[:60]
                if propositions:
                    try:
                        numeros_choisis = choisir([t for _, t in propositions], superieur)
                        r["choix_ia"] += 1
                        r["appels_ia"] += 1
                    except llm.EchecLLM:
                        r["echecs_ia"] += 1
                        numeros_choisis = []
                    analyser(lire([propositions[k][0] for k in numeros_choisis if 0 <= k < len(propositions)][:PAGES_IA]), 4)
    r["pages_lues"] = len(pages)
    r["personnes"] = _fusionner(trouvees)
    for personne in r["personnes"]:
        personne.setdefault("origine", "site officiel")
        personne.setdefault("ecartes", [])
        personne.setdefault("page_relue", "oui")
    r["telephones_etab"] = telephones_etablissement(pages, r["personnes"], r["telephone_base"])
    r["emails_etab"] = emails_etablissement(pages, r["personnes"], hote, r["email_base"])
    if not r["personnes"]:
        r["motif"] = ("aucune page ne cite de fonction cible" if not r["pages_avec_fonction"] else "l'IA n'a pas pu lire les pages" if r["echecs_ia"] == r["pages_avec_fonction"]
                      else "fonctions citées mais aucune personne nommée vérifiable")
    return r


# ---------------------------------------------------------------------------
# Recherche web (Claude + recherche web du projet) : quand le site ne donne pas la direction ET la vie scolaire, ou n'est pas lisible
# ---------------------------------------------------------------------------
class ReseauWeb(BaseModel):
    reseau: str
    adresse: str


class PersonneWeb(BaseModel):
    civilite: str | None = None
    nom: str
    prenom: str | None = None
    fonction: str
    email: str | None = None
    telephone: str | None = None
    whatsapp: str | None = None
    linkedin: str | None = None
    reseaux: list[ReseauWeb] = []
    source: str | None = None
    date_source: str | None = None                                           # année ou date lue sur la page qui nomme la personne


class TelephoneWeb(BaseModel):
    numero: str
    source: str | None = None


class EmailWeb(BaseModel):
    adresse: str
    source: str | None = None


class EtablissementWeb(BaseModel):
    linkedin: str | None = None
    instagram: str | None = None
    facebook: str | None = None
    telephones: list[TelephoneWeb] = []
    emails: list[EmailWeb] = []


class ResultatWeb(BaseModel):
    personnes: list[PersonneWeb] = []
    etablissement: EtablissementWeb = EtablissementWeb()


# Une source n'est acceptée que si c'est une page réellement renvoyée par la recherche (anti-invention) : n'importe quel site public est accepté.
_LINKEDIN_PERSONNE = re.compile(r"^https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/[\w\-%]+/?$", re.I)
_LINKEDIN_ETAB = re.compile(r"^https?://(?:[a-z]{2,3}\.)?linkedin\.com/(?:school|company)/[\w\-%]+/?$", re.I)


def source_acceptable(url: str | None, hote: str, trouvees: set[str]) -> bool:
    return bool(url) and bool(recherche_web.sources_valides([url], trouvees))


def _page(url: str, telecharger, cache: dict) -> str | None:
    """Texte de la page (robots.txt respecté), lue une seule fois ; None si elle est illisible depuis ce poste."""
    if url not in cache:
        html = telecharger(url)
        cache[url] = None if html is None else texte_balise(html)
    return cache[url]


def valider_personne_web(p: dict, hote: str, trouvees: set[str], superieur: bool, telecharger, cache: dict, rejets: Counter, communs: set[str] | None = None) -> dict | None:
    """Une personne trouvée par la recherche web n'est gardée que si le CODE la valide : fonction cible, source renvoyée par la recherche (de n'importe quel site public), et si la page est lisible,
    nom et fonction écrits dessus (contacts lus sur la page). Page illisible depuis ce poste : gardée, avec page_relue = « non ». Chaque coordonnée garde l'adresse de sa source et sa date de lecture.
    Les réseaux et le LinkedIn proposés par la recherche ne sont gardés que si l'adresse a été réellement renvoyée par la recherche (une adresse inventée n'est jamais enregistrée)."""
    communs, date = communs or set(), _aujourdhui()
    nom, fonction, source = (p.get("nom") or "").strip(), (p.get("fonction") or "").strip(), (p.get("source") or "").strip()
    categorie = classer_fonction(fonction, superieur)
    if not nom or not categorie:
        rejets["fonction hors liste (enseignant, administratif...)"] += 1
        return None
    if not source_acceptable(source, hote, trouvees):
        rejets["source absente ou non renvoyée par la recherche"] += 1
        return None
    annee = annee_source(p.get("date_source"), source)
    if source_ancienne(annee):                                                # un article de 2020 ne prouve pas qu'une personne est encore en poste en 2026
        rejets[M_ANCIENNE] += 1
        return None
    personne = {"civilite": p.get("civilite") or "", "nom": nom, "prenom": (p.get("prenom") or "").strip(), "fonction_ecrite": fonction, "fonction": categorie,
                "emails": [], "telephones": [], "whatsapp": [], "reseaux": [], "ecartes": [], "linkedin": "", "linkedin_source": "", "linkedin_date": "", "source": source,
                "origine": "recherche web", "page_relue": "non", "date_source": str(p.get("date_source") or "").strip() or (str(annee) if annee else "")}
    texte = _page(source, telecharger, cache)
    if texte is not None:                                                     # page lisible : le code vérifie lui-même, et lit les contacts sur la page
        gardees = valider_page(source, texte, [{"civilite": p.get("civilite"), "nom": nom, "prenom": p.get("prenom"), "fonction": fonction}], superieur, _hote(source), rejets, communs)
        if not gardees:
            return None
        personne.update({k: gardees[0][k] for k in ("emails", "telephones", "whatsapp", "reseaux", "ecartes", "linkedin", "linkedin_source", "linkedin_date")}, page_relue="oui")
    else:                                                                     # page illisible : contacts proposés par la recherche, contrôlés par le code, avec l'adresse de la source renvoyée
        email = email_publie(p.get("email") or "", hote)
        telephone = telephone_publie(p.get("telephone") or "")
        personne["emails"] = [{"adresse": email[0], "type": email[1], "source": source, "date": date}] if email else []
        personne["telephones"] = [{"numero": telephone[0], "type": telephone[1], "source": source, "date": date}] if telephone else []
        refus_tel = telephone_refuse(p.get("telephone") or "") if (p.get("telephone") and not telephone) else None
        personne["ecartes"] = [{"type": "téléphone", "valeur": refus_tel[0], "motif": refus_tel[1]}] if refus_tel else []
        brut_wa = (p.get("whatsapp") or "").strip()
        if brut_wa:
            numero_wa = whatsapp_normalise(brut_wa) or brut_wa
            wa = telephone_publie(numero_wa)
            if wa:
                personne["whatsapp"] = [{"numero": wa[0], "source": source, "date": date}]
            elif telephone_refuse(numero_wa):
                personne["ecartes"].append({"type": "WhatsApp", "valeur": telephone_refuse(numero_wa)[0], "motif": telephone_refuse(numero_wa)[1]})
    for x in p.get("reseaux") or []:                                          # réseaux proposés par la recherche : l'adresse doit avoir été réellement renvoyée par la recherche
        adresse = (x.get("adresse") or "").strip()
        info = _reseau_personne(adresse)
        if not info or not (recherche_web.sources_valides([adresse], trouvees) or recherche_web.sources_valides([info[1]], trouvees)):
            rejets["réseau : adresse invalide, non-profil ou non renvoyée par la recherche"] += 1
        elif _cle_lien(info[1]) in communs:
            rejets[FOOTER_COMMUN] += 1
        elif not _porte_le_nom(info[1], "", {"nom": nom, "prenom": p.get("prenom")}):
            rejets[M_SANS_NOM] += 1
            personne["ecartes"].append({"type": "réseau", "valeur": info[1], "motif": M_SANS_NOM})
        elif _cle_lien(info[1]) not in {_cle_lien(y["adresse"]) for y in personne["reseaux"]}:
            personne["reseaux"].append({"reseau": info[0], "adresse": info[1], "source": adresse, "date": date})
    profil = (p.get("linkedin") or "").strip().split("?")[0]
    if not personne["linkedin"] and _LINKEDIN_PERSONNE.match(profil) and recherche_web.sources_valides([profil], trouvees):
        personne["linkedin"], personne["linkedin_source"], personne["linkedin_date"] = profil.rstrip("/"), profil, date
    return personne


def valider_etablissement_web(e: dict, hote: str, trouvees: set[str], telephone_base: str, deja: set[str], telecharger, cache: dict, rejets: Counter) -> tuple[dict, list[dict]]:
    """Réseaux officiels de l'établissement (page renvoyée par la recherche) et numéros de téléphone : valides, de source officielle, lus sur la page quand elle est lisible."""
    reseaux: dict[str, str] = {}
    for nom, cle in (("LinkedIn", "linkedin"), ("Instagram", "instagram"), ("Facebook", "facebook")):      # adresses de PROFILS seulement, contrôlées AVANT d'en retirer les paramètres
        brut = (e.get(cle) or "").strip()
        info = profil_reseau(brut, etablissement=True) if brut and not any(m in brut.lower() for m in _LIEN_REFUSE) else None
        if info and info[0] == nom and (recherche_web.sources_valides([brut], trouvees) or recherche_web.sources_valides([info[1]], trouvees)):
            reseaux[nom] = info[1]
    connu = re.sub(r"\D", "", telephone_base or "")[-9:]
    telephones = []
    for t in e.get("telephones") or []:
        valide = telephone_publie(t.get("numero") or "")
        if not valide or valide[1] == "autre":
            rejets["numéro invalide ou spécial"] += 1
            continue
        chiffres = re.sub(r"\D", "", valide[0])[-9:]
        if chiffres in deja:
            continue
        source = (t.get("source") or "").strip()
        if not source_acceptable(source, hote, trouvees):
            rejets["numéro : source absente ou non renvoyée par la recherche"] += 1
            continue
        texte = _page(source, telecharger, cache)
        if texte is not None and chiffres not in re.sub(r"\D", "", texte):
            rejets["numéro absent de la page"] += 1
            continue
        deja.add(chiffres)
        telephones.append({"numero": valide[0], "type": valide[1], "source": source, "date": _aujourdhui(), "origine": "recherche web", "nouveau": chiffres != connu,
                           "page_relue": "oui" if texte is not None else "non", "libelle": libelle_dans_texte(texte, chiffres) if texte is not None else ""})
    return reseaux, telephones


def valider_emails_web(e: dict, hote: str, trouvees: set[str], email_base: str, deja: set[str], site: str, telecharger, cache: dict, rejets: Counter) -> list[dict]:
    """Emails de l'ÉTABLISSEMENT (secrétariat, direction, vie scolaire) trouvés par la recherche web : seulement des boîtes de service ou d'établissement, jamais l'adresse d'une personne (les personnes ont leur propre
    chemin), bien écrites, non factices, sur une page réellement renvoyée par la recherche et qui contient vraiment l'adresse quand elle est lisible."""
    emails = []
    for x in e.get("emails") or []:
        brut = (x.get("adresse") or "").strip()
        adresse, motif = controles.controler_email(brut, site)
        if not adresse:
            if brut:
                rejets[f"email : {motif}"] += 1
            continue
        if adresse in deja:
            continue
        source = (x.get("source") or "").strip()
        if not source_acceptable(source, hote, trouvees):
            rejets["email : source absente ou non renvoyée par la recherche"] += 1
            continue
        texte = _page(source, telecharger, cache)
        if texte is not None and adresse not in texte.lower():
            rejets["email absent de la page"] += 1
            continue
        deja.add(adresse)
        emails.append({"adresse": adresse, "fonction": "", "type": "générique ou fonction", "partagee": True, "source": source, "date": _aujourdhui(), "nouveau": adresse != (email_base or "").strip().lower(),
                       "origine": "recherche web", "page_relue": "oui" if texte is not None else "non"})
    return emails


def completer_par_recherche(r: dict, etab: dict, rechercher=None, telecharger=None, par_etablissement: int | None = None) -> dict:
    """Complète un résultat incomplet par une recherche web : personnes cibles (nom, fonction, email, téléphone, LinkedIn) et établissement (LinkedIn, réseaux, numéros nouveaux)."""
    rechercher = rechercher or recherche_web.rechercher
    telecharger = telecharger or contacts_site._telecharger
    superieur = etab.get("type") in SUPERIEUR
    hote = _hote(r["site"])
    consignes = (RACINE / "prompts" / "recherche_decideurs.md").read_text(encoding="utf-8")
    question = (f"Établissement : « {r['nom']} »" + (f", {r['ville']}" if r["ville"] else "") + (f" (département : {r['departement']})" if r["departement"] else "")
                + f", type : {r['type']}. Site officiel : {r['site'] or 'inconnu'}. "
                + ("Fonctions : président ou directeur, adjoints, vice-président vie étudiante, référent égalité ou harcèlement, responsable RH." if superieur
                   else "Fonctions : principal, proviseur ou directeur, adjoints, CPE, responsable de la vie scolaire, référent harcèlement.")
                + (f" Utilise au plus {par_etablissement} recherche(s) web." if par_etablissement else ""))
    avant = recherche_web.recherches_faites()
    try:
        donnees, trouvees = rechercher(question, consignes, ResultatWeb)
    except recherche_web.PlafondAtteint:
        r["recherche"] = "plafond de recherches atteint"
        return r
    except llm.EchecLLM:
        r["recherche"], r["echecs_ia"] = "échec de la recherche", r["echecs_ia"] + 1
        return r
    r["recherches"] = recherche_web.recherches_faites() - avant
    cache: dict = {}
    r["web_proposees"] = len(donnees.personnes)
    communs = {_cle_lien(a) for a in r.get("reseaux_accueil", {}).values()} | {_cle_lien(a) for a in (donnees.etablissement.linkedin, donnees.etablissement.instagram, donnees.etablissement.facebook) if a}
    nouvelles = [x for x in (valider_personne_web(p.model_dump(), hote, trouvees, superieur, telecharger, cache, r["rejets_web"], communs) for p in donnees.personnes) if x]
    r["personnes"] = _fusionner(r["personnes"] + nouvelles)
    deja = {re.sub(r"\D", "", t["numero"])[-9:] for t in r["telephones_etab"]} | {re.sub(r"\D", "", t["numero"])[-9:] for p in r["personnes"] for t in p["telephones"]}
    reseaux, telephones = valider_etablissement_web(donnees.etablissement.model_dump(), hote, trouvees, r["telephone_base"], deja, telecharger, cache, r["rejets_web"])
    for nom, adresse in reseaux.items():
        if nom not in r["reseaux"]:
            r["reseaux"][nom], r["reseaux_origine"][nom] = adresse, "recherche web"
    r["telephones_etab"] += telephones
    connus_emails = {x["adresse"].lower() for x in r.get("emails_etab") or []} | {(r.get("email_base") or "").strip().lower()} | {x["adresse"].lower() for p in r["personnes"] for x in p["emails"]}
    emails = valider_emails_web(donnees.etablissement.model_dump(), hote, trouvees, r.get("email_base") or "", connus_emails, r["site"], telecharger, cache, r["rejets_web"])
    r["emails_etab"] = list(r.get("emails_etab") or []) + emails
    r["recherche"] = "faite" if (nouvelles or reseaux or telephones or emails) else "faite : rien de vérifiable"
    if r["personnes"]:
        r["motif"] = ""
    return r


# ---------------------------------------------------------------------------
# Pilote, résumé, Excel
# ---------------------------------------------------------------------------
def _total(resultats: list[dict], f) -> int:
    return sum(1 for r in resultats for p in r["personnes"] if f(p))


def resume(resultats: list[dict], depense: float = 0.0) -> list[tuple[str, object]]:
    """Totaux seulement : aucun nom de personne."""
    n = len(resultats)
    lignes: list[tuple[str, object]] = [("Établissements traités", n), ("   dont du supérieur", sum(1 for r in resultats if r["type"] in SUPERIEUR)),
                                        ("Établissements avec au moins un décideur trouvé", sum(1 for r in resultats if r["personnes"])),
                                        ("Décideurs trouvés (personnes distinctes)", sum(len(r["personnes"]) for r in resultats))]
    for categorie in CATEGORIES:
        lignes.append((f"   {categorie}", _total(resultats, lambda p, c=categorie: p["fonction"] == c)))
    ecartes_tous = [x for r in resultats for p in r["personnes"] for x in p.get("ecartes", [])]
    lignes += [("Décideurs avec un email publié", _total(resultats, lambda p: p["emails"])), ("   dont email nominatif", _total(resultats, lambda p: any(e["type"].startswith("nominatif") for e in p["emails"]))),
               ("Décideurs avec un téléphone publié", _total(resultats, lambda p: p["telephones"])), ("   dont mobile", _total(resultats, lambda p: any(t["type"] == "mobile" for t in p["telephones"]))),
               ("Décideurs avec un LinkedIn publié", _total(resultats, lambda p: p["linkedin"])),
               ("Décideurs avec un WhatsApp publié", _total(resultats, lambda p: p.get("whatsapp"))),
               ("Décideurs avec au moins un réseau social personnel publié", _total(resultats, lambda p: p.get("reseaux"))),
               *[(f"   dont {n} (personne)", _total(resultats, lambda p, n=n: any(x["reseau"] == n for x in p.get("reseaux", [])))) for n in RESEAUX_ETAB if n != "LinkedIn"],
               ("Emails de type « messagerie grand public » (gmail, orange…), gardés", sum(1 for r in resultats for p in r["personnes"] for e in p["emails"] if e["type"] == "messagerie grand public")),
               ("Coordonnées ÉCARTÉES gardées à part, non utilisables : total", len(ecartes_tous)),
               *[(f"   {genre}", sum(1 for x in ecartes_tous if x["type"] == genre)) for genre in ("email", "téléphone", "WhatsApp", "réseau")],
               *[(f"   motif : {m}", k) for m, k in Counter(x["motif"].split(" (")[0] for x in ecartes_tous).most_common()],
               ("Établissements avec au moins un réseau social officiel", sum(1 for r in resultats if r["reseaux"]))]
    for reseau in RESEAUX_ETAB:
        lignes.append((f"   {reseau}", sum(1 for r in resultats if reseau in r["reseaux"])))
    recherches = [r for r in resultats if r["recherche"]]
    web = [p for r in resultats for p in r["personnes"] if p.get("origine") == "recherche web"]
    lignes += [("Décideurs avec un LinkedIn trouvé par la recherche web", _total(resultats, lambda p: bool(p["linkedin"]) and "linkedin.com" in p.get("linkedin_source", ""))),
               ("Établissements passés par la recherche web (site illisible ou incomplet)", len(recherches)),
               ("   recherches web faites", sum(r["recherches"] for r in resultats)),
               ("   plafond atteint ou recherche en échec", sum(1 for r in recherches if r["recherche"].startswith(("plafond", "échec")))),
               ("   personnes proposées par la recherche web", sum(r["web_proposees"] for r in resultats)),
               ("   personnes gardées après vérification par le code", len(web)),
               ("      dont page relue par le programme (nom et fonction lus sur la page)", sum(1 for p in web if _page_relue(p) == "oui")),
               ("      dont page non relue (illisible depuis ce poste)", sum(1 for p in web if _page_relue(p) != "oui")),
               *[(f"   rejetées : {m}", k) for m, k in sum((r["rejets_web"] for r in resultats), Counter()).most_common()],
               ("Établissements avec un LinkedIn ajouté par la recherche web", sum(1 for r in resultats if r["reseaux_origine"].get("LinkedIn"))),
               ("Numéros de téléphone NOUVEAUX d'établissements (absents de la base)", sum(1 for r in resultats for t in r["telephones_etab"] if t["nouveau"])),
               ("   établissements concernés", sum(1 for r in resultats if any(t["nouveau"] for t in r["telephones_etab"]))),
               ("   dont trouvés par la recherche web", sum(1 for r in resultats for t in r["telephones_etab"] if t["nouveau"] and t["origine"] == "recherche web")),
               ("   dont avec un libellé lu à côté du numéro (Standard, Scolarité...)", sum(1 for r in resultats for t in r["telephones_etab"] if t["nouveau"] and t.get("libelle")))]
    lignes += [("Pages lues", sum(r["pages_lues"] for r in resultats)), ("Pages citant une fonction cible (envoyées à l'IA en extraits)", sum(r["pages_avec_fonction"] for r in resultats)),
               ("Appels à l'IA", sum(r["appels_ia"] for r in resultats)), ("Appels à l'IA en échec", sum(r["echecs_ia"] for r in resultats)),
               ("Pages relues avec un modèle plus fort (nom écrit mais rien trouvé par l'IA gratuite)", sum(r["secours"] for r in resultats)),
               ("Établissements où l'IA a choisi des pages d'après le menu (dernier recours)", sum(1 for r in resultats if r["choix_ia"])),
               ("Personnes proposées par l'IA", sum(r["candidats"] for r in resultats)), *[(f"   rejetées : {m}", k) for m, k in sum((r["rejets"] for r in resultats), Counter()).most_common()],
               ("Établissements lus à la seconde tentative (panne passagère)", sum(1 for r in resultats if r["tentatives"] == 2 and r["pages_lues"])),
               ("Dépense Claude estimée ($)", round(depense, 4))]
    motifs = Counter(re.sub(r"^site illisible : .*", "site illisible", r["motif"]) for r in resultats if r["motif"])
    lignes += [(f"Établissements sans décideur – {m}", k) for m, k in motifs.most_common()]
    echecs = Counter(m for r in resultats for m in ([r["motif"].split(" : ", 1)[1]] if r["motif"].startswith("site illisible") else []) + r["echecs_pages"])
    lignes += [(f"Pages non lues – {m}", k) for m, k in echecs.most_common()]
    return lignes


def _page_relue(x: dict) -> str:
    """« oui » ou « non ». Les résultats gardés avant l'étape 3 (état de --tous) n'ont que l'ancien champ « confirmation » : « non confirmée… » vaut « non »."""
    if "page_relue" in x:
        return x["page_relue"]
    return "non" if str(x.get("confirmation", "")).startswith("non confirm") else "oui"


def _avec_libelle(t: dict) -> str:
    """« Scolarité : +33 1 69 00 00 12 » quand un libellé a été lu à côté du numéro, sinon le numéro seul."""
    return (f"{t['libelle']} : " if t.get("libelle") else "") + t["numero"]


def sources_et_dates(p: dict) -> str:
    """Une ligne par coordonnée de la personne : sa valeur, l'adresse de la page où elle a été lue et la date de lecture."""
    lignes = [f"Email {e['adresse']} : {e.get('source', '')} ({e.get('date', '')})" for e in p.get("emails", [])]
    lignes += [f"Téléphone {t['numero']} : {t.get('source', '')} ({t.get('date', '')})" for t in p.get("telephones", [])]
    lignes += [f"WhatsApp {w['numero']} : {w.get('source', '')} ({w.get('date', '')})" for w in p.get("whatsapp", [])]
    lignes += [f"{x['reseau']} {x['adresse']} : {x.get('source', '')} ({x.get('date', '')})" for x in p.get("reseaux", [])]
    if p.get("linkedin"):
        lignes.append(f"LinkedIn {p['linkedin']} : {p.get('linkedin_source', '')} ({p.get('linkedin_date', '')})")
    return "\n".join(lignes)


def _requete_google(r: dict, p: dict, linkedin: bool) -> str:
    """Lien de recherche GOOGLE : « Prénom Nom » et « Établissement » entre guillemets, la ville (des noms comme « Collège Blaise Pascal » existent dans de nombreuses villes), et pour LinkedIn
    site:linkedin.com/in. Le programme n'ouvre jamais ce lien : une personne le fait à la main."""
    morceaux = [f'"{p.get("prenom") or ""} {p["nom"]}'.replace('" ', '"') + '"', f'"{r["nom"]}"']
    if r.get("ville"):
        morceaux.append(r["ville"])
    if linkedin:
        morceaux.append("site:linkedin.com/in")
    return "https://www.google.com/search?q=" + quote_plus(" ".join(morceaux))


def lien_recherche_linkedin(r: dict, p: dict) -> str:
    """Lien Google à ouvrir à la main pour retrouver le profil LinkedIn de la personne (jamais la recherche interne de LinkedIn, qui exige une connexion)."""
    return _requete_google(r, p, True)


def lien_verification_poste(r: dict, p: dict) -> str:
    """Lien Google à ouvrir à la main pour vérifier que la personne est toujours en poste (même requête, sans site:linkedin.com/in)."""
    return _requete_google(r, p, False)


def ecrire_excel(resultats: list[dict], depense: float = 0.0, dossier: Path | None = None, prefixe: str = "a1b_pilote") -> Path:
    dossier = (dossier or RACINE / "donnees" / "exports").resolve()
    if not dossier.is_relative_to((RACINE / "donnees").resolve()):
        raise ValueError(f"Refusé : cet Excel contient des noms de personnes et ne doit être écrit que sous donnees/ (ignoré par git). Dossier demandé : {dossier}")
    dossier.mkdir(parents=True, exist_ok=True)
    classeur = Workbook()
    lisez = classeur.active
    lisez.title = "Lisez-moi"
    lisez.column_dimensions["A"].width = 150
    for ligne in ["PILOTE A1b – DÉCIDEURS (SIMULATION : rien n'a été écrit dans la base)",
                  "Sources : le site officiel de chaque établissement, puis (avec --recherche) la recherche web sur tout le web public. Chaque coordonnée est gardée avec l'adresse de la page où elle a été lue et la date de lecture (colonne « Sources et dates des coordonnées »).",
                  "Email « nominatif ou individuel » = adresse qui désigne la personne ; « générique ou fonction » = boîte partagée (vie-scolaire@, direction@...) ; « messagerie grand public » = gmail, orange... (gardée).",
                  "« Page relue par le programme » : oui = le programme a téléchargé la page et retrouvé le nom et la fonction écrits dessus ; non = page illisible depuis ce poste (le contact vient de la recherche, à vérifier à la main). C'est un fait, pas un score.",
                  "Réseaux : seules les adresses de PROFILS sont gardées (jamais une publication, un reel, une vidéo ni un lien de partage) et, pour une personne, seulement si son nom ou son prénom figure dans l'adresse ou le texte du lien (sinon : colonne ÉCARTÉS). Date de la source : année ou date lue sur la page qui nomme la personne ; une source de plus de 18 mois est rejetée (la personne a pu quitter son poste). WhatsApp, Facebook, Instagram et autres réseaux d'une personne sont gardés quand ils sont publiés. Les icônes de l'établissement (pied de page) ne sont jamais attribuées à une personne ; les réseaux de l'établissement sont dans les colonnes « … de l'établissement » et la feuille « Établissements ».",
                  "LinkedIn n'est jamais lu automatiquement : la feuille « LinkedIn à consulter » donne deux liens GOOGLE à ouvrir à la main (le profil LinkedIn probable de la personne, avec son nom, son établissement et sa ville ; et une vérification de son poste actuel) ; la personne qui saisit remplit « LinkedIn (saisi à la main) », « Email (saisi à la main) », « Téléphone (saisi à la main) » et « Date de saisie » (AAAA-MM-JJ), puis on lance : python -m outils.decideurs --importer-linkedin FICHIER.xlsx --simulation (puis sans --simulation : nouvel Excel, le fichier d'origine n'est jamais modifié).",
                  "Les coordonnées ÉCARTÉES (numéro invalide, standard ou réseau partagé par plusieurs personnes) sont gardées à part, avec leur motif.",
                  "Numéros de l'ÉTABLISSEMENT : « Scolarité : +33 1 69 00 00 12 » = le mot lu à côté du numéro sur la page (libellé recopié, jamais deviné) ; sans libellé, le numéro est seul. Un numéro trouvé par la recherche web sur une page illisible depuis ce poste n'a pas de libellé.",
                  "", "FICHIER DE TRAVAIL INTERNE : il contient des noms de personnes et leurs coordonnées. Ne le commitez pas, ne l'envoyez pas, ne le copiez pas hors de cet ordinateur. Le RGPD reste à traiter avant tout usage réel.",
                  "Aucune de ces données n'a été enregistrée dans MongoDB : l'enregistrement exige votre accord et la vérification juridique."]:
        lisez.append([ligne])
    lisez["A1"].font = Font(bold=True)

    def feuille(nom: str, titres: list[str], lignes: list[list], largeurs: list[int]) -> None:
        f = classeur.create_sheet(nom)
        f.append(titres)
        for c in f[1]:
            c.font, c.fill, c.alignment = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="305496"), Alignment(wrap_text=True, vertical="center")
        for l in lignes:
            f.append(l)
        for i, w in enumerate(largeurs):
            f.column_dimensions[get_column_letter(i + 1)].width = w
        f.freeze_panes = "A2"
    feuille("Résumé", ["Indicateur", "Valeur"], [list(x) for x in resume(resultats, depense)], [80, 14])
    ecartes = lambda p, genre: " ; ".join(f"{x['valeur']} ({x['motif']})" for x in p.get("ecartes", []) if x["type"] == genre)
    standard = lambda r: " ; ".join(dict.fromkeys(([f"{r['telephone_base']} (en base)"] if r.get("telephone_base") else []) + [f"{_avec_libelle(t)} ({t['type']})" for t in r["telephones_etab"]]))
    # UNE ligne par personne, avec TOUT ce qui a été trouvé : contacts utilisables, contacts écartés (à part, avec leur motif) et les informations de l'établissement
    feuille("Personnes", ["UAI", "Établissement", "Ville", "Département", "Type", "Catégorie", "Fonction (écrite)", "Civilité", "Nom", "Prénom", "Email(s)", "Téléphone(s)", "WhatsApp", "LinkedIn",
                          "Réseaux de la personne", "Email(s) ÉCARTÉS (motif)", "Téléphone(s) ÉCARTÉS (motif)", "WhatsApp et réseaux ÉCARTÉS (motif)", "Origine", "Page relue par le programme (oui/non)",
                          "Sources et dates des coordonnées", "Source(s)", "Date de la source (si connue)", "Date de lecture", "Site web de l'établissement", "Téléphone(s) de l'établissement", *[f"{n} de l'établissement" for n in RESEAUX_ETAB]],
            [[r["uai"], r["nom"], r["ville"], r["departement"], r["type"], p["fonction"], p["fonction_ecrite"], p["civilite"], p["nom"], p["prenom"],
              " ; ".join(f"{e['adresse']} ({e['type']})" for e in p["emails"]), " ; ".join(f"{t['numero']} ({t['type']})" for t in p["telephones"]),
              " ; ".join(w["numero"] for w in p.get("whatsapp", [])), p["linkedin"], " ; ".join(f"{x['reseau']} : {x['adresse']}" for x in p.get("reseaux", [])),
              ecartes(p, "email"), ecartes(p, "téléphone"), " ; ".join(x for x in (ecartes(p, "WhatsApp"), ecartes(p, "réseau")) if x), p.get("origine", "site officiel"), _page_relue(p),
              sources_et_dates(p), " ; ".join(p["sources"]), p.get("date_source", ""), datetime.now().strftime("%Y-%m-%d"), r["site"], standard(r), *[r["reseaux"].get(n, "") for n in RESEAUX_ETAB]] for r in resultats for p in r["personnes"]],
            [11, 34, 18, 12, 14, 28, 34, 9, 18, 16, 52, 40, 30, 44, 60, 44, 36, 44, 16, 34, 80, 60, 16, 12, 36, 44, *[40] * len(RESEAUX_ETAB)])
    # LinkedIn n'est jamais lu par le programme : une ligne par personne SANS LinkedIn, un lien de recherche à ouvrir à la main, deux colonnes vides à remplir
    feuille("LinkedIn à consulter", ["UAI", "Établissement", "Ville", "Nom", "Prénom", "Fonction (écrite)", "Lien de recherche Google (à ouvrir à la main)", "Vérifier le poste actuel (Google)",
                                       "LinkedIn (saisi à la main)", "Email (saisi à la main)", "Téléphone (saisi à la main)", "Date de saisie"],
            [[r["uai"], r["nom"], r["ville"], p["nom"], p["prenom"], p["fonction_ecrite"], lien_recherche_linkedin(r, p), lien_verification_poste(r, p), "", "", "", ""]
             for r in resultats for p in r["personnes"] if not p["linkedin"]],
            [11, 34, 18, 18, 16, 34, 90, 90, 50, 40, 24, 14])
    for colonne in ("G", "H"):
        for cellule in classeur["LinkedIn à consulter"][colonne][1:]:
            cellule.hyperlink = cellule.value
    feuille("Établissements", ["UAI", "Établissement", "Ville", "Département", "Type", "Site web", "Pages lues", "Pages avec fonction", "Proposées par l'IA", "Rejetées : nom absent", "Rejetées : fonction hors liste", "Rejetées : fonction loin du nom", "Décideurs trouvés", *RESEAUX_ETAB, "Réseaux ajoutés par la recherche web", "Téléphone en base", "Numéros NOUVEAUX trouvés", "Recherche web", "Motif si aucun décideur"],
            [[r["uai"], r["nom"], r["ville"], r["departement"], r["type"], r["site"], r["pages_lues"], r["pages_avec_fonction"], r["candidats"],
              r["rejets"]["nom absent de la page"], r["rejets"]["fonction hors liste (enseignant, administratif...)"], r["rejets"]["fonction non écrite près du nom"], len(r["personnes"]),
              *[r["reseaux"].get(n, "") for n in RESEAUX_ETAB], ", ".join(r["reseaux_origine"]), r["telephone_base"],
              " ; ".join(f"{_avec_libelle(t)} ({t['type']}, {t['origine']}, page relue : {_page_relue(t)})" for t in r["telephones_etab"] if t["nouveau"]), r["recherche"], r["motif"]] for r in resultats],
            [11, 34, 18, 18, 14, 36, 8, 10, 10, 10, 10, 10, 10, 40, 40, 40, 40, 30, 30, 22, 18, 70, 24, 50])
    feuille("Pages", ["UAI", "Établissement", "Page lue", "Caractères de texte", "Extrait envoyé à l'IA (caractères)", "Personnes proposées", "Gardées", "Second essai (modèle plus fort)"],
            [[r["uai"], r["nom"], pg["url"], pg["caracteres"], pg["extrait"], pg["proposees"], pg["gardees"], "oui" if pg["secours"] else ""] for r in resultats for pg in r["pages_detail"]],
            [11, 34, 80, 12, 14, 12, 10, 14])
    chemin = dossier / f"{prefixe}_{datetime.now():%Y%m%d_%H%M}.xlsx"
    classeur.save(chemin)
    return chemin


# ---------------------------------------------------------------------------
# Dépense Claude RÉELLE : appels du relais ET recherches web, lue dans le journal des appels (le relais seul ne compte pas les recherches : 0,01 $ chacune, plus les jetons)
# ---------------------------------------------------------------------------
MARGE_ARRET = 0.95                                    # plus aucune recherche n'est lancée quand la dépense mesurée, plus le coût maximal du lot suivant, atteint 95 % du plafond
FRAIS_JETONS_PAR_RECHERCHE = 0.005                    # marge pour les jetons : une fois par ÉTABLISSEMENT dans le coût maximal d'un lot ; par recherche seulement si le journal est illisible (le prix d'une recherche est dans config.yaml)


def _cout_ligne(e: dict) -> float:
    """Coût en dollars d'une ligne du journal : jetons au tarif du modèle (le plus cher si le modèle est inconnu : jamais sous-estimer) + recherches web."""
    tarifs = CONFIG["relais"]["prix_par_million_usd"]
    prix = tarifs.get(e.get("modele")) or max(tarifs.values(), key=lambda x: x["sortie"])
    jetons = (int(e.get("tokens_entree") or 0) * prix["entree"] + int(e.get("tokens_sortie") or 0) * prix["sortie"]) / 1_000_000
    return jetons + int(e.get("recherches_web") or 0) * CONFIG["recherche_web"]["prix_recherche_usd"]


class SuiviCout:
    """Dépense Claude depuis la création du suivi. `mesurer()` donne le PLUS GRAND de deux calculs : les lignes « claude » nouvelles du journal des appels, et un plancher compté en mémoire
    (recherches faites × prix + dépense du relais) qui protège le plafond même si le journal était illisible."""

    def __init__(self, fichier: Path | None = None):
        self.fichier = Path(fichier) if fichier else llm._fichier_journal()
        self.position = self.fichier.stat().st_size if self.fichier.exists() else 0
        self.total = 0.0
        self.recherches_avant, self.relais_avant = recherche_web.recherches_faites(), llm.depense_claude()

    def mesurer(self) -> float:
        try:
            if self.fichier.exists():
                with self.fichier.open("rb") as f:
                    f.seek(self.position)
                    nouveau = f.read()
                fin = nouveau.rfind(b"\n")                                    # seules les lignes complètes sont lues : une ligne en cours d'écriture sera lue au prochain passage
                if fin >= 0:
                    for ligne in nouveau[:fin + 1].decode("utf-8", "ignore").splitlines():
                        try:
                            e = json.loads(ligne)
                        except ValueError:
                            continue
                        if e.get("fournisseur") == "claude":
                            self.total += _cout_ligne(e)
                    self.position += fin + 1
        except OSError:
            pass
        faites = recherche_web.recherches_faites() - self.recherches_avant
        par_recherche = CONFIG["recherche_web"]["prix_recherche_usd"] + (FRAIS_JETONS_PAR_RECHERCHE if (faites > 0 and self.total == 0.0) else 0.0)   # journal vide malgré des recherches : mode PRUDENT, jetons comptés
        plancher = faites * par_recherche + (llm.depense_claude() - self.relais_avant)
        return max(self.total, plancher)                                       # jamais arrondi : une décision de budget ne repose pas sur un arrondi


@contextmanager
def _recherches_par_question(n: int | None):
    """Nombre maximal de recherches web par établissement pendant le bloc ; la valeur d'origine est toujours rétablie."""
    avant = recherche_web.RW["recherches_par_question"]
    if n:
        recherche_web.RW["recherches_par_question"] = n
    try:
        yield
    finally:
        recherche_web.RW["recherches_par_question"] = avant


def lancer(col=None, secondaire: int = 10, superieur: int = 10, uai: list[str] | None = None, telecharger=None, extraire=None, pause: float | None = None,
           dossier: Path | None = None, afficher=print, recherche: bool = False, recherches_max: int | None = None, rechercher=None, par_etablissement: int | None = None) -> dict:
    """1) le site officiel de chaque établissement (gratuit) ; 2) si `recherche` : une recherche web pour ceux où la direction ET la vie scolaire manquent (site illisible compris),
    dans la limite de `recherches_max` recherches (0,01 $ pièce). Ne fait que lire la base."""
    suivi = SuiviCout()
    etablissements = choisir(col, secondaire, superieur, uai=uai)
    resultats = []
    for i, e in enumerate(etablissements, 1):
        resultats.append(traiter(e, telecharger, extraire, pause))
        afficher(f"  {i}/{len(etablissements)} établissements traités", flush=True)
    if recherche:
        if recherches_max is not None:
            recherche_web.RW["plafond_par_lancement"] = recherche_web.recherches_faites() + recherches_max
        incomplets = [(r, e) for r, e in zip(resultats, etablissements) if not complet(r["personnes"], e.get("type") in SUPERIEUR)]
        prix = recherche_web.RW["prix_recherche_usd"]
        afficher(f"  Recherche web : {len(incomplets)} établissement(s) incomplet(s), au plus {recherche_web.recherches_restantes()} recherche(s) "
                 f"(environ {recherche_web.recherches_restantes() * prix:.2f} $ au maximum, plus quelques centimes de lecture)", flush=True)
        with _recherches_par_question(par_etablissement):
            for i, (r, e) in enumerate(incomplets, 1):
                completer_par_recherche(r, e, rechercher, telecharger, par_etablissement)
                afficher(f"  recherche web {i}/{len(incomplets)}", flush=True)
    depense = round(suivi.mesurer(), 4)                                  # dépense RÉELLE : relais + recherches web + jetons
    return {"resultats": resultats, "depense": depense, "fichier": ecrire_excel(resultats, depense, dossier)}


# ---------------------------------------------------------------------------
# TOUS les Chauds (vague 1) : par priorité, par lots, plafond de dépense cumulé entre les lancements, reprise après arrêt.
# Simulation : MongoDB n'est lu qu'avec find, jamais écrit. Avec --recherche : phase 2 PAYANTE (recherche web), les établissements les plus vides d'abord, plafond en dollars mesuré dans le journal.
# ---------------------------------------------------------------------------
BUDGET_USD = 2.0                                      # dépense Claude maximale, CUMULÉE entre les lancements
SEUIL_ARRET = 0.9                                     # plus aucun nouveau lot n'est lancé à 90 % du plafond
DOSSIER_A1B = RACINE / "donnees" / "a1b"              # sous donnees/ : ignoré par git (l'état contient des noms de personnes : travail interne)
ETAT = DOSSIER_A1B / "etat_chauds.jsonl"              # un résultat par établissement traité (le dernier gagne)
REGISTRE_BUDGET = RACINE / "journaux" / "budget_a1b.json"


def chauds_avec_site(col=None) -> list[dict]:
    """Tous les Chauds qui ont un site web. Ne fait que lire."""
    col = col if col is not None else referentiel.collection()
    return list(col.find({"classification.statut": "chaud", "site_web": {"$nin": ["", None]}}, {"uai": 1, "nom": 1, "ville": 1, "departement": 1, "type": 1, "site_web": 1, "telephone": 1}))


def chauds_sans_site(col=None) -> list[dict]:
    """Les Chauds SANS site web : la recherche web est leur seule voie. Ne fait que lire."""
    col = col if col is not None else referentiel.collection()
    return list(col.find({"classification.statut": "chaud", "site_web": {"$in": ["", None]}}, {"uai": 1, "nom": 1, "ville": 1, "departement": 1, "type": 1, "site_web": 1, "telephone": 1}))


def rang_recherche(r: dict | None) -> int:
    """Les plus vides d'abord : 0 = aucun décideur (ou pas encore lu : Chaud sans site), 1 = des décideurs mais pas la direction, 2 = la direction est connue, pas la vie scolaire."""
    if not r or not r["personnes"]:
        return 0
    return 1 if "Direction" not in {p["fonction"] for p in r["personnes"]} else 2


def _champs_recherche(r: dict) -> dict:
    """Un résultat gardé par un ancien lancement n'a pas forcément tous les champs de la recherche web : on les ajoute vides."""
    for cle, vide in (("reseaux_origine", {}), ("telephones_etab", []), ("recherche", ""), ("recherches", 0), ("web_proposees", 0), ("telephone_base", ""), ("reseaux_accueil", {}), ("reseaux", {})):
        r.setdefault(cle, vide.copy() if hasattr(vide, "copy") else vide)
    r["rejets_web"] = Counter(r.get("rejets_web") or {})
    return r


def prioriser(docs: list[dict], audit: dict) -> list[dict]:
    """Ordre de traitement : 0 = contrôlés (variante V1 de l'audit), 1 = contrôlés sans « un seul journal » (V2), 2 = cas de harcèlement strict, 3 = les autres."""
    from outils import audit_chauds
    v1, v2 = list(audit_chauds.VARIANTES)[:2]
    rang: dict[str, int] = {}
    for _, e in audit["etablissements"].iterrows():
        rang[str(e["UAI"])] = 0 if e[v1] else 1 if e[v2] else 2 if "harcèlement strict" in str(e["Groupes"]) else 3
    return sorted(docs, key=lambda x: (rang.get(str(x.get("uai") or x["_id"]), 3), str(x["_id"])))


def depense_enregistree(registre: Path = REGISTRE_BUDGET) -> float:
    """Dépense Claude cumulée d'A1b (dollars), gardée entre les lancements."""
    try:
        return float(json.loads(registre.read_text(encoding="utf-8")).get("depense_usd", 0.0))
    except (OSError, ValueError):
        return 0.0


def enregistrer_depense(montant: float, registre: Path = REGISTRE_BUDGET) -> None:
    registre.parent.mkdir(parents=True, exist_ok=True)
    registre.write_text(json.dumps({"depense_usd": round(montant, 4), "date": datetime.now().isoformat(timespec="seconds")}), encoding="utf-8")


def lire_etat(etat: Path = ETAT) -> dict[str, dict]:
    """{uai : dernier résultat}. Une ligne coupée par un arrêt brutal est ignorée : l'établissement sera refait."""
    resultats: dict[str, dict] = {}
    if etat.exists():
        for ligne in etat.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(ligne)
            except ValueError:
                continue
            r["rejets"], r["rejets_web"] = Counter(r.get("rejets") or {}), Counter(r.get("rejets_web") or {})
            resultats[str(r["uai"])] = r
    return resultats


def _totaux(resultats: list[dict]) -> str:
    return (f"{sum(1 for r in resultats if r['personnes'])} établissements avec au moins un décideur ({sum(len(r['personnes']) for r in resultats)} personnes) · "
            f"LinkedIn de l'établissement {sum(1 for r in resultats if 'LinkedIn' in r['reseaux'])} · Facebook {sum(1 for r in resultats if 'Facebook' in r['reseaux'])} · "
            f"un réseau officiel ou plus {sum(1 for r in resultats if r['reseaux'])}")


def lancer_tous(col=None, budget: float = BUDGET_USD, lot: int = 100, paralleles: int = 4, limite: int | None = None, etat: Path = ETAT, registre: Path = REGISTRE_BUDGET,
                dossier: Path | None = None, telecharger=None, extraire=None, pause: float | None = None, afficher=print, audit: dict | None = None,
                recherche: bool = False, par_etablissement: int | None = None, recherches_max: int | None = None, rechercher=None) -> dict:
    """Phase 1 (GRATUITE) : lit le site officiel de TOUS les Chauds (par priorité, par lots de `lot`, `paralleles` à la fois). Phase 2 (PAYANTE, seulement avec `recherche`) : une recherche web par
    établissement incomplet, les PLUS VIDES d'abord (aucun décideur, puis direction manquante, puis vie scolaire manquante), y compris les Chauds sans site.
    Le plafond `budget` (dollars) est CUMULÉ entre les lancements. Sans recherche, il compte les appels du relais ; avec recherche, la dépense RÉELLE (relais + recherches web + jetons) est lue dans le
    journal des appels, et plus aucun lot ne démarre à 90 % (phase 1) ou 95 % (phase 2) du plafond. Arrêt : Ctrl+C ou fichier STOP ; la relance reprend où l'on s'est arrêté. Ne fait que lire la base."""
    from outils import audit_chauds
    col = col if col is not None else referentiel.collection()
    etat.parent.mkdir(parents=True, exist_ok=True)
    arret = etat.parent / "STOP"
    if arret.exists():
        arret.unlink()                                                  # un STOP resté d'un arrêt précédent ne doit pas bloquer la reprise
    audit = audit if audit is not None else audit_chauds.auditer(col)
    docs = prioriser(chauds_avec_site(col), audit)
    docs_sans = prioriser(chauds_sans_site(col), audit) if recherche else []
    cle = lambda x: str(x.get("uai") or x["_id"])
    ordre = [cle(x) for x in docs] + [cle(x) for x in docs_sans]
    par_uai = {cle(x): x for x in docs + docs_sans}
    faits = {u: _champs_recherche(r) for u, r in lire_etat(etat).items()}
    a_faire = [x for x in docs if cle(x) not in faits or faits[cle(x)].get("a_refaire")]
    if limite:
        a_faire = a_faire[:limite]
    budget_avant, depense0 = CONFIG["relais"]["budget_claude_usd"], depense_enregistree(registre)
    llm._depense["claude"] = max(llm._depense["claude"], depense0)      # le plafond de llm.py devient cumulé entre les lancements
    CONFIG["relais"]["budget_claude_usd"] = budget
    suivi = SuiviCout() if recherche else None
    depense_courante = lambda: depense0 + suivi.mesurer() if suivi else llm.depense_claude()
    plafond_avant, par_question_avant = recherche_web.RW["plafond_par_lancement"], recherche_web.RW["recherches_par_question"]
    par_etablissement = (par_etablissement or 1) if recherche else None
    deja = sum(1 for x in docs if cle(x) in faits and not faits[cle(x)].get("a_refaire"))
    afficher(f"  {len(docs)} Chauds avec un site · déjà traités : {deja} · à traiter maintenant : {len(a_faire)} · plafond {budget:.2f} $ (déjà dépensé : {depense0:.3f} $) "
             f"· arrêt : Ctrl+C ou fichier {arret}", flush=True)
    if recherche:
        afficher(f"  Recherche web ACTIVÉE : {par_etablissement} recherche(s) par établissement, {len(docs_sans)} Chauds sans site, arrêt à {MARGE_ARRET:.0%} du plafond "
                 f"(dépense réelle mesurée dans le journal : recherches + jetons)", flush=True)
    traites, erreurs, recherches, restants_recherche, debut_total = 0, 0, 0, 0, time.time()
    raison = "terminé : tous les établissements à traiter l'ont été"

    def un(e: dict) -> dict | None:
        try:
            return traiter(e, telecharger, extraire, pause)
        except Exception:                                                # un site qui plante n'arrête pas les autres : il sera refait au prochain lancement
            return None

    def chercher(u: str) -> dict | None:
        e = par_uai[u]
        try:
            r = faits[u] if u in faits else _champs_recherche(traiter(e, telecharger, extraire, pause))      # un Chaud sans site : résultat vide, sans connexion
            completer_par_recherche(r, e, rechercher, telecharger, par_etablissement)
            r["a_refaire"] = False
            return r
        except Exception:
            return None

    def a_chercher(u: str) -> bool:
        r = faits.get(u)
        if r is None:
            return not par_uai[u].get("site_web")                       # pas encore lu : seulement un Chaud sans site (les autres sont lus en phase 1)
        return (not complet(r["personnes"], par_uai[u].get("type") in SUPERIEUR)
                and r["recherche"] in ("", "plafond de recherches atteint", "échec de la recherche"))

    def phase_recherche(pool, f) -> tuple[str, int, int]:
        """Phase 2 : les plus vides d'abord, par petits lots, avec arrêt à 95 % du plafond (dépense mesurée). Renvoie (raison de fin, établissements recherchés, restants)."""
        rang = {u: i for i, u in enumerate(ordre)}
        cibles = sorted((u for u in ordre if a_chercher(u)), key=lambda u: (rang_recherche(faits.get(u)), rang[u]))
        if limite:
            cibles = cibles[:limite]
        prix = CONFIG["recherche_web"]["prix_recherche_usd"]
        cout_max = par_etablissement * prix + FRAIS_JETONS_PAR_RECHERCHE               # coût maximal d'un établissement : ses recherches + les jetons
        dispo = MARGE_ARRET * budget - depense_courante()
        cap = recherches_max if recherches_max is not None else max(0, int(dispo / prix))   # filet de sécurité en NOMBRE de recherches ; le garde-fou principal est la dépense mesurée
        recherche_web.RW["plafond_par_lancement"] = recherche_web.recherches_faites() + cap
        recherche_web.RW["recherches_par_question"] = par_etablissement
        afficher(f"  {len(cibles)} établissement(s) à chercher, les plus vides d'abord · coût maximal prévu {len(cibles) * cout_max:.2f} $ · disponible {max(dispo, 0):.2f} $", flush=True)
        faites = 0
        for debut in range(0, len(cibles), max(1, paralleles)):
            if arret.exists():
                return "arrêt demandé (fichier STOP) : relancez la même commande pour reprendre", faites, len(cibles) - faites
            groupe = cibles[debut:debut + max(1, paralleles)]
            if depense_courante() + len(groupe) * cout_max > MARGE_ARRET * budget:
                return (f"plafond de dépense atteint ({depense_courante():.3f} $ mesurés sur {budget:.2f} $, arrêt à {MARGE_ARRET:.0%}) : plus aucune recherche n'est lancée",
                        faites, len(cibles) - faites)
            if recherche_web.recherches_restantes() <= 0:
                return f"plafond de {cap} recherche(s) atteint pour ce lancement" + ("" if recherches_max is not None else " (déduit du plafond en dollars)"), faites, len(cibles) - faites
            for r in pool.map(chercher, groupe):
                if r is None:
                    continue
                f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
                faits[str(r["uai"])] = r | {"rejets": Counter(r["rejets"]), "rejets_web": Counter(r["rejets_web"])}
                faites += 1
            f.flush()
            enregistrer_depense(depense_courante(), registre)
            afficher(f"  recherche web {faites}/{len(cibles)} ({(time.time() - debut_total) / 60:.1f} min) · dépense mesurée {depense_courante():.3f} $ / {budget:.2f} $ · "
                     f"{_totaux([faits[u] for u in ordre if u in faits])}", flush=True)
        return "terminé : toutes les recherches utiles ont été faites", faites, 0

    try:
        with ThreadPoolExecutor(max(1, paralleles)) as pool, etat.open("a", encoding="utf-8") as f:
            for debut in range(0, len(a_faire), lot):
                if arret.exists():
                    raison = "arrêt demandé (fichier STOP) : relancez la même commande pour reprendre"
                    break
                if depense_courante() >= SEUIL_ARRET * budget:
                    raison = f"plafond de dépense presque atteint ({depense_courante():.3f} $ sur {budget:.2f} $) : plus aucun lot n'est lancé"
                    break
                for r in pool.map(un, a_faire[debut:debut + lot]):
                    if r is None:
                        erreurs += 1
                        continue
                    r["a_refaire"] = bool(r["echecs_ia"] and not r["personnes"])      # l'IA a échoué (panne, plafond) : ce n'est pas un vrai « rien trouvé »
                    f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
                    faits[str(r["uai"])] = r | {"rejets": Counter(r["rejets"]), "rejets_web": Counter(r["rejets_web"])}
                    traites += 1
                f.flush()
                enregistrer_depense(depense_courante(), registre)
                termines = [faits[u] for u in ordre if u in faits]
                afficher(f"  {len(termines)}/{len(docs)} traités ({(time.time() - debut_total) / 60:.1f} min) · {_totaux(termines)} · dépense Claude {depense_courante():.3f} $ / {budget:.2f} $", flush=True)
            if recherche and raison.startswith("terminé"):                       # la phase payante ne démarre que si la lecture gratuite est allée à son terme
                raison, recherches, restants_recherche = phase_recherche(pool, f)
    except KeyboardInterrupt:
        raison = "arrêt demandé (Ctrl+C) : ce qui est traité est conservé, relancez la même commande pour reprendre"
    finally:
        CONFIG["relais"]["budget_claude_usd"] = budget_avant
        recherche_web.RW["plafond_par_lancement"], recherche_web.RW["recherches_par_question"] = plafond_avant, par_question_avant
        enregistrer_depense(depense_courante(), registre)
    resultats = [faits[u] for u in ordre if u in faits]
    depense = round(depense_courante(), 4)
    return {"resultats": resultats, "depense": depense, "fichier": ecrire_excel(resultats, depense, dossier, prefixe="a1b_chauds"), "traites": traites, "erreurs": erreurs,
            "restants": sum(1 for x in docs if cle(x) not in faits or faits[cle(x)].get("a_refaire")), "raison": raison, "total": len(docs), "budget": budget,
            "recherchees": recherches, "restants_recherche": restants_recherche, "recherche": recherche}


def texte(r: dict, diagnostic: bool = False) -> str:
    lignes = ["PILOTE A1b – DÉCIDEURS – SIMULATION (rien n'a été écrit dans la base ; totaux seulement, aucun nom)"]
    if "raison" in r:
        lignes[0] = "A1b – TOUS LES CHAUDS – SIMULATION (rien n'a été écrit dans la base ; totaux seulement, aucun nom)"
        lignes += [f"  Ce lancement : {r['traites']} établissements traités, {r['erreurs']} en erreur (refaits au prochain lancement) · restants à traiter : {r['restants']} sur {r['total']}",
                   f"  Fin : {r['raison']}", f"  Dépense Claude cumulée : {r['depense']:.3f} $ sur un plafond de {r['budget']:.2f} $" + (" (mesurée : relais + recherches web + jetons)" if r.get("recherche") else " (appels du relais seulement)")]
        if r.get("recherche"):
            lignes.append(f"  Recherche web : {r['recherchees']} établissement(s) recherché(s) pendant ce lancement · {r['restants_recherche']} restent à chercher")
    lignes += [f"  {k} : {v}" for k, v in resume(r["resultats"], r["depense"])]
    if diagnostic:
        lignes += ["", "DIAGNOSTIC PAGE PAR PAGE (aucun nom : adresses, tailles et totaux)"]
        for e in r["resultats"]:
            lignes.append(f"  {e['uai']} {e['nom'][:40]} – {e['motif'] or 'décideurs : ' + str(len(e['personnes']))}")
            lues = {pg["url"] for pg in e["pages_detail"]}
            if e.get("liens_candidats"):
                lignes.append("      liens candidats sur l'accueil (score | texte du lien | adresse) :")
                lignes += [f"        {sc} | {txt[:38]} | {l[:80]}" + ("  (lu)" if l in lues else "") for sc, txt, l in e["liens_candidats"][:10]]
            if e.get("liens_menu"):
                lignes.append("      autres liens du site vus sur l'accueil, sans mot-clé de fonction (texte | adresse) :")
                lignes += [f"        {txt[:38]} | {l[:80]}" for txt, l in e["liens_menu"][:20]]
            elif e.get("liens_candidats") is not None and e.get("pages_lues"):
                lignes.append("      aucun autre lien du site sur l'accueil : le menu est probablement fabriqué par JavaScript (invisible pour un programme)")
            lignes.append("      pages lues :")
            for pg in e["pages_detail"]:
                lignes.append(f"        niveau {pg.get('niveau', 1)} | {pg['url'][:80]} | texte {pg['caracteres']} car. | extrait envoyé {pg['extrait']} car. | IA : {pg['proposees']} proposées, {pg['gardees']} gardées"
                              + (" | second essai (modèle plus fort)" if pg["secours"] else ""))
    chemin = r["fichier"]
    try:
        chemin = Path(chemin).relative_to(RACINE).as_posix()
    except ValueError:
        pass
    lignes += ["", f"Excel de travail INTERNE (noms de personnes) : {chemin}", "  Ignoré par git (donnees/) : ne jamais le commiter, ni le partager.",
               "  Le texte des extraits a été envoyé aux fournisseurs d'IA du projet : à inscrire dans la vérification juridique."]
    return "\n".join(lignes)


if __name__ == "__main__":
    from outils import affichage
    parser = argparse.ArgumentParser(description="Pilote A1b : décideurs des établissements Chauds (simulation, rien n'est écrit dans la base).")
    parser.add_argument("--pilote", action="store_true", help="lancer le pilote (lecture seule)")
    parser.add_argument("--tous", action="store_true", help="TOUS les Chauds avec un site, par priorité et par lots, plafond de dépense cumulé, reprise après arrêt (lecture seule) ; avec --recherche : puis une recherche web payante, les plus vides d'abord")
    parser.add_argument("--budget", type=float, default=BUDGET_USD, help="avec --tous : dépense Claude maximale cumulée, en dollars (défaut 2) ; avec --recherche c'est la dépense RÉELLE (relais + recherches + jetons), arrêt à 95 %%")
    parser.add_argument("--lot", type=int, default=100, help="avec --tous : établissements par lot (défaut 100)")
    parser.add_argument("--paralleles", type=int, default=4, help="avec --tous : établissements lus en même temps (défaut 4)")
    parser.add_argument("--limite", type=int, help="avec --pilote : nombre total d'établissements (moitié collèges ou lycées, moitié supérieur) ; avec --tous : nombre maximal d'établissements de ce lancement")
    parser.add_argument("--secondaire", type=int, default=10)
    parser.add_argument("--superieur", type=int, default=10)
    parser.add_argument("--etablissement", nargs="+", metavar="UAI", help="des établissements précis (doivent être Chauds et avoir un site web)")
    parser.add_argument("--diagnostic", action="store_true", help="affiche, page par page, ce qui a été lu et envoyé à l'IA (aucun nom)")
    parser.add_argument("--recherche", action="store_true", help="recherche web (Claude) pour les établissements dont le site ne donne pas la direction ET la vie scolaire : 0,01 $ la recherche")
    parser.add_argument("--recherches", type=int, default=None, help="nombre maximal de recherches web pour ce lancement (pilote : 40 par défaut, soit 0,40 $ au plus ; avec --tous : le plafond en dollars --budget décide)")
    parser.add_argument("--recherches-par-etablissement", type=int, default=None, help="recherches web par établissement (config : 3 ; avec --tous --recherche : 1 par défaut, le choix du 24/11/2026)")
    parser.add_argument("--importer-linkedin", metavar="FICHIER", help="importe la saisie manuelle (feuille « LinkedIn à consulter ») d'un Excel d'A1b dans un NOUVEL Excel ; aucune requête réseau, rien dans MongoDB ni Odoo")
    parser.add_argument("--simulation", action="store_true", help="avec --importer-linkedin : totaux seulement, aucun fichier écrit")
    a = parser.parse_args()
    if a.importer_linkedin:
        from outils import decideurs_import
        print(affichage.pour_terminal(decideurs_import.texte(decideurs_import.importer(Path(a.importer_linkedin), simulation=a.simulation))))
    elif a.tous:
        print(affichage.pour_terminal(texte(lancer_tous(budget=a.budget, lot=a.lot, paralleles=a.paralleles, limite=a.limite, recherche=a.recherche, par_etablissement=a.recherches_par_etablissement,
                                                        recherches_max=a.recherches), diagnostic=a.diagnostic)))
    elif a.pilote:
        sec, sup = (math.ceil(a.limite / 2), a.limite - math.ceil(a.limite / 2)) if a.limite else (a.secondaire, a.superieur)
        print(affichage.pour_terminal(texte(lancer(secondaire=sec, superieur=sup, uai=a.etablissement, recherche=a.recherche, recherches_max=a.recherches if a.recherches is not None else 40,
                                                par_etablissement=a.recherches_par_etablissement), diagnostic=a.diagnostic)))
    else:
        parser.error("choisir --pilote, --tous ou --importer-linkedin")
