"""
Google News RSS (gratuit, sans clé) : titres d'articles de presse pour une requête.

  rechercher(requete) -> [{titre, journal, lien, date (AAAA-MM-JJ), resume}]

Service non officiel (pas de documentation publique de Google) : on reste poli (pause entre deux requêtes)
et chaque requête est gardée en mémoire (a2.google_news.memoire_heures) pour ne pas être relancée.
"""
import time
import xml.etree.ElementTree as ET
from datetime import timedelta
from email.utils import parsedate_to_datetime

import httpx
from bs4 import BeautifulSoup

from config import CONFIG
from outils import memoire

G = CONFIG["a2"]["google_news"]
_dernier_appel = {"t": 0.0}


def _telecharger(requete: str) -> bytes:
    attente = G["pause_s"] - (time.monotonic() - _dernier_appel["t"])
    if attente > 0:
        time.sleep(attente)
    _dernier_appel["t"] = time.monotonic()
    for essai in range(G.get("essais_surcharge", 0) + 1):
        reponse = httpx.get(G["url"], params={"q": requete, **G["parametres"]}, timeout=G["delai_s"],
                            follow_redirects=True, headers={"User-Agent": "Mozilla/5.0 (NetEthic veille presse)"})
        if reponse.status_code not in (429, 503) or essai == G.get("essais_surcharge", 0):
            break
        time.sleep(G.get("attente_surcharge_s", 30) * (essai + 1))   # Google surchargé : on patiente
        _dernier_appel["t"] = time.monotonic()
    reponse.raise_for_status()
    return reponse.content


def _lire_flux(xml: bytes) -> list[dict]:
    articles = []
    for item in ET.fromstring(xml).iter("item"):
        source = item.find("source")
        journal = (source.text or "").strip() if source is not None else ""
        titre = (item.findtext("title") or "").strip()
        if journal and titre.endswith(f" - {journal}"):           # Google ajoute « - Journal » au titre
            titre = titre[: -len(journal) - 3].strip()
        try:
            date = parsedate_to_datetime(item.findtext("pubDate") or "").date().isoformat()
        except (TypeError, ValueError):
            date = ""
        resume = BeautifulSoup(item.findtext("description") or "", "html.parser").get_text(" ").strip()
        articles.append({"titre": titre, "journal": journal, "lien": (item.findtext("link") or "").strip(),
                         "date": date, "resume": resume,
                         "site_journal": source.get("url", "") if source is not None else ""})
    return articles


def rechercher(requete: str) -> list[dict]:
    garde = memoire.lire("google_news", requete, timedelta(hours=G["memoire_heures"]))
    if garde is not None:
        return garde["articles"]
    articles = _lire_flux(_telecharger(requete))
    memoire.ecrire("google_news", requete, {"requete": requete, "articles": articles})
    return articles
