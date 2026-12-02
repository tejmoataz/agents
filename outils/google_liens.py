"""
Décodage des liens Google News (« news.google.com/rss/articles/… ») vers la VRAIE adresse de l'article.

Méthode reprise de la bibliothèque googlenewsdecoder (licence MIT, https://pypi.org/project/googlenewsdecoder/),
réécrite avec httpx seulement (sans selectolax, composant compilé que Windows peut bloquer) :
  1. lire la page /rss/articles/<id> pour obtenir la signature (data-n-a-sg) et l'horodatage (data-n-a-ts) ;
  2. envoyer ces valeurs à l'API « batchexecute » de Google News, qui renvoie l'adresse réelle.
Chaque adresse décodée est gardée en mémoire ; une pause sépare deux demandes (politesse envers Google).
"""
from __future__ import annotations

import json
import re
import threading
import time
from datetime import timedelta
from urllib.parse import quote, urljoin, urlparse

import httpx

from config import CONFIG
from outils import memoire

G = CONFIG["a2"]["google_liens"]
_SG = re.compile(r'data-n-a-sg="([^"]+)"')
_TS = re.compile(r'data-n-a-ts="([^"]+)"')
_URL_POST = "https://news.google.com/_/DotsSplashUi/data/batchexecute"
_CONTEXTE = [["X", "X", ["X", "X"], None, None, 1, 1, "FR:fr", None, 1, None, None, None, None, None, 0, 1],
             "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0]
_verrou, _dernier = threading.Lock(), {"t": 0.0}
_ENTETES = {"User-Agent": "Mozilla/5.0 (NetEthic veille presse)"}


def _pause() -> None:
    with _verrou:
        attente = G["pause_s"] - (time.monotonic() - _dernier["t"])
        _dernier["t"] = time.monotonic() + max(attente, 0)
    if attente > 0:
        time.sleep(attente)


def _identifiant(lien: str) -> str | None:
    morceaux = urlparse(lien).path.split("/")
    if urlparse(lien).hostname == "news.google.com" and len(morceaux) > 1 and morceaux[-2] in ("articles", "read"):
        return morceaux[-1] or None
    return None


def _signature(ident: str, client: httpx.Client) -> tuple[str, str] | None:
    adresse = f"https://news.google.com/rss/articles/{ident}?hl=fr&gl=FR&ceid=FR%3Afr"
    for _ in range(3):                                   # Google peut rediriger vers une autre page Google
        _pause()
        reponse = client.get(adresse, follow_redirects=False)
        if not reponse.is_redirect:
            break
        suivante = urljoin(adresse, reponse.headers.get("location", ""))
        if urlparse(suivante).hostname != "news.google.com":
            return None
        adresse = suivante
    if not reponse.is_success:
        return None
    sg, ts = _SG.search(reponse.text), _TS.search(reponse.text)
    return (sg.group(1), ts.group(1)) if sg and ts else None


def _decoder_signe(ident: str, sg: str, ts: str, client: httpx.Client) -> str | None:
    interne = ["garturlreq", _CONTEXTE, ident, int(ts) if ts.isdigit() else ts, sg]
    corps = json.dumps([[["Fbv4je", json.dumps(interne, separators=(",", ":")), None, "1"]]], separators=(",", ":"))
    _pause()
    reponse = client.post(_URL_POST, content=f"f.req={quote(corps)}",
                          headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
    reponse.raise_for_status()
    texte = reponse.text.split("\n\n", 1)[-1].lstrip()
    if texte.startswith(")]}'"):
        texte = texte.split("\n", 1)[1] if "\n" in texte else texte[4:]
    for ligne in json.loads(texte):
        if isinstance(ligne, list) and len(ligne) >= 3 and (ligne[0] == "wrb.fr" or ligne[1] == "Fbv4je"):
            contenu = json.loads(ligne[2]) if isinstance(ligne[2], str) else ligne[2]
            if isinstance(contenu, list) and contenu and contenu[0] == "garturlres":
                return contenu[1]
    return None


def adresse_reelle(lien: str) -> str | None:
    """Vraie adresse d'un lien Google News (None si ce n'est pas un lien Google News ou en cas d'échec)."""
    ident = _identifiant(lien)
    if not ident or not G["actif"]:
        return None
    duree = timedelta(hours=CONFIG["a2"]["google_news"]["memoire_heures"] * 12)   # une adresse ne change pas
    garde = memoire.lire("google_liens", ident, duree)
    if garde is not None:
        return garde["url"] or None
    try:
        with httpx.Client(timeout=20, headers=_ENTETES) as client:
            signe = _signature(ident, client)
            url = _decoder_signe(ident, *signe, client) if signe else None
    except (httpx.HTTPError, ValueError, json.JSONDecodeError, IndexError, TypeError):
        return None                                      # pas mémorisé : sera retenté plus tard
    memoire.ecrire("google_liens", ident, {"url": url or ""})
    return url


def depuis_memoire(lien: str) -> str:
    """Vraie adresse si elle est déjà en mémoire (aucune demande à Google), sinon le lien tel quel."""
    ident = _identifiant(lien)
    if not ident:
        return lien
    garde = memoire.lire("google_liens", ident, timedelta(days=3650))
    return (garde or {}).get("url") or lien


def lisible(lien: str) -> str:
    """Vraie adresse : mémoire d'abord, sinon décodage (2 demandes à Google) ; le lien tel quel en cas d'échec."""
    return depuis_memoire(lien) if depuis_memoire(lien) != lien else (adresse_reelle(lien) or lien)
