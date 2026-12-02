"""
Import d'un fichier (PDF, Word, Excel, CSV, texte...) dans la base des établissements.

  analyser(nom_fichier)      -> lit le fichier, extrait établissements + personnes (LLM ou colonnes), applique le
                                contrôle anti-invention, garde le résultat sur disque (pas de 2e appel LLM)
  comparer(analyse)          -> rattache chaque établissement au référentiel et compare chaque information
                                (identique / différent / nouveau / déjà connu) et chaque personne
  enregistrer(comparaison)   -> écrit dans MongoDB UNIQUEMENT ce qui est vérifié par une source indépendante du
                                fichier ; ajoute les établissements inconnus confirmés par la recherche web

Règles :
  - le fichier n'est pas une preuve : il dit quoi chercher ;
  - fichier plus ancien que nos données -> ses valeurs différentes sont ignorées (nos données sont plus récentes) ;
  - valeur nouvelle ou différente -> enregistrée seulement si le site de l'établissement la confirme ;
  - personnes -> en attente (fichier d'analyse), vérifiées après A2 pour les établissements Chauds ;
  - un téléphone de document est celui de l'établissement ; le fax est ignoré ; une valeur absente du texte est refusée.
"""
from __future__ import annotations

import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from string import Template

import pandas as pd
from pydantic import BaseModel, Field
from rapidfuzz import fuzz

from config import CONFIG, RACINE
from contrats import _telephone_e164
from outils import llm, personnes, recherche_web, referentiel, verification_etab
from outils.lecture import lire_document, lire_tableau
from outils.referentiel import cle_texte

R = CONFIG["import_fichier"]
SEUILS = CONFIG["a1a"]["correspondance"]


# ---------------------------------------------------------------------------
# Format extrait (contrat de sortie du LLM)
# ---------------------------------------------------------------------------
class PersonneExtraite(BaseModel):
    civilite: str | None = None
    nom: str = Field(min_length=1)
    prenom: str | None = None
    fonction: str = Field(min_length=1)
    email: str | None = None
    telephone: str | None = None


class EtablissementExtrait(BaseModel):
    uai: str | None = None
    nom: str = Field(min_length=1)
    commune: str | None = None
    adresse: str | None = None
    code_postal: str | None = None
    telephone: str | None = None
    email: str | None = None
    site_web: str | None = None
    formations: list[str] = []
    personnes: list[PersonneExtraite] = []


class Extraction(BaseModel):
    date_document: str | None = None          # AAAA-MM-JJ si une date de publication est écrite
    etablissements: list[EtablissementExtrait] = []


# ---------------------------------------------------------------------------
# Normalisation et contrôle anti-invention
# ---------------------------------------------------------------------------
def _cle(valeur) -> str:
    return cle_texte(pd.Series([valeur or ""]))[0]


def _chiffres(valeur) -> str:
    return re.sub(r"\D", "", valeur or "")


def _normaliser(champ: str, valeur):
    if not valeur:
        return ""
    if champ in {"telephone", "telephone_fixe", "mobile"}:
        return _telephone_e164(valeur) or _chiffres(valeur)
    if champ == "email":
        return valeur.strip().lower()
    if champ == "site_web":
        return re.sub(r"^https?://(www\.)?|/+$", "", valeur.strip().lower())
    return _cle(valeur)


def _present(champ: str, valeur: str, texte: str, mots_texte: set[str], texte_chiffres: str) -> bool:
    """La valeur doit être écrite dans le texte source (sinon le LLM l'a inventée ou déformée).
    Pour les textes (noms, adresses), chaque mot doit être présent : dans un tableau PDF, un nom peut être
    coupé sur deux lignes avec d'autres colonnes au milieu."""
    if champ == "uai":
        return valeur.upper() in texte.upper()
    if champ == "telephone":
        return len(_chiffres(valeur)) >= 9 and _chiffres(valeur) in texte_chiffres
    if champ == "email":
        return valeur.lower() in texte.lower()
    mots = set(_cle(valeur).split())
    return bool(mots) and mots <= mots_texte


