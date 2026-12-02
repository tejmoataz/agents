"""Accroches PERSONNALISÉES : ce que le site de chaque établissement Chaud dit de son engagement contre le harcèlement, avec la page et la phrase qui le prouvent. Sans IA, sans aucune dépense.

Le message d'A4 peut alors commencer comme vous le faisiez à la main : « J'ai découvert sur votre site l'engagement de vos élèves ambassadeurs et de vos équipes dans la lutte contre le harcèlement. »
Une accroche n'est utilisée QUE si le code l'a vue sur une page lue ; la preuve (page, phrase, date) est gardée pour que vous puissiez la vérifier. Rien n'est jamais déduit ni inventé.

Trois classes, de la plus précise à la plus large :
  ambassadeurs   le site parle d'élèves ambassadeurs (ou d'ambassadeurs) contre le harcèlement
  phare          le site cite le programme pHARe de lutte contre le harcèlement
  prevention     une PAGE DÉDIÉE du site (liée depuis l'accueil) traite de harcèlement / prévention, avec au moins 3 mentions : un simple bandeau « 3018 » ou « non au harcèlement » ne suffit pas

    python -m outils.accroches                      SIMULATION : lit les sites des Chauds, n'écrit rien
    python -m outils.accroches --ecrire             écrit (journal d'abord, annulable avec python -m outils.decideurs_mongo --annuler LOT --confirmer)
    python -m outils.accroches --limite 100         seulement 100 établissements (pour essayer, ou par lots de nuit)
    python -m outils.accroches --uai 0020050U       seulement ceux-là ; --refaire : relit aussi ceux déjà lus

Un site lu n'est relu qu'au bout de 180 jours ; un site illisible est retenté, 3 essais au plus. Ne fait que LIRE la collection des établissements. Sites lus poliment (robots.txt, une page à la fois par site)."""
from __future__ import annotations

import argparse
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urldefrag, urljoin

from bs4 import BeautifulSoup

from outils import affichage, contacts_site, decideurs, referentiel
from outils import decideurs_mongo as mongo

PAGES_MAX = 5                         # l'accueil + 4 pages au plus
TENTATIVES_MAX = 3
PARALLELES = 3
VALIDITE_JOURS = 180                  # au-delà, l'accroche n'est plus utilisée et le site peut être relu
CLASSES = ("ambassadeurs", "phare", "prevention")         # de la plus précise à la plus large
LIENS_PREVENTION = re.compile(r"harc[eè]l|phare|ambassad|pr[ée]vention|climat[- ]scolaire|bien[- ]?[êe]tre|m[ée]diation|cyber", re.I)
FICHIERS = re.compile(r"\.(?:pdf|jpe?g|png|gif|docx?|xlsx?|pptx?|zip|mp[34])(?:\?|$)", re.I)
AMBASSADEURS = re.compile(r"ambassadeurs?[^.\n]{0,80}harc[eè]l|harc[eè]l[^.\n]{0,80}ambassadeurs?|ambassadeurs?\s+(?:anti|contre)[- ]?harc", re.I)
PHARE_PROGRAMME = re.compile(r"\bphare\b[^.\n]{0,120}harc[eè]l|harc[eè]l[^.\n]{0,120}\bphare\b", re.I)
PHARE_ECRIT = re.compile(r"\bpHARe\b")
HARCELEMENT = re.compile(r"harc[eè]l", re.I)


