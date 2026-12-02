"""Diagnostic GRATUIT et en lecture seule, avant de changer quoi que ce soit au programme :
  --archives : les sites que ce poste n'arrive pas à ouvrir ont-ils des COPIES publiques dans Common Crawl (déjà utilisé par A1a), et ces copies contiennent-elles des fonctions de direction, de CPE ou de
               vie scolaire ? Les copies viennent d'ailleurs que de votre connexion ; leur date de capture dit si l'information est récente.
  --mentions : les pages « mentions légales » des sites lisibles où personne n'a été trouvé nomment-elles le « directeur de la publication », et écrivent-elles sa fonction (proviseur, principal,
               chef d'établissement) ? Sans la fonction écrite, un nom seul ne prouve pas qu'il s'agit du chef d'établissement.

    python -m outils.diagnostic_acces --archives [--n 50]
    python -m outils.diagnostic_acces --mentions [--n 60]

Lit le fichier d'état de la campagne (donnees/a1b/etat_chauds.jsonl). N'écrit AUCUN fichier, n'appelle AUCUNE IA, ne dépense RIEN, ne touche ni MongoDB ni Odoo. Affiche des totaux : jamais de nom."""
from __future__ import annotations

import argparse
import json
import math
import random
import re
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from outils import contacts_site, decideurs, decouverte_sites

PAGES_A_LIRE = 5                                   # pages archivées lues par site (les plus utiles d'abord)
ATTENTES = (3, 8, 20)                              # secondes avant chaque nouvel essai quand l'index Common Crawl est occupé (3 réessais)
PANNES = (429, 500, 502, 503, 504)                 # réponses « occupé » ou « en panne » : on réessaie
ECHECS_DE_SUITE = 5                                # après 5 sites de suite sans réponse de l'index, le test s'arrête : le résultat ne serait pas représentatif
CRAWLS = 3                                         # collectes Common Crawl essayées, de la plus récente à la plus ancienne
UTILE = re.compile(r"equipe|[ée]quipe|direction|vie[-_ ]?scolaire|administration|organigramme|personnel|cpe|contact|mentions|presentation|pr[ée]sentation|etablissement|[ée]tablissement", re.I)
FAMILLE_ACADEMIE = re.compile(r"(^|\.)ac-[a-z\-]+\.fr$|education\.gouv|toutatice|(^|\.)ent\.|e-lyco|mon-ent|eclat-bfc|arsene|cybercolleges|monlycee|netocentre|ecollege|enthdf|leia\.corsica|savoirsnumeriques")
PAGE_LEGALE = re.compile(r"mentions?[-_ ]?l[ée]gales?|informations?[-_ ]?l[ée]gales?|\bmentions\b|\blegal\b|cgu", re.I)
PUBLICATION = re.compile(r"(?:directeur|directrice|directeur\(trice\)|responsable)\s+(?:de\s+la\s+|de\s+)?publication\s*(?:du site)?\s*[:\-–]?\s*(.{0,140})", re.I)
FONCTION_CHEF = re.compile(r"proviseure?|principale?\b|chef d.[ée]tablissement|directeur d.[ée]tablissement|directrice d.[ée]tablissement|directeur du (?:lyc[ée]e|coll[èe]ge)|directrice du (?:lyc[ée]e|coll[èe]ge)", re.I)
INSTITUTION = re.compile(r"recteur|rectrice|rectorat|acad[ée]mie|\bdane\b|inspect|ministre|minist[èe]re|conseil r[ée]gional|conseil d[ée]partemental|r[ée]gion\b", re.I)
NOM = re.compile(r"(?:M\.|Mme|Mlle|Madame|Monsieur)\s+[A-ZÉÈÀÂÎÔÛ][\w'’\-]+(?:\s+[A-ZÉÈÀÂÎÔÛ][\w'’\-]+){0,3}|[A-ZÉÈÀÂÎÔÛ][a-zéèàâîôûç'’\-]+\s+[A-ZÉÈÀÂÎÔÛ][A-ZÉÈÀÂÎÔÛa-zéèàâîôûç'’\-]{2,}")


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 1.0)
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    marge = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return (max(0.0, centre - marge), min(1.0, centre + marge))


def _hote(url: str) -> str:
    return urlparse(str(url or "").strip()).netloc.lower().removeprefix("www.")


def famille(url: str) -> str:
    return "académie / ENT" if FAMILLE_ACADEMIE.search(_hote(url)) else "domaine propre de l'école"


def echantillon(etat: Path, condition, n: int, graine: int = 2026) -> tuple[list[dict], int]:
    """(n établissements tirés au hasard parmi ceux qui répondent à `condition`, effectif total)."""
    resultats = [r for r in decideurs.lire_etat(Path(etat)).values() if condition(r) and r.get("site")]
    resultats.sort(key=lambda r: str(r["uai"]))
    random.Random(graine).shuffle(resultats)
    return resultats[:n], len(resultats)


