"""
A2 – établissements INTROUVABLES dans la base (« non trouvé ») : enquête AVANT le résultat final.

  1. lecture de l'article (gratuit, Groq d'abord) : nom complet et commune -> nouvel essai de rattachement ;
  2. sinon vérification web (A1a : verification_etab.verifier, recherche web Claude plafonnée) ;
     l'établissement existe -> ajouté à la base (UAI ou identifiant NE-, jamais de doublon) et le fait y est rattaché ;
  3. sinon : il reste « non trouvé » et va dans « À vérifier » avec la raison (une personne décide).
Chaque résultat est gardé en mémoire (une relance ne refait ni ne repaie rien).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pandas as pd
from pydantic import BaseModel

from config import CONFIG, RACINE
from outils import llm, memoire, recherche_chauds as rc, recherche_web, referentiel, verification_etab
from outils.referentiel import cle_un

I = CONFIG["a2"]["inconnus"]
CHAMPS = ["uai", "nom_base", "ville_base", "departement_base", "type_base", "secteur", "rattachement", "candidats"]


class Identite(BaseModel):
    etablissement: str | None = None
    commune: str | None = None
    type: str | None = None
    pays: str | None = None


ETRANGER = "hors périmètre (étranger)"


def _texte(fait: pd.Series) -> str:
    try:
        url = rc._adresse_reelle(fait)
        if url and rc.presse.domaine(url) not in CONFIG["a2"]["lecture_articles"]["sites_bloques"] \
                and rc._lecture_autorisee(url):
            return recherche_web.lire_page(url)[:5000]
    except Exception:
        pass
    return ""


def _par_lecture(fait: pd.Series) -> pd.Series | None:
    """Nom complet lu dans l'article -> nouvel essai de rattachement (gratuit)."""
    texte = _texte(fait)
    if len(texte) < 200:
        return None
    consignes = (RACINE / "prompts" / "identification.md").read_text(encoding="utf-8")
    try:
        v = llm.appeler_llm("identification", [{"role": "user", "content": f"TITRE : {fait['titre']}\nTEXTE : {texte}"}],
                            systeme=consignes, schema=Identite).donnees
    except llm.EchecLLM:
        return None
    pays_france = set(CONFIG["a2"].get("etranger", {}).get("pays_france", ["france"]))
    if v.pays and cle_un(v.pays) not in pays_france:            # à l'étranger : hors cible, aucune recherche web
        return pd.Series({"rattachement": ETRANGER, "etablissement": v.etablissement or fait["etablissement"],
                          "commune": v.commune or ""})
    source = set(cle_un(f"{fait['titre']} {texte}").split())
    if not v.etablissement or not set(cle_un(v.etablissement).split()) <= source:      # anti-invention
        return None
    commune = v.commune if v.commune and set(cle_un(v.commune).split()) <= source else fait.get("commune")
    essai = fait.copy()
    essai["etablissement"], essai["commune"] = v.etablissement, commune
    resultat = rc.rattacher(pd.DataFrame([essai])).iloc[0]
    return resultat if resultat["rattachement"] != "non trouvé" else None


def _par_web(fait: pd.Series) -> tuple[dict | None, str]:
    """Vérification web (A1a) puis ajout à la base sans doublon."""
    if not I["recherche_web"] or recherche_web.recherches_restantes() <= 0:
        return None, "recherche web non faite (plafond atteint)"
    verif = verification_etab.verifier(fait["etablissement"], fait.get("commune") or None)
    officiel = verif.get("nom_officiel")
    if officiel and cle_un(officiel) != cle_un(fait["etablissement"]):        # nom officiel différent : réessai
        essai = fait.copy()
        essai["etablissement"] = officiel
        essai["commune"] = verif.get("commune_officielle") or fait.get("commune")
        r = rc.rattacher(pd.DataFrame([essai])).iloc[0]
        if str(r["rattachement"]).startswith("rattaché") and r.get("uai"):
            doc = referentiel.collection().find_one({"uai": r["uai"]}) or {}
            if doc:
                return doc, f"retrouvé sous son nom officiel « {officiel} »"
    if not verif.get("verifie"):
        return None, f"introuvable même après recherche web ({verif.get('raison', '?')})"
    identifiant, action = verification_etab._ajouter_etablissement(verif, "A2 – cas de presse (vérifié web)")
    if not identifiant:                                                                         # établissement retiré à la demande : le cas de presse est ignoré, rien n'est recréé
        return None, f"établissement {action}"
    doc = referentiel.collection().find_one({"_id": identifiant}) or {}
    return doc, f"établissement {action} dans la base après vérification web"


