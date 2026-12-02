"""
A2 – recherche approfondie des établissements AMBIGUS (plusieurs candidats pour un même nom), AVANT le résultat.

  resoudre(cas) : pour chaque fait « à confirmer » :
    1. lecture de l'article (texte complet) : le LLM choisit parmi les candidats (jamais en dehors) ;
    2. si la confiance n'est pas « forte » : recherche web Claude sur le fait (plafond a2.resolution) ;
    3. confiance forte -> rattaché ; sinon la meilleure proposition est gardée pour « À vérifier ».
"""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pandas as pd
from pydantic import BaseModel

from config import CONFIG, RACINE
from outils import llm, memoire, recherche_chauds as rc, recherche_web, referentiel
from outils.referentiel import cle_un

R = CONFIG["a2"]["resolution"]
_CANDIDAT = re.compile(r"(.+?) \((\w{8}), ([^)]*)\)")


class Choix(BaseModel):
    uai: str | None = None
    confiance: str = "faible"
    raison: str = ""


def _candidats(texte: str) -> list[tuple[str, str, str]]:
    return [m.groups() for m in (_CANDIDAT.match(c.strip()) for c in str(texte or "").split(" | ")) if m]


def _liste(candidats) -> str:
    return "\n".join(f"- {uai} : {nom} ({ville})" for nom, uai, ville in candidats)


def _valide(choix: Choix | None, candidats) -> Choix | None:
    if choix is None or choix.uai not in {u for _, u, _ in candidats}:
        return None
    choix.confiance = choix.confiance if choix.confiance in {"forte", "moyenne", "faible"} else "faible"
    return choix


def _par_lecture(fait: pd.Series, candidats) -> Choix | None:
    texte = ""
    try:
        url = rc._adresse_reelle(fait)
        if url and presse_autorisee(url):
            texte = recherche_web.lire_page(url)[:5000]
    except Exception:                                     # article illisible : on décide avec le titre seul
        texte = ""
    consignes = (RACINE / "prompts" / "resolution.md").read_text(encoding="utf-8")
    contenu = (f"CANDIDATS :\n{_liste(candidats)}\n\nNOM DANS L'ARTICLE : {fait['etablissement']}"
               f" | COMMUNE : {fait.get('commune') or '?'}\nTITRE : {fait['titre']}\nTEXTE : {texte or '(non lisible)'}")
    try:
        return _valide(llm.appeler_llm("resolution", [{"role": "user", "content": contenu}], systeme=consignes,
                                       schema=Choix).donnees, candidats)
    except llm.EchecLLM:
        return None


def presse_autorisee(url: str) -> bool:
    return (rc.presse.domaine(url) not in CONFIG["a2"]["lecture_articles"]["sites_bloques"]
            and rc._lecture_autorisee(url))


def _par_web(fait: pd.Series, candidats) -> Choix | None:
    if not R["recherche_web"] or recherche_web.recherches_restantes() <= 0:
        return None
    consignes = ((RACINE / "prompts" / "resolution.md").read_text(encoding="utf-8")
                 + "\nCherche sur le web d'autres articles sur CE fait pour trouver l'établissement exact.")
    question = (f"Fait rapporté : « {fait['titre']} » ({fait.get('date', '')}).\nNom cité : {fait['etablissement']}, "
                f"commune : {fait.get('commune') or '?'}.\nCANDIDATS :\n{_liste(candidats)}\nLequel est concerné ?")
    try:
        choix, _ = recherche_web.rechercher(question, consignes, Choix)
        return _valide(choix, candidats)
    except (llm.EchecLLM, recherche_web.PlafondAtteint):
        return None


MOTS_PRECIS = {"professionnel", "pro", "cap", "bts", "apprentis", "apprentissage", "micro"}


def _principal_candidat(candidats) -> str | None:
    docs = list(referentiel.collection().find({"uai": {"$in": [u for _, u, _ in candidats]}},
                                              {"uai": 1, "nom": 1, "ville": 1, "dans_perimetre": 1}))
    if len(docs) < 2:
        return None
    tableau = pd.DataFrame(docs)
    i = rc._principal_meme_lieu(tableau)
    return None if i is None else tableau.loc[i, "uai"]