def illisible(r: dict) -> bool:
    return str(r.get("motif", "")).startswith("site illisible")


def lisible_sans_personne(r: dict) -> bool:
    return r.get("pages_lues", 0) > 0 and not r.get("personnes")


# ---------------------------------------------------------------------------
# 1. Copies publiques (Common Crawl)
# ---------------------------------------------------------------------------
def crawls_recents(client, combien: int = CRAWLS) -> list[tuple[str, str]]:
    reponse = client.get(decouverte_sites.INDEX, headers=decouverte_sites.ENTETES, timeout=60)
    if reponse.status_code != 200:
        raise decouverte_sites.DecouverteErreur(f"Common Crawl n'a pas répondu (code {reponse.status_code}).")
    return [(c["id"], c["cdx-api"]) for c in reponse.json()[:combien]]


def captures_hote(hote: str, cdx_api: str, client, limite: int = 300, attentes: tuple = ATTENTES, dormir=time.sleep) -> list[dict]:
    """Pages HTML archivées (code 200) de CE site précisément (pas de ses voisins sur une plateforme partagée). L'index de Common Crawl est souvent occupé : jusqu'à 3 réessais avec attente."""
    derniere = ""
    for attente in (0,) + tuple(attentes):
        if attente:
            dormir(attente)
        try:
            reponse = client.get(cdx_api, params={"url": hote, "matchType": "host", "output": "json", "limit": limite, "filter": ["status:200", "mime:text/html"],
                                                  "fl": "url,filename,offset,length,timestamp"}, headers=decouverte_sites.ENTETES, timeout=120)
        except (httpx.TimeoutException, httpx.TransportError) as erreur:
            derniere = type(erreur).__name__
            continue
        if reponse.status_code == 404:
            return []
        if reponse.status_code in PANNES:
            derniere = f"code {reponse.status_code}"
            continue
        if reponse.status_code != 200:
            raise decouverte_sites.DecouverteErreur(f"index Common Crawl : code {reponse.status_code}")
        captures = []
        for ligne in reponse.text.splitlines():
            try:
                c = json.loads(ligne)
            except ValueError:
                continue
            if isinstance(c, dict) and "filename" in c:
                captures.append(c)
        return captures
    raise decouverte_sites.DecouverteErreur(f"index Common Crawl indisponible ({derniere}) après {len(attentes) + 1} essais")


def pages_utiles(captures: list[dict], maximum: int = PAGES_A_LIRE) -> list[dict]:
    uniques: dict[str, dict] = {}
    for c in captures:
        if c["url"] not in uniques or c["timestamp"] > uniques[c["url"]]["timestamp"]:
            uniques[c["url"]] = c
    accueil = [c for c in uniques.values() if urlparse(c["url"]).path in ("", "/", "/index.html", "/index.php")]
    autres = sorted((c for c in uniques.values() if c not in accueil and UTILE.search(c["url"])), key=lambda c: (-len(UTILE.findall(c["url"])), len(c["url"])))
    return (accueil[:1] + autres)[:maximum]


def diagnostic_archives(etat: Path, n: int = 50, graine: int = 2026, client=None, pause: float = 1.0, aujourdhui: datetime | None = None, attentes: tuple = ATTENTES) -> dict:
    client = client or httpx.Client(follow_redirects=True)
    aujourdhui = aujourdhui or datetime.now()
    cibles, total = echantillon(etat, illisible, n, graine)
    if not cibles:
        raise ValueError("Aucun site illisible dans le fichier d'état : rien à tester.")
    crawls = crawls_recents(client)
    bilan = {"illisibles": total, "demandes": len(cibles), "testes": 0, "avec_copie": 0, "recentes_12_mois": 0, "avec_page_lisible": 0, "avec_fonctions": 0, "erreurs": 0, "pages_en_erreur": 0,
             "causes": Counter(), "interrompu": False, "crawls": [c for c, _ in crawls], "par_famille": {}}
    de_suite = 0
    for r in cibles:
        bilan["testes"] += 1
        fam = bilan["par_famille"].setdefault(famille(r["site"]), {"testes": 0, "avec_fonctions": 0})
        fam["testes"] += 1
        try:
            hote = urlparse(contacts_site._normaliser(r["site"])).netloc.lower()
            caps = []
            for h in dict.fromkeys([hote, hote.removeprefix("www."), "www." + hote.removeprefix("www.")]):
                for _, api in crawls:
                    caps = captures_hote(h, api, client, attentes=attentes)
                    time.sleep(pause)
                    if caps:
                        break
                if caps:
                    break
            de_suite = 0
            if not caps:
                continue
            bilan["avec_copie"] += 1
            recente = max(datetime.strptime(c["timestamp"][:8], "%Y%m%d") for c in caps)
            bilan["recentes_12_mois"] += int((aujourdhui - recente).days <= 365)
            lues, fonctions = 0, False
            for c in pages_utiles(caps):
                try:
                    html = decouverte_sites.lire_capture(c, client)
                except Exception:
                    bilan["pages_en_erreur"] += 1
                    continue
                finally:
                    time.sleep(pause)
                if not html:
                    continue
                lues += 1
                fonctions = fonctions or bool(decideurs.extraits(decideurs.texte_balise(html), r.get("type") in decideurs.SUPERIEUR))
            bilan["avec_page_lisible"] += int(lues > 0)
            bilan["avec_fonctions"] += int(fonctions)
            fam["avec_fonctions"] += int(fonctions)
        except Exception as erreur:
            bilan["erreurs"] += 1
            bilan["causes"][f"{type(erreur).__name__} : {str(erreur)[:70]}"] += 1
            de_suite += int(isinstance(erreur, decouverte_sites.DecouverteErreur))
            if de_suite >= ECHECS_DE_SUITE:
                bilan["interrompu"] = True
                break
    return bilan