def _filtrer(extraction: Extraction, texte: str, page: int, rejets: dict) -> list[dict]:
    """Supprime toute valeur absente du texte source et compte les rejets par type."""
    mots_texte, texte_chiffres = set(_cle(texte).split()), _chiffres(texte)

    def garder(champ, valeur):
        if not valeur:
            return None
        if _present(champ, valeur, texte, mots_texte, texte_chiffres):
            return valeur
        rejets[champ] = rejets.get(champ, 0) + 1
        return None

    sortie = []
    for etab in extraction.etablissements:
        if not garder("nom", etab.nom):
            continue
        fiche = {"page": page, "nom": etab.nom, "uai": (garder("uai", etab.uai) or "").upper() or None}
        for champ in ["commune", "adresse", "code_postal", "telephone", "email", "site_web"]:
            fiche[champ] = garder(champ, getattr(etab, champ))
        fiche["formations"] = [f for f in etab.formations if garder("formation", f)]
        personnes = []
        for p in etab.personnes:
            if not garder("personne", p.nom) or (p.prenom and not garder("personne", p.prenom)):
                continue
            telephone = garder("telephone", p.telephone) if R["telephones_personnes"] else None
            if telephone and _chiffres(telephone) == _chiffres(fiche["telephone"]):
                telephone = None                          # le standard de l'établissement n'est pas une ligne perso
            personnes.append({"civilite": p.civilite, "nom": p.nom, "prenom": p.prenom, "fonction": p.fonction,
                              "email": garder("email", p.email), "telephone": telephone})
        fiche["personnes"] = personnes
        sortie.append(fiche)
    return sortie


# ---------------------------------------------------------------------------
# 1. Analyse (LLM pour les documents, reconnaissance des colonnes pour les tableaux)
# ---------------------------------------------------------------------------
def _chemin_import(nom_fichier: str) -> Path:
    dossier = (RACINE / CONFIG["a1a"]["dossier_imports"]).resolve()
    dossier.mkdir(parents=True, exist_ok=True)
    chemin = (dossier / nom_fichier).resolve()
    if dossier not in chemin.parents or not chemin.exists():
        raise FileNotFoundError(f"fichier introuvable dans {CONFIG['a1a']['dossier_imports']} : {nom_fichier}")
    return chemin


def _moities(texte: str) -> list[str] | None:
    """Coupe une page en deux moitiés ; chacune garde l'en-tête du tableau (lignes du haut)."""
    lignes = texte.splitlines()
    entete, corps = lignes[:R["lignes_entete"]], lignes[R["lignes_entete"]:]
    if len(corps) < 4:
        return None
    # on coupe juste AVANT une ligne qui commence une fiche (ligne avec un code UAI), la plus proche du milieu :
    # jamais au milieu d'une fiche (sinon un nom sur deux lignes serait coupé en deux « établissements »)
    motif = re.compile(CONFIG["contrat"]["motif_uai"].strip("^$"))
    debuts = [i for i, ligne in enumerate(corps) if i > 0 and motif.search(ligne)]
    milieu = min(debuts, key=lambda i: abs(i - len(corps) / 2)) if debuts else len(corps) // 2
    return ["\n".join(entete + corps[:milieu]), "\n".join(entete + corps[milieu:])]


def _analyser_morceau(morceau: dict, profondeur: int = 0) -> tuple[list[dict], dict, str]:
    rejets: dict = {}
    systeme = (RACINE / "prompts" / "extraction_document.md").read_text(encoding="utf-8")
    try:
        reponse = llm.appeler_llm("extraction", [{"role": "user", "content": morceau["texte"]}],
                                  systeme=systeme, schema=Extraction)
    except llm.EchecLLM as erreur:
        # page trop chargée (réponse coupée, JSON invalide) : on la coupe en deux et on recommence
        moities = _moities(morceau["texte"]) if profondeur < R["decoupage_max"] else None
        if not moities:
            return [], {"page_en_echec": 1}, str(erreur)[:200]
        resultats = [_analyser_morceau({**morceau, "texte": m}, profondeur + 1) for m in moities]
        if any(r[1].get("page_en_echec") for r in resultats):
            return [], {"page_en_echec": 1}, resultats[0][2]
        fiches = [f for r in resultats for f in r[0]]
        cumul = pd.DataFrame([r[1] for r in resultats]).sum().astype(int).to_dict()
        return fiches, cumul, resultats[0][2]
    fiches = _filtrer(reponse.donnees, morceau["texte"], morceau["page"], rejets)
    date = _date_valide(reponse.donnees.date_document, morceau["texte"])
    if date:
        fiches.append({"date_document": date, "page": morceau["page"]})
    return fiches, rejets, reponse.fournisseur