def _avec_principal(fait: pd.Series, resultat: dict) -> dict:
    """Même nom et même ville sous plusieurs UAI (général / professionnel / micro-lycée) : si l'enquête n'a pas tranché
    avec certitude, on retient l'établissement principal, sauf si le titre parle de la filière professionnelle.
    Appliqué aussi aux résultats gardés en mémoire (aucun nouvel appel à l'IA)."""
    if resultat.get("confiance") == "forte":
        return resultat
    candidats = _candidats(fait.get("candidats"))
    principal = _principal_candidat(candidats) if len(candidats) >= 2 else None
    if not principal:
        return resultat
    indice = bool(set(cle_un(str(fait.get("titre", ""))).split()) & MOTS_PRECIS)
    propose = resultat.get("uai")
    if propose == principal or (not propose and not indice):
        return {**resultat, "uai": principal, "confiance": "forte", "principal": True,
                "raison": "établissement principal du même lieu (même nom, même ville ; général / polyvalent en premier)"}
    return resultat


def _un(fait: pd.Series) -> dict:
    """Jamais d'erreur qui arrête tout : un problème technique sur un cas est noté, les autres continuent.
    Le résultat est gardé en mémoire (une relance ne refait ni ne repaie rien)."""
    cle = f"{fait.get('cle_titre')}|{fait.get('candidats')}"
    garde = memoire.lire("resolution_v1", cle, timedelta(hours=CONFIG["a2"]["google_news"]["memoire_heures"]))
    if garde is not None:
        return _avec_principal(fait, garde["resultat"])
    try:
        resultat = _un_sans_memoire(fait)
    except Exception as erreur:                           # pas mémorisé : sera retenté au prochain lancement
        return {"raison": f"problème technique ({type(erreur).__name__}) : à revoir"}
    memoire.ecrire("resolution_v1", cle, {"resultat": resultat})
    return _avec_principal(fait, resultat)


def _un_sans_memoire(fait: pd.Series) -> dict:
    candidats = _candidats(fait.get("candidats"))
    if not candidats or len(candidats) > R["max_candidats"]:
        return {"raison": f"nom trop vague ({len(candidats)} établissements possibles)"}
    choix = _par_lecture(fait, candidats)
    if not choix or choix.confiance != "forte":
        web = _par_web(fait, candidats)
        if web and (not choix or {"forte": 3, "moyenne": 2, "faible": 1}[web.confiance]
                    >= {"forte": 3, "moyenne": 2, "faible": 1}[choix.confiance]):
            choix = web
    if not choix:
        return {"raison": "aucun indice dans l'article ni sur le web"}
    return {"uai": choix.uai, "confiance": choix.confiance, "raison": choix.raison[:300]}


def resoudre(cas: pd.DataFrame) -> int:
    """Rattache les ambigus quand un indice précis le prouve ; sinon garde la proposition (colonnes proposition_*)."""
    for colonne in ["proposition_uai", "proposition_nom", "proposition_confiance", "proposition_raison"]:
        if colonne not in cas:                            # ne pas effacer ce qu'a noté l'enquête sur les inconnus
            cas[colonne] = ""
    if not R["actif"] or cas.empty:
        return 0
    recherche_web.RW["plafond_par_lancement"] = recherche_web.recherches_faites() + R["max_recherches_web"]
    cibles = cas.index[cas["rattachement"].str.startswith("à confirmer")][: R["max_cas"]]
    resolus = 0
    with ThreadPoolExecutor(max_workers=R["paralleles"]) as groupe:
        for n, (i, r) in enumerate(zip(cibles, groupe.map(lambda i: _un(cas.loc[i]), cibles)), start=1):
            print(f"  recherche approfondie des établissements ambigus : {n}/{len(cibles)}", end="\r", flush=True)
            cas.at[i, "proposition_raison"] = r.get("raison", "")
            if not r.get("uai"):
                continue
            doc = referentiel.collection().find_one({"uai": r["uai"]}) or {}
            cas.at[i, "proposition_uai"], cas.at[i, "proposition_nom"] = r["uai"], doc.get("nom", "")
            cas.at[i, "proposition_confiance"] = r["confiance"]
            if r["confiance"] == "forte" and doc:
                cas.loc[i, ["uai", "nom_base", "ville_base", "departement_base", "type_base", "secteur"]] = [
                    doc["uai"], doc["nom"], doc.get("ville", ""), doc.get("departement", ""), doc.get("type", ""),
                    str(doc.get("secteur") or "").capitalize()]
                cas.at[i, "rattachement"] = (("rattaché (principal du même lieu)" if r.get("principal")
                                              else "rattaché (après recherche approfondie)") if doc.get("dans_perimetre")
                                             else "hors périmètre")
                resolus += 1
    print()
    return resolus