def fiable(b: dict) -> bool:
    """Le test n'est représentatif que s'il n'a pas été interrompu et si moins d'un site sur cinq est en erreur."""
    return not b["interrompu"] and b["erreurs"] <= 0.2 * b["testes"]


def texte_archives(b: dict) -> str:
    def pc(k, n=None):
        return f"{100 * k / (n or b['testes']):.0f} %"
    lignes = ["DIAGNOSTIC D'ACCÈS – copies publiques (Common Crawl) · gratuit, lecture seule, aucun nom",
              f"  Sites illisibles depuis ce poste (campagne) : {b['illisibles']} · testés : {b['testes']} sur {b['demandes']} demandés · collectes essayées : {', '.join(b['crawls'])}"]
    if not fiable(b):
        lignes.append(f"  ⚠ RÉSULTAT NON FIABLE : {b['erreurs']} site(s) sur {b['testes']} en erreur" + (" ; le test s'est ARRÊTÉ car l'index de Common Crawl ne répond pas" if b["interrompu"] else "")
                      + ". Ce n'est PAS la preuve que les copies n'existent pas. Réessayez plus tard (le soir ou le week-end, l'index est moins occupé), avec --n 20.")
    lignes += [f"  Avec au moins une page archivée : {b['avec_copie']} ({pc(b['avec_copie'])}) · dont capturée il y a moins de 12 mois : {b['recentes_12_mois']}",
               f"  Avec au moins une page archivée lisible : {b['avec_page_lisible']} ({pc(b['avec_page_lisible'])})",
               f"  Avec une page qui écrit une fonction cible (direction, adjoint, CPE, vie scolaire, référent) : {b['avec_fonctions']} ({pc(b['avec_fonctions'])})"]
    if fiable(b):
        bas, haut = wilson(b["avec_fonctions"], b["testes"])
        lignes.append(f"  → estimation sur les {b['illisibles']} sites illisibles : entre {round(b['illisibles'] * bas)} et {round(b['illisibles'] * haut)} pourraient être lus autrement (intervalle à 95 %)")
    else:
        lignes.append("  → estimation impossible tant que le test n'est pas fiable")
    for fam, d in sorted(b["par_famille"].items()):
        lignes.append(f"     {fam} : {d['avec_fonctions']} sur {d['testes']} avec fonctions")
    if b["erreurs"] or b["pages_en_erreur"]:
        lignes.append(f"  Erreurs : {b['erreurs']} site(s) · {b['pages_en_erreur']} page(s) archivée(s) non lues" + (" · causes : " + " | ".join(f"{n} × {c}" for c, n in b["causes"].most_common(3)) if b["causes"] else ""))
    return "\n".join(lignes)


# ---------------------------------------------------------------------------
# 2. Pages « mentions légales »
# ---------------------------------------------------------------------------
def page_mentions(html: str, base: str) -> str | None:
    """L'adresse de la page de mentions légales du MÊME site, si l'accueil y renvoie."""
    hote = urlparse(base).netloc.lower().removeprefix("www.")
    for lien in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        adresse = urljoin(base, lien["href"])
        if urlparse(adresse).netloc.lower().removeprefix("www.") == hote and (PAGE_LEGALE.search(lien.get_text(" ", strip=True)) or PAGE_LEGALE.search(urlparse(adresse).path)):
            return adresse.split("#")[0]
    return None