def _date_valide(date: str | None, texte: str) -> str | None:
    """La date n'est gardée que si son année est écrite dans le texte (anti-invention)."""
    try:
        jour = datetime.fromisoformat((date or "").strip()).date()
    except ValueError:
        return None
    return jour.isoformat() if str(jour.year) in texte else None


CHAMPS_TABLEAU = ["uai", "nom", "commune", "adresse", "code_postal", "telephone", "email", "site_web",
                  "personne_civilite", "personne_nom", "personne_prenom", "personne_fonction", "personne_email"]


class Colonnes(BaseModel):
    colonnes: dict[str, str | None]


def _analyser_tableau(tableau: pd.DataFrame) -> tuple[list[dict], dict, list[str]]:
    exemple = tableau.head(R["lignes_exemple_tableau"]).to_csv(sep=";", index=False)
    systeme = Template((RACINE / "prompts" / "colonnes_tableau.md").read_text(encoding="utf-8")).substitute(
        champs=", ".join(CHAMPS_TABLEAU))
    reponse = llm.appeler_llm("extraction", [{"role": "user", "content": exemple}], systeme=systeme, schema=Colonnes)
    # anti-invention : seules les colonnes qui existent vraiment sont gardées
    colonnes = {champ: col for champ, col in reponse.donnees.colonnes.items()
                if champ in CHAMPS_TABLEAU and col in tableau.columns}
    if "nom" not in colonnes and "uai" not in colonnes:
        return [], {"colonnes_non_reconnues": 1}, [reponse.fournisseur]
    t = pd.DataFrame({champ: tableau[col].astype(str).str.strip() for champ, col in colonnes.items()})
    t = t.reindex(columns=CHAMPS_TABLEAU, fill_value="")
    t["cle_groupe"] = t["uai"].str.upper().where(t["uai"].ne(""), cle_texte(t["nom"] + " " + t["commune"]))
    fiches = []
    for _, groupe in t.groupby("cle_groupe", sort=False):
        premiere = groupe.iloc[0]
        personnes = groupe[groupe["personne_nom"].ne("")]
        fiches.append({
            "page": int(groupe.index[0]) + 2,                 # numéro de ligne dans le fichier (en-tête = ligne 1)
            "nom": premiere["nom"], "uai": premiere["uai"].upper() or None,
            **{c: premiere[c] or None for c in ["commune", "adresse", "code_postal", "telephone", "email", "site_web"]},
            "formations": [],
            "personnes": [{"civilite": p["personne_civilite"] or None, "nom": p["personne_nom"],
                           "prenom": p["personne_prenom"] or None, "fonction": p["personne_fonction"] or "Non précisée",
                           "email": p["personne_email"] or None, "telephone": None}
                          for _, p in personnes.iterrows()]})
    return fiches, {}, [reponse.fournisseur]


def _fichier_analyse(empreinte: str) -> Path:
    dossier = RACINE / R["dossier_analyses"]
    dossier.mkdir(parents=True, exist_ok=True)
    return dossier / f"{empreinte}.json"


def _assembler(analyse: dict) -> dict:
    """Recalcule fiches, date, rejets et fournisseurs à partir des résultats page par page."""
    resultats = analyse["resultats_pages"]
    tout = [f for r in resultats for f in r["fiches"]]
    # date de la PREMIÈRE page qui en contient une (page de garde), pas une date citée plus loin
    dates = sorted((f["page"], f["date_document"]) for f in tout if "date_document" in f)
    analyse.update({
        "fiches": [f for f in tout if "date_document" not in f],
        "date_document": dates[0][1] if dates else None,
        "rejets": pd.DataFrame([r["rejets"] for r in resultats]).sum().astype(int).to_dict() if resultats else {},
        "fournisseurs": pd.Series([r["fournisseur"] for r in resultats if not r["echec"]]).value_counts().to_dict(),
        "pages_en_echec": [r["page"] for r in resultats if r["echec"]]})
    return analyse


