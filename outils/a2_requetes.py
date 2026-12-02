"""
A2 – questions sur les résultats (lecture seule dans MongoDB), pour la discussion avec l'agent.
"""
from __future__ import annotations

import re

from outils import recherche_chauds as rc, referentiel
from outils.referentiel import cle_un

STATUTS = ["chaud", "tiede", "froid"]


def _filtre(departement=None, ville=None, type_=None, secteur=None, statut=None, type_fait=None) -> dict:
    filtre = {"dans_perimetre": True}
    if departement:
        filtre.update(rc.filtre_departement(departement))
    if ville:
        filtre["cle_ville"] = {"$regex": f"^{re.escape(cle_un(ville))}( |$)"}
    if type_:
        filtre["type"] = {"$regex": re.escape(type_), "$options": "i"}
    if secteur:
        filtre["secteur"] = {"$regex": re.escape(secteur), "$options": "i"}
    if statut == "froid":
        filtre["$or"] = [{"classification.statut": "froid"}, {"classification.statut": {"$exists": False}}]
    elif statut:
        filtre["classification.statut"] = statut
    if type_fait:
        filtre["cas_harcelement.faits"] = {"$regex": re.escape(type_fait), "$options": "i"}
    return filtre


def statistiques(departement=None, ville=None, type_=None, secteur=None) -> dict:
    col = referentiel.collection()
    base = _filtre(departement, ville, type_, secteur)
    resultat = {"etablissements_dans_le_perimetre": col.count_documents(base)}
    for statut in STATUTS:
        resultat[statut] = col.count_documents(_filtre(departement, ville, type_, secteur, statut))
    chauds = col.find({**base, "classification.statut": "chaud"}, {"cas_harcelement": 1})
    resultat["cas_de_harcelement_ou_violence"] = sum(1 for d in chauds for c in d.get("cas_harcelement", [])
                                                     if c.get("categorie") == "chaud")      # sans la prévention ni les incidents
    if not departement:
        par_dep = col.aggregate([{"$match": {**base, "classification.statut": "chaud"}},
                                 {"$group": {"_id": "$departement", "chauds": {"$sum": 1}}},
                                 {"$sort": {"chauds": -1}}, {"$limit": 10}])
        resultat["departements_avec_le_plus_de_chauds"] = {rc.nom_departement(d["_id"]): d["chauds"] for d in par_dep}
    return resultat


def lister(statut="chaud", departement=None, ville=None, type_=None, secteur=None, type_fait=None,
           tri="date", limite=10) -> list[dict]:
    limite = max(1, min(int(limite or 10), 5000))
    ordre = [("classification.score", -1)] if tri == "score" else [("classification.date_fait", -1),
                                                                   ("classification.score", -1)]
    champs = {"uai": 1, "nom": 1, "ville": 1, "departement": 1, "type": 1, "secteur": 1, "classification": 1,
              "cas_harcelement": 1}
    lignes = []
    for d in referentiel.collection().find(_filtre(departement, ville, type_, secteur, statut, type_fait), champs) \
            .sort(ordre).limit(limite):
        c, cas = d.get("classification", {}), d.get("cas_harcelement", [])
        dernier = max(cas, key=lambda x: str(x.get("date") or ""), default={})
        lignes.append({"uai": d["uai"], "nom": d["nom"], "ville": d.get("ville", ""),
                       "departement": rc.nom_departement(d.get("departement", "")), "type": d.get("type", ""),
                       "secteur": d.get("secteur", ""), "statut": c.get("statut", "froid"),
                       "classe": c.get("classe", ""), "score": round(float(c.get("score") or 0), 2),
                       "nombre_de_cas": len(cas), "dernier_cas": dernier.get("date", ""),
                       "faits": sorted({x.get("faits", "") for x in cas if x.get("faits")}),
                       "justification_du_dernier_cas": dernier.get("justification", "")})
    return lignes


def a_verifier() -> dict:
    resultat = rc.charger_resultat()
    if not resultat or resultat.get("a_verifier") is None or resultat["a_verifier"].empty:
        return {"total": 0, "note": "aucune collecte sauvegardée, ou rien à vérifier"}
    v = resultat["a_verifier"]
    return {"total": len(v), "par_raison": v["raison"].value_counts().to_dict(),
            "exemples": v[["etablissement", "commune", "type_fait", "raison"]].head(10).fillna("").to_dict("records"),
            "comment_decider": "fichier Excel de la collecte, onglet « À vérifier », puis "
                               "python -m agents.a2 --importer-a-verifier FICHIER --par \"Prénom Nom\""}


def dernier_rapport() -> dict:
    """Dernier rapport du matin (veille quotidienne), tel qu'enregistré dans la collection rapports_a2."""
    rapport = referentiel._base()["rapports_a2"].find_one(sort=[("_id", -1)])
    return rapport or {"note": "aucun rapport : la veille quotidienne n'a pas encore tourné"}
