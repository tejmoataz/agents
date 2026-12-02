"""
Étape C – vérifier et découvrir des établissements absents des sources officielles.

  verifier(nom, commune)            -> recherche web : l'établissement existe-t-il (nom + commune confirmés) ?
  ajouter(verification, origine)    -> l'ajoute à la base, avec « vérifié par : sources, date » (jamais de doublon)
  decouvrir(regions, categories)    -> cherche par catégorie et région, ignore les connus, vérifie et ajoute les nouveaux

Règle : rien n'est ajouté sans vérification par une source indépendante (site officiel, onisep.fr, ministère...).
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone

import pandas as pd
from pydantic import BaseModel
from rapidfuzz import fuzz

from config import CONFIG, RACINE
from contrats import TYPES as TYPES_PERIMETRE
from outils import llm, personnes, recherche_web, referentiel
from outils.referentiel import CHAMPS, cle_texte, cle_un

D = CONFIG["decouverte"]
SEUILS = CONFIG["a1a"]["correspondance"]
MOTIF_UAI = CONFIG["contrat"]["motif_uai"]


class PersonneVue(BaseModel):
    civilite: str | None = None
    nom: str
    prenom: str | None = None
    fonction: str
    source: str


class Verification(BaseModel):
    existe: bool
    nom_officiel: str | None = None
    commune: str | None = None
    uai: str | None = None
    site_web: str | None = None
    type_etablissement: str | None = None
    ferme: bool = False
    sources: list[str] = []
    personnes: list[PersonneVue] = []


class Candidat(BaseModel):
    nom: str
    commune: str | None = None
    site_web: str | None = None
    sources: list[str] = []


class ListeCandidats(BaseModel):
    etablissements: list[Candidat] = []


def _cle(valeur) -> str:
    return cle_un(valeur or "")


def _maintenant() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _meme_commune(a, b) -> bool:
    a, b = _cle(a), _cle(b)
    return bool(a) and bool(b) and (a == b or a.startswith(b + " ") or b.startswith(a + " "))


MOTS_VIDES = {"de", "du", "des", "la", "le", "les", "l", "d", "et", "en", "a", "au", "aux", "pour", "sur"}


def meme_nom(a, b, seuil: int | None = None) -> bool:
    """Même établissement ? Similarité des mots (seuil), ou sigle : « INSA Lyon » = « Institut national des sciences
    appliquées de Lyon », « Grenoble EM » = « Grenoble École de Management », « ISG » = « Institut Supérieur de Gestion »."""
    ca, cb = _cle(a), _cle(b)
    if not ca or not cb:
        return False
    if fuzz.token_set_ratio(ca, cb) >= (seuil or SEUILS["seuil_possible"]):
        return True
    for court, long_ in ((ca.split(), cb.split()), (cb.split(), ca.split())):
        pleins = [m for m in long_ if m not in MOTS_VIDES]
        sigles = {"".join(m[0] for m in pleins[i:j]) for i in range(len(pleins)) for j in range(i + 2, len(pleins) + 1)}

        def abrege(mot: str) -> bool:         # « etab » = établissement, « enseignt » = enseignement
            return len(mot) >= 3 and any(l.startswith(mot) or (len(mot) >= 4 and l[0] == mot[0] and _dans_l_ordre(mot, l))
                                         for l in long_ if len(l) > len(mot))

        def sigle(mot: str) -> bool:          # « insa », « em », « lp »
            return mot in sigles or (len(mot) >= 3 and any(s.startswith(mot) for s in sigles))

        def explique(mot: str) -> bool:
            return mot in long_ or mot in MOTS_VIDES or sigle(mot) or abrege(mot)

        if any(sigle(m) or abrege(m) for m in court) and all(explique(m) for m in court):
            return True
    return False


def _dans_l_ordre(court: str, long_: str) -> bool:
    """Les lettres de court apparaissent dans long_, dans le même ordre (abréviation sans voyelles)."""
    lettres = iter(long_)
    return all(c in lettres for c in court)


def _deja_connu(nom: str, commune: str | None) -> str | None:
    """UAI d'un établissement de la base qui a ce nom (ou ce sigle) dans cette commune, sinon None."""
    cle_ville = _cle(commune)
    filtre = {"cle_ville": {"$regex": f"^{cle_ville}( |$)"}} if cle_ville else {}
    proches = referentiel.collection().find(filtre, {"uai": 1, "nom": 1}) if cle_ville else []
    return next((d["uai"] for d in proches if meme_nom(nom, d["nom"], SEUILS["seuil_sur"])), None)