def _analyser_pages(morceaux: list[dict], indices: list[int]) -> dict[int, dict]:
    with ThreadPoolExecutor(max_workers=R["paralleles"]) as groupe:
        sorties = list(groupe.map(_analyser_morceau, [morceaux[i] for i in indices]))
    return {i: {"page": morceaux[i]["page"], "fiches": fiches, "rejets": rejets, "fournisseur": fournisseur,
                "echec": bool(rejets.get("page_en_echec"))}
            for i, (fiches, rejets, fournisseur) in zip(indices, sorties)}


def analyser(nom_fichier: str, relancer: bool = False) -> dict:
    """Extrait établissements + personnes du fichier. Le résultat est gardé page par page :
    une nouvelle analyse ne refait QUE les pages en échec (les autres ne sont ni relues ni repayées)."""
    chemin = _chemin_import(nom_fichier)
    empreinte = hashlib.sha256(chemin.read_bytes()).hexdigest()[:16]
    sauvegarde = _fichier_analyse(empreinte)
    garde = json.loads(sauvegarde.read_text(encoding="utf-8")) if sauvegarde.exists() and not relancer else None
    if garde and not garde.get("pages_en_echec") and "resultats_pages" in garde:
        return garde

    extension = chemin.suffix.lower()
    if extension in R["extensions_tableau"]:
        fiches, rejets, fournisseurs = _analyser_tableau(lire_tableau(chemin))
        analyse = {"fichier": nom_fichier, "empreinte": empreinte, "date": _maintenant(), "nb_morceaux": 1,
                   "resultats_pages": [{"page": 1, "fiches": fiches, "rejets": rejets,
                                        "fournisseur": fournisseurs[0], "echec": not fiches and bool(rejets)}]}
    elif extension in R["extensions_document"]:
        morceaux = lire_document(chemin)
        if len(morceaux) > R["pages_max"]:
            raise ValueError(f"fichier trop long : {len(morceaux)} pages/morceaux, maximum {R['pages_max']} "
                             "(config.yaml -> import_fichier.pages_max). Découper le fichier ou augmenter la limite.")
        anciens = {i: r for i, r in enumerate(garde["resultats_pages"])} if garde and "resultats_pages" in garde \
            and len(garde["resultats_pages"]) == len(morceaux) else {}
        a_faire = [i for i in range(len(morceaux)) if i not in anciens or anciens[i]["echec"]]
        nouveaux = _analyser_pages(morceaux, a_faire)
        analyse = {"fichier": nom_fichier, "empreinte": empreinte, "date": _maintenant(), "nb_morceaux": len(morceaux),
                   "pages_relancees": len(a_faire) if anciens else 0,
                   "resultats_pages": [nouveaux.get(i) or anciens[i] for i in range(len(morceaux))]}
    else:
        raise ValueError(f"type de fichier non pris en charge : {extension}")

    analyse = _assembler(analyse)
    sauvegarde.write_text(json.dumps(analyse, ensure_ascii=False, indent=1), encoding="utf-8")
    return analyse


def _maintenant() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 2. Comparaison avec la base
# ---------------------------------------------------------------------------
def _plus_recent(date_document: str | None, date_base: str | None) -> bool:
    """Le fichier est-il plus récent que nos données ? Date inconnue = non (nos données gardent la priorité)."""
    if not date_document:
        return False
    return not date_base or date_document > date_base[:10]


