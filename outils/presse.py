"""
Sources de presse pour A2 : Google News RSS, Webz.io et Brave News, au même format.

  rechercher(requete, periode) -> [{titre, journal, domaine, lien, date, resume, site_journal, source_api}]
  etat_sources()               -> quelles sources ont été utilisées, sautées (pas de clé) ou en erreur

Chaque source est facultative (config a2.sources) ; une source sans clé ou en panne est sautée et signalée.
Chaque réponse est gardée en mémoire (a2.google_news.memoire_heures) : jamais deux fois la même requête.
Le « domaine » du journal (leprogres.fr) sert à compter les journaux différents, quelle que soit la source.
"""
from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from datetime import date, datetime, timedelta, timezone

import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlparse

import httpx
from bs4 import BeautifulSoup

from config import CONFIG, variable_env
from outils import google_news, memoire

S = CONFIG["a2"]["sources"]
DUREE = timedelta(hours=CONFIG["a2"]["google_news"]["memoire_heures"])
_etat = Counter()


_dernier = {}
_verrou = threading.Lock()
_ECHECS: Counter = Counter()                 # refus consécutifs par moteur
_SUSPENDUES: dict[str, float] = {}           # moteur -> instant (time.monotonic) de fin de suspension
_DEJA_SUSPENDUES: set[str] = set()           # moteurs suspendus au moins une fois pendant ce lancement
_COUPE = {"actif": False}                    # activé par la veille ; jamais pendant la collecte complète


def activer_coupe_circuit(actif: bool = True) -> None:
    _COUPE["actif"] = actif


def suspendues() -> list[str]:
    """Moteurs suspendus au moins une fois pendant ce lancement (pour le rapport du matin)."""
    return sorted(_DEJA_SUSPENDUES)


def reinitialiser_sources() -> None:
    _ECHECS.clear()
    _SUSPENDUES.clear()
    _DEJA_SUSPENDUES.clear()


class BudgetAtteint(Exception):
    """Plafond de dépense d'une source payante atteint : arrêt volontaire, pas une erreur."""


def _get(source: str, url: str, **options) -> httpx.Response:
    """Appel poli : pause entre deux appels de la même source ; « 429 trop de requêtes » -> attente puis réessai."""
    reglages = S[source]
    for essai in range(reglages.get("essais_429", 1) + 1):
        attente = reglages.get("pause_s", 0) - (time.monotonic() - _dernier.get(source, 0))
        if attente > 0:
            time.sleep(attente)
        _dernier[source] = time.monotonic()
        for coupure in range(CONFIG["a2"]["essais_reseau"] + 1):     # coupure réseau : on réessaie
            try:
                reponse = httpx.get(url, timeout=30, **options)
                break
            except httpx.TransportError:
                if coupure == CONFIG["a2"]["essais_reseau"]:
                    raise
                time.sleep(2 * (coupure + 1))
        if reponse.status_code not in (429, 503) or essai == reglages.get("essais_429", 1):
            reponse.raise_for_status()
            return reponse
        time.sleep(reglages.get("pause_s", 1) * 2 ** (essai + 1))
    return reponse


