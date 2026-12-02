"""
A2 – vérification de CHAQUE article retenu (2e lecture indépendante de l'extraction).

  verifier(cas) -> ajoute verdict (oui / non / incertain), nature (cas / action / exterieur), resume (neutre,
                   sans nom) et raison, pour chaque fait rattaché ou à confirmer.

Chaque verdict est gardé en mémoire (reprise sans relecture). Un résumé qui contient un nom de personne est retiré
(RGPD) : la justification utilisera alors seulement les informations structurées.
"""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pandas as pd
from pydantic import BaseModel

from config import CONFIG, RACINE
from string import Template

from outils import llm, memoire, presse, recherche_chauds as rc, recherche_web

A2 = CONFIG["a2"]
V = A2["verification"]
_NOM_PERSONNE = re.compile(r"\b(M\.|Mme|Mlle|Monsieur|Madame)\s|\b[A-ZÉÈ][a-zéèêëïîôûç]+\s[A-Z]\.(\s|$)")


class Verdict(BaseModel):
    etablissement_ok: str = "incertain"
    type_fait: str = ""
    relation: str = ""
    verdict: str = "incertain"
    nature: str = "cas"
    resume: str | None = None
    raison: str = ""


def _texte(fait: pd.Series) -> str:
    """Titre + début de l'article si on peut le lire directement (lien direct, site autorisé), sinon le titre."""
    base = f"TITRE : {fait['titre']}\n"
    lien = str(fait.get("lien") or "")
    if lien and presse.domaine(lien) not in {"news.google.com", *A2["lecture_articles"]["sites_bloques"]}:
        texte = recherche_web.lire_page(lien)[: V["longueur_texte"]]
        if len(texte) > 200:
            return base + f"TEXTE : {texte}"
    return base + (f"RÉSUMÉ : {fait.get('resume')}" if fait.get("resume") else "")


def _un(fait: pd.Series) -> dict:
    try:
        return _un_sans_protection(fait)
    except Exception as erreur:                           # un problème sur un article n'arrête jamais les autres
        return {"etablissement_ok": "incertain", "type_fait": "", "relation": "", "verdict": "incertain",
                "nature": fait.get("nature", "cas"), "resume": None,
                "raison": f"vérification impossible ({type(erreur).__name__})"}


def _un_sans_protection(fait: pd.Series) -> dict:
    cle = f"{fait['cle_titre']}|{fait.get('uai') or fait.get('etablissement')}"
    duree = timedelta(hours=A2["google_news"]["memoire_heures"])
    garde = memoire.lire("verification_v2", cle, duree)
    if garde is not None:
        return garde["verdict"]
    consignes = Template((RACINE / "prompts" / "verification_cas.md").read_text(encoding="utf-8")).safe_substitute(
        types=", ".join(rc.TYPES), relations=", ".join(rc.RELATIONS))
    etab = f"{fait.get('nom_base') or fait.get('etablissement')} ({fait.get('ville_base') or fait.get('commune') or '?'})"
    extraction = (f"EXTRACTION DU PREMIER AGENT : établissement = {etab} ; type de fait = {fait.get('type_fait')} ; "
                  f"relation = {fait.get('relation')} ; nature = {fait.get('nature')}")
    try:
        reponse = llm.appeler_llm("verification_cas",
                                  [{"role": "user", "content": f"{extraction}\n{_texte(fait)}"}],
                                  systeme=consignes, schema=Verdict)
    except llm.EchecLLM:
        return {"verdict": "incertain", "nature": fait.get("nature", "cas"), "resume": None,
                "raison": "vérification impossible (LLM indisponible)"}          # pas mémorisé : refait plus tard
    v = reponse.donnees
    resume = v.resume if v.resume and not _NOM_PERSONNE.search(v.resume) else None    # RGPD : aucun nom
    resultat = {"etablissement_ok": v.etablissement_ok if v.etablissement_ok in {"oui", "non", "incertain"} else "incertain",
                "type_fait": rc._TYPE_PAR_CLE.get(rc.normaliser_libelle(v.type_fait), ""),
                "relation": rc._RELATION_PAR_CLE.get(rc.normaliser_libelle(v.relation), ""),
                "verdict": v.verdict if v.verdict in {"oui", "non", "incertain"} else "incertain",
                "nature": v.nature if v.nature in {"cas", "action", "exterieur"} else "cas",
                "resume": resume, "raison": (v.raison or "")[:300]}
    memoire.ecrire("verification_v2", cle, {"verdict": resultat})
    return resultat


def verifier(cas: pd.DataFrame) -> pd.DataFrame:
    for colonne in ["verdict", "raison_verification", "resume_fait", "desaccord"]:
        cas[colonne] = ""
    if not V["actif"] or cas.empty:
        return cas
    cibles = cas.index[cas["rattachement"].str.startswith(("rattaché", "à confirmer"))]
    with ThreadPoolExecutor(max_workers=V["paralleles"]) as groupe:
        for n, (i, r) in enumerate(zip(cibles, groupe.map(lambda i: _un(cas.loc[i]), cibles)), start=1):
            print(f"  vérification des articles : {n}/{len(cibles)}", end="\r", flush=True)
            cas.at[i, "verdict"], cas.at[i, "raison_verification"] = r["verdict"], r["raison"]
            cas.at[i, "resume_fait"] = r["resume"] or ""
            if r.get("type_fait") and cas.at[i, "type_fait"] != rc.ACTION:     # le vérificateur corrige le type...
                cas.at[i, "type_fait"] = r["type_fait"]
            if r.get("relation"):                                              # ...et la relation
                cas.at[i, "relation"] = r["relation"]
            if r.get("etablissement_ok") == "non" and r["verdict"] != "non":   # désaccord sur l'établissement
                cas.at[i, "desaccord"] = "le vérificateur pense qu'il s'agit d'un autre établissement"
            if r["nature"] == "exterieur" and cas.at[i, "nature"] in {"cas", "incertain"}:
                cas.at[i, "nature"] = "exterieur"
            elif r["nature"] == "action" and cas.at[i, "nature"] == "cas" and r["verdict"] == "oui":
                cas.at[i, "nature"] = "action"
    print()
    return cas