def comparer(analyse: dict) -> dict:
    fiches = pd.DataFrame(analyse["fiches"])
    vide = pd.DataFrame()
    if fiches.empty:
        return {"analyse": analyse, "etablissements": vide, "champs": vide, "personnes": vide}
    date_document = analyse.get("date_document")

    # a) rattachement : par UAI, sinon par nom + commune (mêmes règles que la vérification de listes)
    verif = referentiel.verifier_liste(pd.DataFrame({"uai": fiches["uai"].fillna(""), "nom": fiches["nom"],
                                                     "ville": fiches["commune"].fillna("")}), "import")
    fiches["uai_base"] = verif["uai_trouve"].where(verif["statut"].eq("vérifié"), "")
    fiches["rattachement"] = verif["statut"]
    docs = {d["uai"]: d for d in referentiel.collection().find({"_id": {"$in": fiches["uai_base"].tolist()}})}

    lignes_etab, lignes_champs, lignes_personnes = [], [], []
    for _, f in fiches.iterrows():
        doc = docs.get(f["uai_base"])
        personnes = f["personnes"] if isinstance(f["personnes"], list) else []
        if doc is None:
            lignes_etab.append({"page": f["page"], "nom": f["nom"], "commune": f["commune"], "uai": f["uai"],
                                "statut": "inconnu de la base", "detail": f["rattachement"], "nom_base": ""})
            lignes_personnes += [{"uai": "", "etablissement": f["nom"], **p, "statut": "en attente", "page": f["page"]}
                                 for p in personnes]
            continue
        meme_uai = (f["uai"] or "").upper() == doc["uai"]
        nom_ok = verification_etab.meme_nom(f["nom"], doc["nom"])
        lignes_etab.append({"page": f["page"], "nom": f["nom"], "commune": f["commune"], "uai": doc["uai"],
                            "statut": "reconnu" if meme_uai or nom_ok else "reconnu, nom différent",
                            "detail": "" if nom_ok else "même UAI, nom écrit autrement" if meme_uai else "",
                            "nom_base": doc["nom"]})
        complements = doc.get("complements", {})
        for champ in R["champs_etablissement"]:
            valeur = f.get(champ)
            if not isinstance(valeur, str) or not valeur.strip():     # absent du fichier (None ou vide)
                continue
            deja = complements.get(champ) or {}
            officiel, nouveau = _normaliser(champ, doc.get(champ)), _normaliser(champ, valeur)
            if deja and nouveau == _normaliser(champ, deja.get("valeur")):
                statut = "déjà connu"
            elif nouveau == officiel:
                statut = "identique"                    # confirme la donnée officielle
            elif officiel and not _plus_recent(date_document, doc.get("date_mise_a_jour")):
                statut = "plus ancien que la base"      # nos données sont plus récentes : ignoré
            elif recherche_web.site_confirme(doc.get("site_web"), valeur, champ):
                statut = "vérifié par le site"          # nouveau (ou plus récent) et confirmé par le site officiel
            else:
                statut = "non vérifié"                  # pas enregistré
            lignes_champs.append({"uai": doc["uai"], "nom": doc["nom"], "champ": champ, "valeur_fichier": valeur,
                                  "valeur_base": doc.get(champ) or "", "statut": statut, "page": f["page"],
                                  "site": doc.get("site_web") or ""})
        lignes_personnes += [{"uai": doc["uai"], "etablissement": doc["nom"], **p, "statut": "en attente",
                              "page": f["page"]} for p in personnes]
    return {"analyse": analyse, "etablissements": pd.DataFrame(lignes_etab), "champs": pd.DataFrame(lignes_champs),
            "personnes": pd.DataFrame(lignes_personnes)}


# ---------------------------------------------------------------------------
# 3. Enregistrement dans la fiche de chaque établissement
# ---------------------------------------------------------------------------
def _source(analyse: dict, page) -> dict:
    return {"fichier": analyse["fichier"], "page": int(page), "date": _maintenant()}


A_ENREGISTRER = {"identique": "référentiel officiel", "vérifié par le site": "site de l'établissement"}


def enregistrer(comparaison: dict, verifier_inconnus: bool = False) -> dict:
    """Écrit uniquement ce qui est vérifié. Les personnes restent en attente (vérification après A2)."""
    analyse, champs, etabs = comparaison["analyse"], comparaison["champs"], comparaison["etablissements"]
    nb_champs = 0
    if not champs.empty:
        for uai, groupe in champs[champs["statut"].isin(A_ENREGISTRER)].groupby("uai"):
            modifications = {}
            for _, c in groupe.iterrows():
                verifie_par = A_ENREGISTRER[c["statut"]] + (f" ({c['site']})" if c["statut"] == "vérifié par le site" else "")
                modifications[f"complements.{c['champ']}"] = {
                    "valeur": c["valeur_fichier"], "statut": c["statut"], "verifie_par": verifie_par,
                    "date_verification": _maintenant(), "source_indication": _source(analyse, c["page"])}
            referentiel.collection().update_one({"_id": uai}, {"$set": modifications})
            nb_champs += len(modifications)

    confirmees = 0
    pers = comparaison["personnes"]
    if not pers.empty:
        for (uai, page), groupe in pers[pers["uai"].ne("")].groupby(["uai", "page"]):
            confirmees += personnes.confirmer_par_fichier(uai, groupe.to_dict("records"), analyse, page)

    ajoutes, non_verifies = [], []
    inconnus = etabs[etabs["statut"].eq("inconnu de la base")] if not etabs.empty else etabs
    if verifier_inconnus:
        for _, e in inconnus.iterrows():
            verif = verification_etab.verifier(e["nom"], e["commune"] if isinstance(e["commune"], str) else None)
            if verif["verifie"]:
                identifiant, action = verification_etab.ajouter(verif, f"fichier {analyse['fichier']} + vérification web")
                ajoutes.append(f"{e['nom']} -> {identifiant} ({action})")
            else:
                non_verifies.append(f"{e['nom']} : {verif['raison']}")
    return {"informations_enregistrees": nb_champs, "etablissements_ajoutes": ajoutes,
            "etablissements_non_verifies": non_verifies, "recherches_web_utilisees": recherche_web.recherches_faites(),
            "personnes_deja_en_base_confirmees": confirmees,
            "personnes": "les autres restent en attente (recherche approfondie après A2 pour les Chauds)"}