def domaine(url: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", (url or "").strip().lower()).split("/")[0]


def etat_sources() -> dict:
    return dict(_etat)


def _avec_memoire(source: str, requete: str, periode, appel) -> list[dict]:
    cle = f"{requete}|{periode}"
    garde = memoire.lire(source, cle, DUREE)
    if garde is not None:
        return garde["articles"]
    articles = appel()
    memoire.ecrire(source, cle, {"requete": requete, "periode": periode, "articles": articles})
    return articles


# ---------------------------------------------------------------------------
def _google(requete: str, periode) -> list[dict]:
    q = requete + (f" after:{periode[0]} before:{periode[1]}" if periode else "")
    articles = google_news.rechercher(q)
    return [{**a, "domaine": domaine(a.get("site_journal")), "source_api": "google_news"} for a in articles]


def _webz(requete: str, periode) -> list[dict]:
    r = S["webz"]
    if periode:                                      # l'offre gratuite ne remonte pas au-delà de r["jours"]
        return []
    mots = f'title:({requete})' if r["dans_le_titre"] else requete
    depuis = int((datetime.now(timezone.utc) - timedelta(days=r["jours"])).timestamp() * 1000)

    def appel():
        if _etat.get("webz : dépense $", 0) >= r["budget_usd"]:
            raise BudgetAtteint(f"budget Webz.io atteint ({r['budget_usd']} $ par lancement)")
        reponse = _get("webz", r["url"], params={
            "token": variable_env(r["cle_env"]), "q": f"{mots} {r['filtres']}", "sort": "relevancy",
            "ts": depuis, "format": "json", "size": r["taille"]})
        donnees = reponse.json()
        _etat["webz : dépense $"] = round(_etat.get("webz : dépense $", 0) + float(donnees.get("cost") or 0), 3)
        posts = donnees.get("posts", [])
        return [{"titre": (p.get("title") or "").strip(),
                 "journal": (p.get("thread") or {}).get("site_full") or (p.get("thread") or {}).get("site", ""),
                 "lien": p.get("url", ""), "date": (p.get("published") or "")[:10],
                 "resume": (p.get("text") or "")[: CONFIG["a2"]["longueur_texte"]],
                 "site_journal": "https://" + ((p.get("thread") or {}).get("site") or domaine(p.get("url", "")))}
                for p in posts]
    return [{**a, "domaine": domaine(a["site_journal"]), "source_api": "webz"}
            for a in _avec_memoire("webz", requete, periode, appel)]


def _brave(requete: str, periode) -> list[dict]:
    r = S["brave"]

    def appel():
        articles = []
        for page in range(r["pages"]):
            parametres = {"q": requete, "country": r["pays"], "search_lang": r["langue"], "count": r["par_page"],
                          "offset": page}
            if periode:
                parametres["freshness"] = f"{periode[0]}to{periode[1]}"
            reponse = _get("brave", r["url"], params=parametres,
                           headers={"X-Subscription-Token": variable_env(r["cle_env"]), "Accept": "application/json"})
            resultats = reponse.json().get("results", [])
            articles += [{"titre": (x.get("title") or "").strip(),
                          "journal": (x.get("meta_url") or {}).get("hostname", "") or domaine(x.get("url", "")),
                          "lien": x.get("url", ""), "date": (x.get("page_age") or "")[:10],
                          "resume": (x.get("description") or "")[: CONFIG["a2"]["longueur_texte"]],
                          "site_journal": "https://" + domaine(x.get("url", ""))} for x in resultats]
            if len(resultats) < r["par_page"]:
                break
        return articles
    return [{**a, "domaine": domaine(a["site_journal"]), "source_api": "brave"}
            for a in _avec_memoire("brave", requete, periode, appel)]


def _bing(requete: str, periode) -> list[dict]:
    """Bing News RSS (gratuit, sans clé). Pas de filtre de période : seulement les recherches sans période."""
    if periode:
        return []
    r = S["bing_news"]

    def appel():
        reponse = _get("bing_news", r["url"], params={"q": requete, **r["parametres"]},
                       headers={"User-Agent": "Mozilla/5.0 (NetEthic veille presse)"}, follow_redirects=True)
        articles = []
        try:
            racine = ET.fromstring(reponse.content) if reponse.content.strip() else None
        except ET.ParseError:                               # réponse vide ou illisible : aucun résultat
            racine = None
        if racine is None:
            raise ValueError("réponse Bing vide ou illisible")
        for item in racine.iter("item"):
            lien = (item.findtext("link") or "").strip()
            # lien Bing de redirection (…apiclick.aspx?…&url=https%3a%2f%2f…) -> vraie adresse de l'article
            vrai = parse_qs(urlparse(lien).query).get("url", [lien])[0]
            source = next((e.text for e in item if e.tag.lower().endswith("source") and e.text), "")
            try:
                jour = parsedate_to_datetime(item.findtext("pubDate") or "").date().isoformat()
            except (TypeError, ValueError):
                jour = ""
            articles.append({"titre": (item.findtext("title") or "").strip(), "journal": source.strip() or domaine(vrai),
                             "lien": vrai, "date": jour,
                             "resume": BeautifulSoup(item.findtext("description") or "", "html.parser").get_text(" ")[
                                 : CONFIG["a2"]["longueur_texte"]],
                             "site_journal": "https://" + domaine(vrai)})
        return articles
    return [{**a, "domaine": domaine(a["site_journal"]), "source_api": "bing_news"}
            for a in _avec_memoire("bing_news", requete, periode, appel)]


def _gdelt(requete: str, periode) -> list[dict]:
    """GDELT DOC 2.0 (gratuit, sans clé). « site:x » devient « domain:x ». Données depuis debut_donnees."""
    r = S["gdelt"]
    if (periode and periode[1] < r["debut_donnees"]) or ("site:" in requete and not r["sur_sites"]):
        return []
    # GDELT refuse apostrophes, parenthèses et mots trop courts : on nettoie la requête
    propre = re.sub(r"[’'`()\"«»:;,.!?]", " ", re.sub(r"\bsite:", "domain:", requete).replace("domain:", "domain§"))
    mots = " ".join(m.replace("domain§", "domain:") for m in propre.split()
                    if len(m) >= r["mot_min"] or m.startswith("domain§"))
    if not mots:
        return []

    def appel():
        parametres = {"query": f"{mots} {r['filtres']}", "mode": "ArtList", "format": "json", "maxrecords": r["max"],
                      "sort": "DateDesc"}
        if periode:
            debut = max(periode[0], r["debut_donnees"])
            parametres.update(startdatetime=debut.replace("-", "") + "000000",
                              enddatetime=periode[1].replace("-", "") + "235959")
        else:                                         # toute la période disponible
            parametres.update(startdatetime=r["debut_donnees"].replace("-", "") + "000000",
                              enddatetime=fin_des_periodes().strftime("%Y%m%d") + "235959")
        reponse = _get("gdelt", r["url"], params=parametres)
        try:
            donnees = reponse.json()
        except ValueError:                            # GDELT répond en texte quand la requête est refusée
            raise ValueError(reponse.text[:100])
        return [{"titre": (a.get("title") or "").strip(), "journal": a.get("domain", ""), "lien": a.get("url", ""),
                 "date": f"{a.get('seendate', '')[:4]}-{a.get('seendate', '')[4:6]}-{a.get('seendate', '')[6:8]}"
                 if a.get("seendate") else "", "resume": "", "site_journal": "https://" + (a.get("domain") or "")}
                for a in donnees.get("articles", [])]
    return [{**a, "domaine": domaine(a["site_journal"]), "source_api": "gdelt"}
            for a in _avec_memoire("gdelt", requete, periode, appel)]


SOURCES = {"google_news": _google, "bing_news": _bing, "gdelt": _gdelt, "webz": _webz, "brave": _brave}


def actives() -> list[str]:
    """Sources actives ET disposant de leur clé (Google News n'en a pas besoin)."""
    return [nom for nom, reglages in S.items() if reglages.get("actif")
            and (not reglages.get("cle_env") or variable_env(reglages["cle_env"]))]


def rechercher(requete: str, periode: tuple[str, str] | None = None, usage: str = "collecte") -> list[dict]:
    """usage « collecte » : toutes les sources sauf celles réservées à la 2e source (Webz.io) ;
    usage « seconde_source » : toutes les sources actives."""
    noms = [n for n in actives() if not (usage == "collecte" and S[n].get("usage") == "seconde_source")]

    def une_source(nom: str) -> list[dict]:
        cc = CONFIG["a2"]["coupe_circuit"]
        if _COUPE["actif"]:
            with _verrou:
                suspendue = time.monotonic() < _SUSPENDUES.get(nom, 0)
                if suspendue:
                    _etat[f"{nom} : requêtes sautées (moteur suspendu)"] += 1
            if suspendue:
                return []                                                    # le moteur refuse : on ne perd plus de temps à attendre
        try:
            trouves = SOURCES[nom](requete, periode)
            with _verrou:
                _etat[f"{nom} : requêtes"] += 1
                _etat[f"{nom} : articles"] += len(trouves)
                _ECHECS[nom] = 0
            return trouves
        except BudgetAtteint:
            with _verrou:
                _etat[f"{nom} : arrêts (budget atteint)"] += 1
        except (httpx.HTTPError, ValueError) as erreur:
            with _verrou:
                _etat[f"{nom} : erreurs"] += 1
                _etat[f"{nom} : dernière erreur = {type(erreur).__name__} {str(erreur)[:60]}"] = 1
                _ECHECS[nom] += 1
                if _COUPE["actif"] and _ECHECS[nom] >= cc["echecs_consecutifs"]:
                    _SUSPENDUES[nom] = time.monotonic() + 60 * cc["suspension_min"]
                    _DEJA_SUSPENDUES.add(nom)
                    _etat[f"{nom} : suspendu {cc['suspension_min']} min après {_ECHECS[nom]} refus de suite"] += 1
        return []

    # moteurs interrogés EN MÊME TEMPS : chacun garde sa propre pause (Google 1,5 s, GDELT 6 s...)
    with ThreadPoolExecutor(max_workers=max(len(noms), 1)) as groupe:
        return [a for liste in groupe.map(une_source, noms) for a in liste]


_ORDRE_FINESSE = {"annee": 1, "trimestre": 2, "mois": 3}


def fin_des_periodes() -> date:
    """Date de fin des périodes de recherche : celle du jour, SAUF si a2.periodes.fin_figee est renseignée.
    La fin des périodes fait partie de la clé de chaque recherche : avec la date du jour, la dernière période change de clé
    chaque jour, la mémoire ne la reconnaît plus et des milliers de recherches sont refaites en direct. Figer la date
    (celle de la dernière collecte complète) permet de relancer la collecte depuis la mémoire ; la veille quotidienne
    (--quotidien) couvre les jours récents."""
    figee = CONFIG["a2"]["periodes"].get("fin_figee")
    return date.fromisoformat(str(figee)) if figee else date.today()


def decouper(periode: tuple[str, str]) -> list[tuple[str, str]]:
    """Période « pleine » -> sous-périodes : plusieurs années -> années ; une année -> trimestres ;
    un trimestre -> mois (jusqu'à a2.periodes.finesse_max). [] si on ne peut pas découper plus finement.
    Les années ont le même format que periodes() avec pas_annees: 1 (les recherches déjà faites sont réutilisées)."""
    debut, fin = date.fromisoformat(periode[0]), date.fromisoformat(periode[1])
    aujourd_hui, limite = fin_des_periodes(), _ORDRE_FINESSE[CONFIG["a2"]["periodes"].get("finesse_max", "annee")]
    borne = lambda d: min(d, aujourd_hui, fin).isoformat()
    if fin.year > debut.year:
        return [(f"{a}-01-01", borne(date(a, 12, 31))) for a in range(debut.year, fin.year + 1)]
    duree = (fin - debut).days
    if duree > 100 and limite >= 2:
        mois_debut = [m for m in (1, 4, 7, 10) if date(debut.year, m, 1) <= fin]
    elif duree > 35 and limite >= 3:
        mois_debut = [m for m in range(debut.month, fin.month + 1)]
        pas = 1
    else:
        return []
    pas = 3 if duree > 100 else 1
    morceaux = []
    for m in mois_debut:
        fin_m = (date(debut.year + (m + pas - 1) // 12, (m + pas - 1) % 12 + 1, 1) - timedelta(days=1))
        if date(debut.year, m, 1) <= aujourd_hui:
            morceaux.append((date(debut.year, m, 1).isoformat(), borne(fin_m)))
    return morceaux if len(morceaux) > 1 else []


def periodes() -> list[tuple[str, str]]:
    """2006-2010, 2011-2015, ... jusqu'à aujourd'hui (a2.periodes)."""
    p = CONFIG["a2"]["periodes"]
    aujourd_hui = fin_des_periodes()
    return [(f"{debut}-01-01", min(date(debut + p["pas_annees"] - 1, 12, 31), aujourd_hui).isoformat())
            for debut in range(p["annee_debut"], aujourd_hui.year + 1, p["pas_annees"])]
