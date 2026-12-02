"""
Complète les établissements du Maroc et d'Égypte avec ce qui manque : public ou privé, niveaux, adresse (SANS code postal), liens officiels.
Deux étapes, comme validé :
  1. MOTS-CLÉS d'abord (gratuit) : la page d'accueil et les pages contact du site de l'établissement sont lues ; des mots-clés (config completer_web)
     donnent le secteur et les niveaux, un repère « Adresse / العنوان » donne l'adresse, les liens vers les réseaux sociaux donnent les liens ;
  2. CLAUDE en secours (payant, plafonné par completer_web.claude_max et recherche_web.plafond_par_lancement) pour ce qui manque encore :
     recherche web sur le nom, réponse acceptée seulement si ses sources sont des pages réellement trouvées.
Priorité : un champ déjà rempli par une source de rang plus haut n'est jamais remplacé ; le site de l'établissement (rang 2) passe avant la recherche web (rang 4).

    python -m outils.completer_web --simulation --limite 20      -> montre ce qui serait ajouté, n'écrit rien
    python -m outils.completer_web --limite 50 --pays Maroc      -> écrit dans la base
    python -m outils.completer_web --sans-claude                 -> mots-clés seulement (gratuit)
"""
from __future__ import annotations

import argparse
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from pydantic import BaseModel

from config import CONFIG, RACINE
from outils import contacts_site, controles, llm, recherche_web, referentiel
from outils.fusion_officielle import _plein, _rang_champ, rang_source
from outils.liste_officielle import niveaux as niveaux_du_texte, sans_code_postal
from outils.referentiel import cle_un

C = CONFIG["completer_web"]
SOURCE_SITE = "site de l'établissement (mots-clés)"
SOURCE_WEB = "recherche web (Claude)"
CHAMPS = ("secteur", "niveaux", "adresse", "liens")
_REPERE_ADRESSE = re.compile(r"(?:adresse|address|العنوان)\s*[:：]?\s*([^\n\r|•]{12,140})", re.I)
_RESEAUX = ("facebook.com", "instagram.com", "linkedin.com", "youtube.com", "tiktok.com", "twitter.com", "x.com")
_LIEN_REFUSE = ("/sharer", "share", "/intent/", "/dialog", "/plugins", "linkedin.com/in/", "/pub/", "/profile.php")        # partage, plugins, profils de personnes


class Complement(BaseModel):
    secteur: str | None = None
    niveaux: list[str] = []
    adresse: str | None = None
    site_web: str | None = None
    liens: list[str] = []
    sources: list[str] = []


def _contient(texte: str, mots: list[str], fois: int = 1) -> bool:
    t = texte.lower()
    return sum(t.count(m.lower()) for m in mots) >= fois


def par_mots_cles(pages: list[tuple[str, str]]) -> dict:
    """Secteur, niveaux, adresse et liens lus sur des pages DÉJÀ téléchargées [(adresse, html)]. Un champ sans preuve reste absent."""
    if not pages:
        return {}
    texte, lignes, liens = "", "", set()
    for adresse, html in pages:
        soupe = BeautifulSoup(html, "html.parser")
        texte += " " + soupe.get_text(" ", strip=True)
        lignes += "\n" + soupe.get_text("\n", strip=True)                    # l'adresse s'arrête à la fin de sa ligne
        for a in soupe.find_all("a", href=True):
            hote = urlparse(a["href"]).netloc.lower().removeprefix("www.")
            if any(hote == r or hote.endswith("." + r) for r in _RESEAUX) and not any(m in a["href"].lower() for m in _LIEN_REFUSE):
                liens.add(a["href"].split("?")[0].rstrip("/"))
    sortie = {}
    prive, public = _contient(texte, C["mots_prive"], 2), _contient(texte, C["mots_public"], 2)          # une mention isolée ne prouve rien
    if prive != public:                                              # les deux ou aucun : pas de preuve
        sortie["secteur"] = "privé" if prive else "public"
    nivs = [n for n, mots in C["niveaux"].items() if _contient(texte, mots)]
    nivs = [n for n in nivs if n in ("collège", "lycée", "supérieur", "primaire", "préscolaire")]
    if nivs:
        sortie["niveaux"] = nivs
    m = _REPERE_ADRESSE.search(lignes)
    if m and sans_code_postal(m.group(1)):
        sortie["adresse"] = sans_code_postal(m.group(1))
    if liens:
        sortie["liens"] = sorted(liens)[:6]
    return sortie