def resumer(comparaison: dict) -> str:
    """Résumé pour l'agent et pour l'écran."""
    a, etabs, champs, pers = (comparaison[k] for k in ["analyse", "etablissements", "champs", "personnes"])
    n = R["nb_details"]
    texte = (f"Fichier : {a['fichier']} – {a['nb_morceaux']} page(s)/morceau(x) lus, {len(a['fiches'])} établissements "
             f"extraits (LLM : {a['fournisseurs']}).\nDate du document : {a.get('date_document') or 'inconnue'} "
             f"(si inconnue ou plus ancienne que nos données, ses valeurs différentes sont ignorées).\n"
             f"Valeurs refusées car absentes du fichier : {a['rejets'] or 0}")
    if a.get("pages_en_echec"):
        texte += (f"\n⚠️ {len(a['pages_en_echec'])} page(s) en échec (LLM indisponible) : {a['pages_en_echec']}. "
                  "Relancer l'import ne refera QUE ces pages.")
    texte += (f"\nDépense Claude de ce lancement : {llm.depense_claude():.3f} $ "
              f"(plafond {CONFIG['relais']['budget_claude_usd']} $).")
    if a.get("pages_relancees"):
        texte += f"\n{a['pages_relancees']} page(s) relancée(s) ; les autres viennent de l'analyse précédente."
    if not etabs.empty:
        texte += "\n\nÉTABLISSEMENTS :\n" + etabs["statut"].value_counts().to_string()
        inconnus = etabs[etabs["statut"].eq("inconnu de la base")]
        if not inconnus.empty:
            texte += (f"\n\nInconnus de la base ({len(inconnus)}) : à vérifier par recherche web avant tout ajout "
                      f"(environ {len(inconnus)} à {len(inconnus) * CONFIG['recherche_web']['recherches_par_question']} "
                      f"recherches, plafond {CONFIG['recherche_web']['plafond_par_lancement']}) :\n"
                      + inconnus.head(n)[["page", "nom", "commune", "uai", "detail"]].to_string(index=False))
        autres = etabs[etabs["statut"].eq("reconnu, nom différent")]
        if not autres.empty:
            texte += "\n\nReconnus mais nom différent :\n" + autres.head(n)[["nom", "uai", "nom_base"]].to_string(index=False)
    if not champs.empty:
        texte += ("\n\nINFORMATIONS (enregistrées seulement si « identique » ou « vérifié par le site ») :\n"
                  + pd.crosstab(champs["champ"], champs["statut"]).to_string())
        for statut, titre in [("plus ancien que la base", "Ignorées : le fichier est plus ancien que nos données"),
                              ("non vérifié", "Non vérifiées (pas enregistrées)")]:
            lignes = champs[champs["statut"].eq(statut)]
            if not lignes.empty:
                texte += (f"\n\n{titre} ({len(lignes)}, {min(n, len(lignes))} premières) :\n"
                          + lignes.head(n)[["uai", "nom", "champ", "valeur_fichier", "valeur_base"]].to_string(index=False))
    if not pers.empty:
        texte += (f"\n\nPERSONNES ({len(pers)}) : EN ATTENTE, non enregistrées. Elles seront vérifiées après A2 "
                  "pour les établissements Chauds.\n" + pers["fonction"].value_counts().to_string())
    return texte
