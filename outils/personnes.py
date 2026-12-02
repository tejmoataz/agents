"""
Personnes rattachées aux établissements (dans la fiche de l'établissement, champ « personnes »).

Règle : une personne n'entre dans la base que si elle a été vue sur une source INDÉPENDANTE des fichiers donnés
(page web consultée pendant une vérification ou une découverte).
  - vue sur une page web                          -> confiance « trouvé »
  - vue sur une page web ET dans un fichier donné -> confiance « vérifié » (deux sources indépendantes)
  - vue seulement dans un fichier                 -> en attente (fichier d'analyse) ; recherche approfondie après A2

  enregistrer_depuis_web(uai, personnes)          -> ajoute / complète, et rapproche avec les personnes en attente
  confirmer_par_fichier(uai, personnes, analyse)  -> une personne déjà en base et présente dans un fichier -> « vérifié »
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pandas as pd

from config import CONFIG, RACINE
from outils import referentiel
from outils.referentiel import cle_texte

CONTACT = ["email", "telephone_fixe", "mobile", "linkedin"]   # inconnus = null, remplis par l'enrichissement


def cle_personne(p: dict) -> str:
    """Même personne quel que soit l'ordre ou l'écriture (« GLEYZE JOEL » = « Joël Gleyze »)."""
    return " ".join(sorted(cle_texte(pd.Series([f"{p.get('prenom') or ''} {p.get('nom') or ''}"]))[0].split()))


def _maintenant() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _confiance(sources: list[dict]) -> str:
    distinctes = {s.get("url") or s.get("fichier") for s in sources}
    return "vérifié" if len(distinctes) >= 2 and any(s["type"] == "page web" for s in sources) else "trouvé"


def personnes_en_attente(uai: str) -> dict[str, tuple[dict, dict]]:
    """Personnes de cet établissement vues seulement dans des fichiers donnés (fichiers d'analyse)."""
    dossier = RACINE / CONFIG["import_fichier"]["dossier_analyses"]
    attente = {}
    for fichier in sorted(dossier.glob("*.json")) if dossier.exists() else []:
        analyse = json.loads(fichier.read_text(encoding="utf-8"))
        for fiche in analyse.get("fiches", []):
            if (fiche.get("uai") or "").upper() != uai:
                continue
            for p in fiche.get("personnes", []):
                source = {"type": "fichier", "fichier": analyse["fichier"], "page": fiche.get("page"),
                          "date": analyse.get("date_document") or analyse.get("date")}
                attente.setdefault(cle_personne(p), (p, source))
    return attente


def _ajouter_source(personne: dict, source: dict) -> None:
    deja = {(s.get("url"), s.get("fichier")) for s in personne["sources"]}
    if (source.get("url"), source.get("fichier")) not in deja:
        personne["sources"].append(source)
    personne["confiance"] = _confiance(personne["sources"])


def enregistrer_depuis_web(uai: str, personnes: list[dict]) -> dict:
    """personnes : [{civilite, nom, prenom, fonction, source (adresse de la page)}]."""
    vide = {"ajoutees": 0, "completees": 0, "verifiees_par_fichier": 0}
    doc = referentiel.collection().find_one({"_id": uai}, {"personnes": 1}) if personnes else None
    if doc is None:
        return vide
    liste = doc.get("personnes", [])
    index = {p["cle"]: p for p in liste}
    attente = personnes_en_attente(uai)
    compte = dict(vide)
    for p in personnes:
        cle = cle_personne(p)
        source = {"type": "page web", "url": p["source"], "date": _maintenant()}
        if cle in index:
            _ajouter_source(index[cle], source)
            compte["completees"] += 1
        else:
            index[cle] = {"cle": cle, "civilite": p.get("civilite"), "nom": p["nom"], "prenom": p.get("prenom"),
                          "fonction": p["fonction"], **{c: None for c in CONTACT}, "sources": [source],
                          "confiance": "trouvé", "date_collecte": source["date"], "enrichissement": "à faire"}
            liste.append(index[cle])
            compte["ajoutees"] += 1
        if cle in attente:                                  # aussi dans un fichier donné -> deux sources
            _ajouter_source(index[cle], attente[cle][1])
            compte["verifiees_par_fichier"] += 1
    referentiel.collection().update_one({"_id": uai}, {"$set": {"personnes": liste}})
    return compte


def confirmer_par_fichier(uai: str, personnes: list[dict], analyse: dict, page) -> int:
    """Une personne déjà en base (vue sur le web) et présente dans le fichier : on ajoute la source du fichier."""
    doc = referentiel.collection().find_one({"_id": uai}, {"personnes": 1})
    if not doc or not doc.get("personnes"):
        return 0
    index = {p["cle"]: p for p in doc["personnes"]}
    confirmees = 0
    for p in personnes:
        existante = index.get(cle_personne(p))
        if existante:
            _ajouter_source(existante, {"type": "fichier", "fichier": analyse["fichier"], "page": page,
                                        "date": analyse.get("date_document") or analyse.get("date")})
            confirmees += 1
    if confirmees:
        referentiel.collection().update_one({"_id": uai}, {"$set": {"personnes": list(index.values())}})
    return confirmees