def par_claude(doc: dict, manque: list[str]) -> dict:
    """Recherche web sur le nom (Claude). Les sources citées doivent venir de la recherche ; sinon rien n'est gardé."""
    consignes = (RACINE / "prompts" / "completer_etablissement.md").read_text(encoding="utf-8")
    pays = "MA" if cle_un(doc.get("pays", "")) == "maroc" else "EG"
    question = f"Établissement : « {doc.get('nom') or doc.get('nom_local')} »" + (f" ({doc['nom_local']})" if doc.get("nom") and doc.get("nom_local") else "") \
        + (f", ville : {doc['ville']}" if doc.get("ville") else "") + f", pays : {doc.get('pays')}. À compléter : {', '.join(manque)}."
    try:
        r, trouvees = recherche_web.rechercher(question, consignes, Complement, pays=pays)
    except (llm.EchecLLM, recherche_web.PlafondAtteint):
        return {}
    if not recherche_web.sources_valides(r.sources, trouvees):
        return {}
    sortie = {}
    if r.secteur in ("public", "privé"):
        sortie["secteur"] = r.secteur
    nivs = [n for n in r.niveaux if n in C["niveaux"]]
    if nivs:
        sortie["niveaux"] = nivs
    if r.adresse and sans_code_postal(r.adresse):
        sortie["adresse"] = sans_code_postal(r.adresse)
    liens = [u for u in r.liens if recherche_web.sources_valides([u], trouvees)]
    if liens:
        sortie["liens"] = liens[:6]
    if r.site_web and not controles.normaliser_site(r.site_web)[1] and not doc.get("site_web"):
        sortie["site_web"] = controles.normaliser_site(r.site_web)[0]
    return sortie


def niveaux_selon_type(doc: dict, trouve: dict) -> dict:
    """Une université parle de baccalauréat et de lycée, une école parle de son université partenaire : le TYPE de l'établissement tranche."""
    if "niveaux" not in trouve:
        return trouve
    if doc.get("type") in ("universités", "écoles supérieures et instituts"):
        return {**trouve, "niveaux": ["supérieur"]}
    nivs = [n for n in trouve["niveaux"] if n in ("collège", "lycée")]
    return {**{c: v for c, v in trouve.items() if c != "niveaux"}, **({"niveaux": nivs} if nivs else {})}


def _a_ecrire(doc: dict, trouve: dict, source: str) -> dict:
    """Champs à écrire : vides, ou remplis par une source de rang plus bas que `source`. Jamais l'inverse."""
    rang = rang_source(source)
    return {c: v for c, v in trouve.items() if v and (not _plein(doc.get(c)) or _rang_champ(doc, c) > rang)}