def _type(texte: str) -> str:
    cle = _cle(texte)
    return next((type_ for motif, type_ in D["types"] if motif in cle), D["type_defaut"])


# ---------------------------------------------------------------------------
# Vérification d'un établissement
# ---------------------------------------------------------------------------
def verifier(nom: str, commune: str | None = None) -> dict:
    """Renvoie {verifie, raison, nom_officiel, commune, uai, site_web, type, sources}."""
    consignes = (RACINE / "prompts" / "verification_etablissement.md").read_text(encoding="utf-8")
    question = f"Établissement : « {nom} »" + (f", commune : {commune}" if commune else "")
    try:
        reponse, trouvees = recherche_web.rechercher(question, consignes, Verification)
    except (llm.EchecLLM, recherche_web.PlafondAtteint) as erreur:
        return {"verifie": False, "raison": str(erreur)[:150], "nom": nom, "commune": commune}

    sources = recherche_web.sources_valides(reponse.sources, trouvees)
    nom_ok = meme_nom(nom, reponse.nom_officiel)
    commune_ok = not commune or _meme_commune(commune, reponse.commune)
    raisons = [r for r, echec in [("introuvable", not reponse.existe), ("fermé", reponse.ferme),
                                  ("aucune source réelle", not sources), ("nom différent", not nom_ok),
                                  ("commune différente", not commune_ok)] if echec]
    uai = (reponse.uai or "").strip().upper()
    return {"verifie": not raisons, "raison": ", ".join(raisons) or "confirmé", "nom": nom, "commune": commune,
            "nom_officiel": reponse.nom_officiel, "commune_officielle": reponse.commune,
            "uai": uai if pd.Series([uai]).str.fullmatch(MOTIF_UAI)[0] else None,
            "site_web": reponse.site_web, "type": _type(f"{reponse.nom_officiel} {reponse.type_etablissement or ''}"),
            "sources": sources,
            # personnes vues pendant la recherche : gardées seulement si leur page vient vraiment de la recherche
            "personnes": [p.model_dump() for p in reponse.personnes if recherche_web.sources_valides([p.source], trouvees)]}


def ajouter(verif: dict, origine: str) -> tuple[str, str]:
    """Ajoute un établissement vérifié (jamais de doublon), puis enregistre les personnes vues sur les pages
    consultées (pour ne pas refaire la recherche plus tard). Renvoie (identifiant, action)."""
    identifiant, action = _ajouter_etablissement(verif, origine)
    if not identifiant:                                                                         # retiré à la demande : rien n'est créé, aucune personne n'est enregistrée
        return identifiant, action
    vues = verif.get("personnes", []) + recherche_web.personnes_de_la_page(verif.get("site_web"))
    personnes.enregistrer_depuis_web(identifiant, vues)
    return identifiant, action


EXCLUS = "etablissements_exclus"          # document de la collection meta : les établissements RETIRÉS à la demande (outils/retrait_etablissements.py)


def cles_exclues() -> set[str]:
    """Les clés « nom|ville » des établissements retirés à la demande : A2 et les imports ne les recréent jamais."""
    return set((referentiel._meta().find_one({"_id": EXCLUS}) or {}).get("cles") or [])


def _ajouter_etablissement(verif: dict, origine: str) -> tuple[str, str]:
    collection = referentiel.collection()
    nom, commune = verif["nom_officiel"] or verif["nom"], verif["commune_officielle"] or verif["commune"] or ""
    cle_nom, cle_ville = _cle(nom), _cle(commune)
    if f"{cle_nom}|{cle_ville}" in cles_exclues():
        return "", "exclu (retiré à la demande : jamais recréé)"
    if verif.get("uai") and collection.find_one({"_id": verif["uai"]}, {"_id": 1}):
        return verif["uai"], "déjà connu"
    connu = _deja_connu(nom, commune) or (_deja_connu(verif["nom"], commune) if verif.get("nom") else None)
    if connu:
        return connu, "déjà connu"
    identifiant = verif.get("uai") or D["prefixe_identifiant"] + hashlib.sha1(
        f"{cle_nom}|{cle_ville}".encode()).hexdigest()[:8].upper()
    maintenant = _maintenant()
    collection.insert_one({
        "_id": identifiant, "uai": identifiant, **{c: "" for c in CHAMPS},
        "nom": nom, "ville": commune, "type": verif["type"], "site_web": verif.get("site_web") or "",
        "sources": origine, "dans_perimetre": verif["type"] in TYPES_PERIMETRE, "present_dans_sources": True,
        "cle_nom": cle_nom, "cle_ville": cle_ville, "origine": "vérifié web",
        "verification": {"par": verif["sources"], "date": maintenant, "origine": origine},
        "date_creation": maintenant, "date_mise_a_jour": maintenant})
    return identifiant, "ajouté"


