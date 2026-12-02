"""
A2 – Tièdes trouvés sur le SITE OFFICIEL des établissements (en plus de la presse).

Pour chaque établissement du périmètre qui a un site : page d'accueil -> liens qui parlent de harcèlement,
pHARe, ambassadeurs, vie scolaire, bien-être, prévention -> lecture (pages_max_par_site au plus, robots.txt
respecté) -> le LLM (Groq d'abord) vérifie qu'il s'agit d'une ACTION de cet établissement -> fait de nature
« action » (Tiède – prévention), avec le lien de la page comme preuve.
Le site de l'établissement ne sert JAMAIS de preuve pour un Chaud (seulement pour ses actions de prévention).
Tout est en mémoire (un établissement déjà visité n'est pas revisité avant memoire_heures).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from string import Template
from urllib.parse import urljoin, urlparse

import httpx
import pandas as pd
from bs4 import BeautifulSoup
from pydantic import BaseModel

from config import CONFIG, RACINE
from outils import llm, memoire, recherche_chauds as rc, recherche_web, referentiel
from outils.referentiel import cle_un

S = CONFIG["a2"]["sites_officiels"]
_ENTETES = {"User-Agent": "Mozilla/5.0 (NetEthic veille prevention)"}


class Lecture(BaseModel):
    action: str = "non"
    resume: str | None = None
    date: str | None = None
    raison: str = ""


def _liens(site: str) -> list[tuple[str, str]]:
    """(adresse, texte du lien) des pages du même site qui parlent du sujet, les plus parlantes d'abord."""
    if not rc._lecture_autorisee(site):
        return []
    reponse = httpx.get(site, timeout=S["delai_s"], follow_redirects=True, headers=_ENTETES)
    if reponse.status_code != 200 or "html" not in reponse.headers.get("content-type", ""):
        return []
    domaine = urlparse(str(reponse.url)).netloc.removeprefix("www.")
    trouves = {}
    for a in BeautifulSoup(reponse.text, "html.parser").find_all("a", href=True):
        adresse = urljoin(str(reponse.url), a["href"]).split("#")[0]
        if urlparse(adresse).netloc.removeprefix("www.") != domaine or adresse in trouves:
            continue
        cle = cle_un(f"{a.get_text(' ')} {urlparse(adresse).path.replace('-', ' ').replace('_', ' ')}")
        poids = sum(2 if m in S["mots_forts"] else 1 for m in S["mots_liens"] if m in cle)
        if poids:
            trouves[adresse] = (poids, a.get_text(" ").strip()[:80])
    ordre = sorted(trouves.items(), key=lambda x: -x[1][0])
    return [(adresse, texte) for adresse, (_, texte) in ordre[: S["pages_max_par_site"]]]


def _lire(page: str, etab: dict) -> dict | None:
    if not rc._lecture_autorisee(page):
        return None
    texte = recherche_web.lire_page(page)[: S["longueur"]]
    if not any(m in cle_un(texte) for m in S["mots_page"]):      # la page ne parle pas du sujet : rien à demander
        return None
    consignes = (RACINE / "prompts" / "verification_site.md").read_text(encoding="utf-8")
    contenu = f"ÉTABLISSEMENT : {etab['nom']} ({etab.get('ville', '')})\nPAGE : {page}\nTEXTE : {texte}"
    try:
        v = llm.appeler_llm("verification_site", [{"role": "user", "content": contenu}], systeme=consignes,
                            schema=Lecture).donnees
    except llm.EchecLLM:
        return None
    if v.action != "oui":
        return None
    jour = v.date if v.date and len(v.date) == 10 and v.date[:4].isdigit() else date.today().isoformat()
    return {"page": page, "resume": (v.resume or "")[:400], "date": jour, "raison": v.raison[:300]}


def _visiter(etab: dict) -> list[dict]:
    duree = timedelta(hours=CONFIG["a2"]["google_news"]["memoire_heures"])
    garde = memoire.lire("sites_officiels_v1", etab["uai"], duree)
    if garde is not None:
        return garde["actions"]
    if memoire.lire("sites_officiels_echecs", etab["uai"], timedelta(days=S.get("echec_jours", 7))) is not None:
        return []                                         # en panne il y a moins de 7 jours : pas de nouvel essai
    try:
        actions = [a for page, _ in _liens(etab["site_web"]) if (a := _lire(page, etab))]
    except Exception:                                    # site en panne, lent, illisible : retenté dans 7 jours
        memoire.ecrire("sites_officiels_echecs", etab["uai"], {"echec": True})
        return []
    memoire.ecrire("sites_officiels_v1", etab["uai"], {"actions": actions})
    return actions


def _lignes(etab: dict, actions: list[dict]) -> list[dict]:
    return [{"uai": etab["uai"], "nom_base": etab["nom"], "ville_base": etab.get("ville", ""),
             "departement_base": etab.get("departement", ""), "type_base": etab.get("type", ""),
             "secteur": str(etab.get("secteur") or "").capitalize(), "etablissement": etab["nom"],
             "commune": etab.get("ville", ""), "departement": etab.get("departement", ""),
             "rattachement": "rattaché (site officiel)", "nature": "action", "type_fait": rc.ACTION,
             "relation": rc.NON_PRECISE, "verdict": "oui", "desaccord": "", "titre": f"Site officiel : {a['page']}",
             "lien": a["page"], "journal": "Site officiel", "domaine": urlparse(a["page"]).netloc.removeprefix("www."),
             "date": a["date"], "resume_fait": a["resume"], "raison_verification": a["raison"],
             "cle_titre": cle_un(a["page"]), "candidats": ""} for a in actions]


def chercher_un(etab: dict) -> pd.DataFrame:
    """Le site officiel d'UN établissement (fiche à la demande)."""
    if not S["actif"] or not etab.get("site_web"):
        return pd.DataFrame()
    return pd.DataFrame(_lignes(etab, _visiter(etab)))


def chercher(departements: list[str]) -> pd.DataFrame:
    """Actions de prévention trouvées sur les sites officiels des établissements de ces départements."""
    if not S["actif"]:
        return pd.DataFrame()
    voulus = {cle_un(rc.nom_departement(d)) for d in departements}
    etabs = [e for e in referentiel.collection().find(
                 {"dans_perimetre": True, "site_web": {"$nin": ["", None]}},
                 {"uai": 1, "nom": 1, "ville": 1, "departement": 1, "type": 1, "secteur": 1, "site_web": 1})
             if cle_un(rc.nom_departement(e.get("departement", ""))) in voulus][: S["max_sites"]]
    lignes = []
    with ThreadPoolExecutor(max_workers=S["paralleles"]) as groupe:
        for n, (etab, actions) in enumerate(zip(etabs, groupe.map(_visiter, etabs)), start=1):
            if n % 20 == 0 or n == len(etabs):
                print(f"  sites officiels (Tièdes) : {n}/{len(etabs)}, actions trouvées {len(lignes)}", end="\r", flush=True)
            lignes += _lignes(etab, actions)
    print()
    return pd.DataFrame(lignes)