def completer(simulation: bool = True, limite: int | None = None, pays: list[str] | None = None, claude: bool = True, col=None, lecteur=None,
              pause: float | None = None) -> dict:
    col = col if col is not None else referentiel.collection()
    lecteur = lecteur or contacts_site.pages_du_site
    pause = C["pause_s"] if pause is None else pause
    limite = limite or C["limite_defaut"]
    noms_pays = pays or ["Maroc", "Égypte"]
    seuil = (datetime.now(timezone.utc) - timedelta(days=C["delai_nouvel_essai_jours"])).isoformat(timespec="seconds")
    # déjà examiné récemment : sauté, sauf s'il l'a été SANS Claude et que Claude est maintenant demandé (sinon le même début de liste reviendrait à chaque lancement)
    filtre = {"pays": {"$in": noms_pays}, "$and": [{"$or": [{c: {"$in": ["", None, []]}} for c in CHAMPS]},
                                                   {"$or": [{"complement_web": {"$exists": False}}, {"complement_web.date": {"$lt": seuil}}]
                                                    + ([{"complement_web.claude": False}] if claude else [])}]}
    avec_site = list(col.find({**filtre, "site_web": {"$nin": ["", None]}}).limit(limite))               # les mots-clés (gratuits) ont besoin d'un site
    docs = avec_site + (list(col.find({**filtre, "site_web": {"$in": ["", None]}}).limit(limite - len(avec_site))) if claude and len(avec_site) < limite else [])
    rapport = {"simulation": simulation, "traites": 0, "par_mots_cles": 0, "par_claude": 0, "champs": {c: 0 for c in CHAMPS}, "details": [], "claude_utilise": 0}
    maintenant = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for doc in docs:
        rapport["traites"] += 1
        absents = [c for c in CHAMPS if not _plein(doc.get(c))]
        ecrire = {}
        sources = {}
        if doc.get("site_web"):
            lu = _a_ecrire(doc, niveaux_selon_type(doc, par_mots_cles(lecteur(doc["site_web"]))), SOURCE_SITE)
            if lu:
                rapport["par_mots_cles"] += 1
                ecrire.update(lu)
                sources.update({c: SOURCE_SITE for c in lu})
            time.sleep(pause)
        restant = [c for c in absents if c not in ecrire]
        if claude and restant and rapport["claude_utilise"] < C["claude_max"]:
            rapport["claude_utilise"] += 1
            web = {c: v for c, v in _a_ecrire(doc, niveaux_selon_type(doc, par_claude(doc, restant)), SOURCE_WEB).items() if c not in ecrire}
            if web:
                rapport["par_claude"] += 1
                ecrire.update(web)
                sources.update({c: SOURCE_WEB for c in web})
        if not simulation:
            col.update_one({"_id": doc["_id"]}, {"$set": {"complement_web": {"date": maintenant, "claude": bool(claude), "trouve": sorted(ecrire)}}})
        if not ecrire:
            continue
        for c in ecrire:
            if c in rapport["champs"]:
                rapport["champs"][c] += 1
        rapport["details"].append({"etablissement": doc.get("nom") or doc.get("nom_local"), "pays": doc.get("pays"), "ville": doc.get("ville"),
                                   **{c: (", ".join(v) if isinstance(v, list) else v) for c, v in ecrire.items()}, "sources": " | ".join(sorted(set(sources.values())))})
        if not simulation:
            champs_source = {**(doc.get("champs_source") or {}), **sources}
            anciennes = {**(doc.get("anciennes_valeurs") or {}), **{c: doc[c] for c in ecrire if _plein(doc.get(c))}}
            src = " + ".join(dict.fromkeys(filter(None, [str(doc.get("sources") or "")] + sorted(set(sources.values())))))
            col.update_one({"_id": doc["_id"]}, {"$set": {**ecrire, "champs_source": champs_source, "sources": src, "date_mise_a_jour": maintenant,
                                                          **({"anciennes_valeurs": anciennes} if anciennes else {})}})
    return rapport


def texte(r: dict) -> str:
    lignes = [f"RAPPORT – complément (mots-clés puis Claude) – {datetime.now():%Y-%m-%d}" + (" (SIMULATION : rien n'a été enregistré)" if r["simulation"] else ""),
              f"  Établissements examinés : {r['traites']} · complétés par les mots-clés du site : {r['par_mots_cles']} · par Claude (secours) : {r['par_claude']} "
              f"(recherches web utilisées : {recherche_web.recherches_faites()})",
              "  Champs ajoutés : " + " · ".join(f"{c} {n}" for c, n in r["champs"].items())]
    for d in r["details"][:8]:
        lignes.append("    " + f"{d['etablissement']} ({d['ville'] or '?'}) : " + " ; ".join(f"{c} = {d[c]}" for c in CHAMPS if d.get(c)) + f"  [{d['sources']}]")
    return "\n".join(lignes)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Complète public/privé, niveaux, adresse et liens (mots-clés d'abord, Claude en secours).")
    parser.add_argument("--simulation", action="store_true")
    parser.add_argument("--limite", type=int)
    parser.add_argument("--pays", nargs="+", choices=["Maroc", "Égypte"])
    parser.add_argument("--sans-claude", action="store_true", help="mots-clés seulement (gratuit)")
    a = parser.parse_args()
    from outils import affichage
    print(affichage.pour_terminal(texte(completer(a.simulation, a.limite, a.pays, claude=not a.sans_claude))))