# ---------------------------------------------------------------------------
# Découverte par catégorie et région
# ---------------------------------------------------------------------------
def _deja_connus(candidats: pd.DataFrame) -> pd.Series:
    verif = referentiel.verifier_liste(pd.DataFrame({"nom": candidats["nom"], "ville": candidats["commune"]}),
                                       "decouverte")
    return verif["statut"].eq("vérifié").to_numpy()


def decouvrir(regions: list[str] | None = None, categories: list[str] | None = None,
              simulation: bool = True) -> pd.DataFrame:
    """Une ligne par établissement trouvé : déjà connu / ajouté / vérifié (simulation) / non vérifié."""
    regions, categories = regions or D["regions"], categories or D["categories"]
    consignes = (RACINE / "prompts" / "decouverte.md").read_text(encoding="utf-8")
    lignes = []
    for region in regions:
        for categorie in categories:
            try:
                reponse, trouvees = recherche_web.rechercher(
                    f"Catégorie : {categorie}. Région : {region} (France).", consignes, ListeCandidats)
            except recherche_web.PlafondAtteint as erreur:
                lignes.append({"region": region, "categorie": categorie, "statut": "arrêt", "detail": str(erreur)})
                return pd.DataFrame(lignes)
            except llm.EchecLLM as erreur:
                lignes.append({"region": region, "categorie": categorie, "statut": "échec", "detail": str(erreur)[:120]})
                continue
            candidats = pd.DataFrame([c.model_dump() for c in reponse.etablissements
                                      if recherche_web.sources_valides(c.sources, trouvees)])
            if candidats.empty:
                continue
            candidats = candidats.reindex(columns=["nom", "commune", "site_web", "sources"])
            candidats[["commune", "site_web"]] = candidats[["commune", "site_web"]].fillna("")
            connus = _deja_connus(candidats)
            for (_, c), connu in zip(candidats.iterrows(), connus):
                ligne = {"region": region, "categorie": categorie, "nom": c["nom"], "commune": c["commune"]}
                if connu or _deja_connu(c["nom"], c["commune"]):            # aussi par sigle (INSA, EM...)
                    lignes.append({**ligne, "statut": "déjà connu"})
                    continue
                # vérification gratuite par le site s'il est donné, sinon recherche web dédiée
                sur_site = recherche_web.site_confirme(c["site_web"], c["nom"])
                verif = ({"verifie": True, "raison": "confirmé par son site", "nom": c["nom"], "commune": c["commune"],
                          "nom_officiel": c["nom"], "commune_officielle": c["commune"], "uai": None,
                          "site_web": c["site_web"], "type": _type(f"{c['nom']} {categorie}"),
                          "sources": [c["site_web"], *recherche_web.sources_valides(c["sources"], trouvees)],
                          "personnes": []}
                         if sur_site else verifier(c["nom"], c["commune"]))
                ligne["commune"] = ligne["commune"] or verif.get("commune_officielle") or ""
                if not verif["verifie"]:
                    lignes.append({**ligne, "statut": "non vérifié", "detail": verif["raison"]})
                    continue
                connu = _deja_connu(verif.get("nom_officiel") or c["nom"], ligne["commune"])
                if connu:                                            # nom officiel déjà dans la base
                    lignes.append({**ligne, "statut": "déjà connu", "identifiant": connu})
                    continue
                if simulation:
                    lignes.append({**ligne, "statut": "vérifié (simulation)", "detail": verif["raison"]})
                    continue
                identifiant, action = ajouter(verif, f"découverte web : {categorie}, {region}")
                lignes.append({**ligne, "statut": action, "identifiant": identifiant, "detail": verif["raison"]})
    return pd.DataFrame(lignes)