BLOCS = ["p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "br", "tr", "td", "th", "section", "article", "header", "footer", "nav", "main", "aside", "table", "blockquote"]


def _texte(html: str) -> str:
    """Le texte de la page : une ligne par bloc (titre, paragraphe, élément de liste), pour qu'une phrase ne mélange jamais deux blocs."""
    soupe = BeautifulSoup(html, "html.parser")
    for balise in soupe(["script", "style", "noscript"]):
        balise.decompose()
    for bloc in soupe.find_all(BLOCS):
        bloc.insert_before("\n")
        bloc.insert_after("\n")
    texte = re.sub(r"[ \t\r\f\v]+", " ", soupe.get_text(" "))
    return re.sub(r"\s*\n\s*", "\n", texte).strip()


def _phrase(texte: str, motif: re.Pattern) -> str:
    """La phrase qui contient le motif (la preuve, pour que vous puissiez la vérifier), coupée à 220 caractères."""
    for phrase in re.split(r"(?<=[.!?])\s+|\n+", texte):
        if motif.search(phrase):
            phrase = phrase.strip()
            return phrase if len(phrase) <= 220 else phrase[:217].rstrip() + "…"
    trouve = motif.search(texte)
    return texte[max(0, trouve.start() - 80):trouve.end() + 80].strip() if trouve else ""


def _liens(url: str, html: str, hote: str) -> list[str]:
    """Les pages du MÊME site dont l'adresse ou le texte parle de harcèlement, de prévention, d'ambassadeurs, de pHARe…"""
    trouves: list[tuple[int, str]] = []
    for a in BeautifulSoup(html, "html.parser")("a", href=True):
        lien = urldefrag(urljoin(url, a["href"].strip()))[0]
        if not lien.startswith(("http://", "https://")) or FICHIERS.search(lien) or decideurs._hote(lien) != hote:
            continue
        indice = f"{lien} {a.get_text(' ')}"
        if LIENS_PREVENTION.search(indice):
            trouves.append((0 if re.search(r"ambassad|harc[eè]l|phare", indice, re.I) else 1, lien))
    return list(dict.fromkeys(lien for _, lien in sorted(trouves, key=lambda x: x[0])))


def detecter(pages: list[tuple[str, str]]) -> dict:
    """{classe, preuve, page, autres} à partir des pages lues [(adresse, html)]. La première page est l'accueil."""
    trouvees: dict[str, tuple[str, str]] = {}
    for rang, (adresse, html) in enumerate(pages):
        texte = _texte(html)
        if "ambassadeurs" not in trouvees and AMBASSADEURS.search(texte):
            trouvees["ambassadeurs"] = (_phrase(texte, AMBASSADEURS), adresse)
        if "phare" not in trouvees and (PHARE_ECRIT.search(texte) or PHARE_PROGRAMME.search(texte)):
            trouvees["phare"] = (_phrase(texte, PHARE_ECRIT if PHARE_ECRIT.search(texte) else PHARE_PROGRAMME), adresse)
        if "prevention" not in trouvees and rang > 0 and len(HARCELEMENT.findall(texte)) >= 3:
            trouvees["prevention"] = (_phrase(texte, HARCELEMENT), adresse)
    for classe in CLASSES:
        if classe in trouvees:
            return {"classe": classe, "preuve": trouvees[classe][0], "page": trouvees[classe][1], "autres": [c for c in CLASSES if c in trouvees and c != classe]}
    return {"classe": None, "preuve": "", "page": "", "autres": []}


def lire_site(etab: dict, telecharger=None, pause: float | None = None, pages_max: int = PAGES_MAX) -> dict:
    """L'accroche d'un site : l'accueil, puis jusqu'à 4 pages qui parlent de harcèlement ou de prévention. Aucune IA."""
    telecharger = telecharger or contacts_site._telecharger
    pause = decideurs.PAUSE_S if pause is None else pause
    url = contacts_site._normaliser(etab.get("site_web", ""))
    r = {"uai": str(etab.get("uai") or etab["_id"]), "site": url, "pages_lues": 0, "motif": "", "classe": None, "preuve": "", "page": "", "autres": []}
    if not url:
        r["motif"] = "pas de site web connu"
        return r
    hote = decideurs._hote(url)
    accueil = telecharger(url)
    if accueil is None and any(m in contacts_site.ECHECS.get(url, "") for m in decideurs.PANNES_PASSAGERES):          # panne passagère : une seconde tentative, pas plus
        time.sleep(pause * 2)
        accueil = telecharger(url)
    if accueil is None:
        r["motif"] = "site illisible : " + contacts_site.ECHECS.get(url, "page introuvable")
        return r
    pages, deja = [(url, accueil)], {url}
    for lien in _liens(url, accueil, hote):
        if len(pages) >= pages_max:
            break
        if lien in deja:
            continue
        deja.add(lien)
        time.sleep(pause)
        html = telecharger(lien)
        if html is not None:
            pages.append((lien, html))
    r["pages_lues"] = len(pages)
    r.update(detecter(pages))
    return r


def _a_lire(cibles: list[str], existants: dict[str, dict], refaire: bool, aujourdhui: str, explicite: bool) -> list[str]:
    limite = (datetime.strptime(aujourdhui, "%Y-%m-%d") - timedelta(days=VALIDITE_JOURS)).strftime("%Y-%m-%d")
    sortie = []
    for u in cibles:
        d = existants.get(u)
        if refaire or d is None:
            sortie.append(u)
        elif d.get("lu_le"):
            if d["lu_le"] < limite:
                sortie.append(u)                                                       # lu il y a trop longtemps : le site a pu changer
        elif int(d.get("tentatives", 0)) < TENTATIVES_MAX:
            sortie.append(u)
    return sortie


def executer(col=None, base=None, limite: int | None = None, ecrire: bool = False, paralleles: int = PARALLELES, telecharger=None, pause: float | None = None,
             aujourdhui: str | None = None, dossier: Path | None = None, refaire: bool = False, uais: list[str] | None = None) -> dict:
    col = col if col is not None else referentiel.collection()
    base = base if base is not None else referentiel._base()
    aujourdhui = aujourdhui or datetime.now().strftime("%Y-%m-%d")
    existants = {d["uai"]: d for d in base[mongo.ACCROCHES].find({}, {"_id": 0})}
    filtre = {"classification.statut": "chaud"}
    if uais:
        filtre = {"_id": {"$in": sorted({u.strip().upper() for u in uais})}}
    etabs = {str(x["_id"]): x for x in col.find(filtre, {"nom": 1, "ville": 1, "type": 1, "site_web": 1})}
    cibles = sorted(etabs)
    a_lire = _a_lire(cibles, existants, refaire, aujourdhui, bool(uais))
    reste = max(0, len(a_lire) - limite) if limite else 0
    a_lire = a_lire[:limite] if limite else a_lire
    bilan = {"chauds": len(cibles), "a_lire": len(a_lire), "reste": reste, "deja_lus": len(cibles) - len(a_lire) - reste, "lus": 0, "illisibles": 0, "sans_site": 0, "erreurs": 0, "avec_accroche": 0,
             "par_classe": Counter(), "simulation": not ecrire, "lot": None}

    def lire(u: str) -> dict | None:
        try:
            return lire_site(etabs[u], telecharger, pause)
        except Exception:
            return None
    with ThreadPoolExecutor(max(1, paralleles)) as pool:
        lus = dict(zip(a_lire, pool.map(lire, a_lire)))
    ops = []
    for u, r in lus.items():
        if r is None:
            bilan["erreurs"] += 1
            continue
        ancien = existants.get(u)
        e = etabs[u]
        doc = {"cle": u, "uai": u, "nom": e.get("nom", ""), "ville": e.get("ville", ""), "type": e.get("type", ""), "site": r["site"], "classe": r["classe"], "preuve": r["preuve"], "page": r["page"],
               "autres": r["autres"], "pages_lues": r["pages_lues"], "motif": r["motif"], "tentatives": int((ancien or {}).get("tentatives", 0)), "lu_le": None}
        if r["pages_lues"] > 0 or r["motif"] == "pas de site web connu":
            doc["lu_le"] = aujourdhui
            doc["tentatives"] = 0
        else:
            doc["tentatives"] += 1
            if ancien and ancien.get("lu_le"):                       # un site déjà lu qui ne répond plus aujourd'hui : on garde ce qu'on avait vu
                continue
        bilan["lus"] += int(r["pages_lues"] > 0)
        bilan["illisibles"] += int(r["motif"].startswith("site illisible"))
        bilan["sans_site"] += int(r["motif"] == "pas de site web connu")
        bilan["avec_accroche"] += int(bool(r["classe"]))
        bilan["par_classe"][r["classe"] or "aucune"] += int(r["pages_lues"] > 0)
        if doc != ancien:
            ops.append((mongo.ACCROCHES, u, doc, ancien))
    if ecrire and ops:
        bilan["lot"] = mongo.appliquer(base, ops, dossier, sauvegarde_complete=False)
    return bilan


def assurer(col, base, uais: list[str], telecharger=None, pause: float | None = None, dossier: Path | None = None, aujourdhui: str | None = None) -> dict:
    """Lit (et enregistre) les accroches de ces établissements-là, s'ils n'en ont pas de récente : utilisé par A4 juste avant de rédiger leurs messages."""
    return executer(col, base, None, True, PARALLELES, telecharger, pause, aujourdhui, dossier, False, uais)


def texte(b: dict) -> str:
    tete = "ACCROCHES DES SITES – " + ("SIMULATION : rien n'a été écrit (ajoutez --ecrire)" if b["simulation"] else f"ÉCRIT (lot {b['lot'] or 'aucun : rien à changer'})") + " · totaux seulement, aucun nom"
    lignes = [tete, f"  Établissements Chauds : {b['chauds']} · déjà lus : {b['deja_lus']} · à lire maintenant : {b['a_lire']}" + (f" · il en reste {b['reste']} pour un prochain passage" if b["reste"] else ""),
              f"  Sites lus : {b['lus']} · illisibles : {b['illisibles']} · sans site : {b['sans_site']} · erreurs : {b['erreurs']}",
              f"  Avec une accroche vraie : {b['avec_accroche']} (" + " · ".join(f"{c} {b['par_classe'][c]}" for c in CLASSES) + f") · rien trouvé sur un site lu : {b['par_classe']['aucune']}"]
    if b["lot"]:
        lignes.append(f"  Pour annuler : python -m outils.decideurs_mongo --annuler {b['lot']} --confirmer")
    return "\n".join(lignes)


def main() -> None:
    parser = argparse.ArgumentParser(description="Accroches personnalisées lues sur les sites des établissements Chauds (gratuit, sans IA).")
    parser.add_argument("--ecrire", action="store_true", help="écrit vraiment (sinon simulation)")
    parser.add_argument("--limite", type=int, default=None, help="nombre d'établissements à lire")
    parser.add_argument("--refaire", action="store_true", help="relit aussi ceux déjà lus")
    parser.add_argument("--uai", nargs="+", metavar="UAI", help="seulement ces établissements")
    a = parser.parse_args()
    print(affichage.pour_terminal(texte(executer(limite=a.limite, ecrire=a.ecrire, refaire=a.refaire, uais=a.uai))))


if __name__ == "__main__":
    main()