def lire_publication(texte: str) -> dict:
    """Ce que dit la page sur le responsable de la publication."""
    m = PUBLICATION.search(texte)
    if not m:
        return {"mention": False, "nom": False, "fonction_chef": False, "institution": False}
    fenetre = m.group(1)
    sans_article = re.sub(r"\b(?:Le|La|Les)\s+", "", fenetre)                       # « Le Recteur » n'est pas le nom d'une personne
    nom, chef, inst = bool(NOM.search(sans_article)), bool(FONCTION_CHEF.search(fenetre)), bool(INSTITUTION.search(fenetre))
    return {"mention": True, "nom": nom, "fonction_chef": nom and chef, "institution": inst and not chef}


def diagnostic_mentions(etat: Path, n: int = 60, graine: int = 2026, telecharger=None, pause: float = 0.5) -> dict:
    telecharger = telecharger or contacts_site._telecharger
    cibles, total = echantillon(etat, lisible_sans_personne, n, graine)
    if not cibles:
        raise ValueError("Aucun site lisible sans personne dans le fichier d'état : rien à tester.")
    bilan = {"sans_personne": total, "testes": len(cibles), "accueil_lu": 0, "page_trouvee": 0, "page_lue": 0, "mention": 0, "nom": 0, "fonction_chef": 0, "institution": 0, "erreurs": 0}
    for r in cibles:
        try:
            base = contacts_site._normaliser(r["site"])
            accueil = telecharger(base)
            time.sleep(pause)
            if not accueil:
                continue
            bilan["accueil_lu"] += 1
            adresse = page_mentions(accueil, base)
            if not adresse:
                continue
            bilan["page_trouvee"] += 1
            html = telecharger(adresse)
            time.sleep(pause)
            if not html:
                continue
            bilan["page_lue"] += 1
            lu = lire_publication(decideurs.texte_balise(html))
            for cle in ("mention", "nom", "fonction_chef", "institution"):
                bilan[cle] += int(lu[cle])
        except Exception:
            bilan["erreurs"] += 1
    return bilan


def texte_mentions(b: dict) -> str:
    lignes = ["DIAGNOSTIC D'ACCÈS – pages « mentions légales » · gratuit, lecture seule, aucun nom",
              f"  Sites lisibles où personne n'a été trouvé : {b['sans_personne']} · testés au hasard : {b['testes']}",
              f"  Accueil lu : {b['accueil_lu']} · page de mentions légales trouvée : {b['page_trouvee']} · lue : {b['page_lue']}",
              f"  Elle parle d'un responsable de la publication : {b['mention']} · avec un nom : {b['nom']}",
              f"  → avec un nom ET la fonction de chef d'établissement écrite (proviseur, principal…) : {b['fonction_chef']}  (seuls ces cas prouvent qu'il s'agit du chef d'établissement)",
              f"  → renvoie à une institution (recteur, académie, région…) : {b['institution']}  (ce n'est pas le chef d'établissement)"]
    if b["page_lue"]:
        bas, haut = wilson(b["fonction_chef"], b["testes"])
        lignes.append(f"  → estimation sur les {b['sans_personne']} sites : entre {round(b['sans_personne'] * bas)} et {round(b['sans_personne'] * haut)} chefs d'établissement trouvables ainsi (intervalle à 95 %)")
    if b["erreurs"]:
        lignes.append(f"  Sites en erreur pendant le test : {b['erreurs']}")
    return "\n".join(lignes)


def main() -> None:
    parser = argparse.ArgumentParser(description="Diagnostic gratuit et en lecture seule : copies publiques des sites illisibles, pages de mentions légales.")
    parser.add_argument("--archives", action="store_true", help="les sites illisibles ont-ils des copies publiques (Common Crawl) lisibles ?")
    parser.add_argument("--mentions", action="store_true", help="les pages de mentions légales nomment-elles le chef d'établissement ?")
    parser.add_argument("--n", type=int, default=None, help="nombre de sites testés (défaut 50 pour --archives, 60 pour --mentions ; essayez --n 20 d'abord)")
    parser.add_argument("--graine", type=int, default=2026, help="graine du tirage au sort (même graine = mêmes sites)")
    parser.add_argument("--fichier-etat", default=None, help="fichier d'état de la campagne (défaut : donnees/a1b/etat_chauds.jsonl)")
    a = parser.parse_args()
    etat = Path(a.fichier_etat) if a.fichier_etat else decideurs.ETAT
    try:
        if not etat.exists():
            raise ValueError(f"Fichier d'état introuvable : {etat} (il est écrit par python -m outils.decideurs --tous)")
        if a.archives:
            print(texte_archives(diagnostic_archives(etat, a.n or 50, a.graine)))
        elif a.mentions:
            print(texte_mentions(diagnostic_mentions(etat, a.n or 60, a.graine)))
        else:
            parser.error("choisissez --archives ou --mentions")
    except (ValueError, decouverte_sites.DecouverteErreur) as erreur:
        raise SystemExit(f"Refusé : {erreur}")


if __name__ == "__main__":
    main()