def _un(fait: pd.Series) -> dict:
    cle = f"{fait.get('cle_titre')}|{fait.get('etablissement')}|{fait.get('commune')}"
    garde = memoire.lire("inconnus_v3", cle, timedelta(hours=CONFIG["a2"]["google_news"]["memoire_heures"]))
    if garde is not None:
        return garde["resultat"]
    try:
        trouve = _par_lecture(fait)
        if trouve is not None and trouve["rattachement"] == ETRANGER:
            resultat = {"rattachement": ETRANGER, "raison": "établissement à l'étranger (hors périmètre France)"}
        elif trouve is not None:
            resultat = {**{c: trouve.get(c, "") for c in CHAMPS}, "etablissement": trouve["etablissement"],
                        "commune": trouve.get("commune") or "", "raison": "nom complet lu dans l'article"}
            resultat["rattachement"] = (resultat["rattachement"] + " (après lecture de l'article)"
                                        if resultat["rattachement"].startswith("rattaché") else resultat["rattachement"])
        else:
            doc, raison = _par_web(fait)
            if doc:
                resultat = {"uai": doc["uai"], "nom_base": doc["nom"], "ville_base": doc.get("ville", ""),
                            "departement_base": doc.get("departement", ""), "type_base": doc.get("type", ""),
                            "secteur": str(doc.get("secteur") or "").capitalize(), "candidats": "",
                            "rattachement": ("rattaché (après vérification web)" if doc.get("dans_perimetre")
                                             else "hors périmètre"), "raison": raison}
            else:
                resultat = {"raison": raison}
    except Exception as erreur:                           # pas mémorisé : retenté au prochain lancement
        return {"raison": f"problème technique ({type(erreur).__name__}) : à revoir"}
    memoire.ecrire("inconnus_v3", cle, {"resultat": resultat})
    return resultat


def rechercher(cas: pd.DataFrame) -> int:
    """Enquête sur les faits « non trouvé ». Renvoie le nombre d'établissements retrouvés ou ajoutés."""
    for colonne in ["proposition_uai", "proposition_nom", "proposition_confiance", "proposition_raison"]:
        if colonne not in cas:
            cas[colonne] = ""
    if not I["actif"] or cas.empty:
        return 0
    recherche_web.RW["plafond_par_lancement"] = recherche_web.recherches_faites() + I["max_recherches_web"]
    cibles = cas.index[cas["rattachement"].eq("non trouvé") & cas["etablissement"].notna()
                       & cas["type_fait"].ne("")][: I["max_cas"]]
    retrouves = 0
    with ThreadPoolExecutor(max_workers=I["paralleles"]) as groupe:
        for n, (i, r) in enumerate(zip(cibles, groupe.map(lambda i: _un(cas.loc[i]), cibles)), start=1):
            print(f"  établissements introuvables : enquête {n}/{len(cibles)}", end="\r", flush=True)
            if r.get("rattachement"):
                for colonne in CHAMPS:
                    if colonne in r or r["rattachement"] != ETRANGER:
                        cas.at[i, colonne] = r.get(colonne, "")
                if r.get("etablissement"):
                    cas.at[i, "etablissement"], cas.at[i, "commune"] = r["etablissement"], r.get("commune", "")
                retrouves += r["rattachement"] != "non trouvé"
            cas.at[i, "proposition_raison"] = r.get("raison", "")
    print()
    return retrouves
