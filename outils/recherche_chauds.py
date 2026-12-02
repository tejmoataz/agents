"""
A2 – recherche des établissements CHAUDS (cas de harcèlement rapportés par la presse).

  chercher_chauds(departements)  -> collecte Google News RSS, pré-filtre, extraction (LLM), rattachement au
                                    référentiel, regroupement en cas, justification neutre
  enregistrer(resultat)          -> écrit les cas et le statut (qui ne peut que monter), puis recalcule les scores
  a_valider() / valider(...)     -> cas rapportés par un seul journal : décision humaine (confirmer / rejeter)
  recalculer_scores()            -> score de TOUS les établissements classés (gratuit, vectorisé)

Règles : sources extérieures uniquement (jamais le site de l'établissement) ; aucun nom de personne ;
justification écrite par le code (modèle de phrase), pas par le LLM ; tous les cas comptent (entre élèves,
adulte envers élève...) et la relation est toujours écrite ; Chaud automatique à partir de a2.journaux_min_chaud
journaux différents, sinon « à valider » par un humain ; établissements hors périmètre ignorés ;
public et privé (dont catholiques) traités de la même façon.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib import robotparser
from datetime import datetime, timedelta, timezone
from functools import cache
from string import Template
import httpx
import numpy as np
import pandas as pd
from pydantic import BaseModel
from pymongo import UpdateOne

from config import CONFIG, RACINE
from outils import llm, memoire, presse, recherche_web, referentiel, type_etablissement
from outils.referentiel import cle_texte, cle_un
from outils.texte import normaliser_libelle
from outils.verification_etab import meme_nom

A2 = CONFIG["a2"]
TYPES = A2["types_faits"]
_TYPE_PAR_CLE = {normaliser_libelle(t): t for t in TYPES}
ORDRE_STATUTS = {"froid": 0, "tiede": 1, "chaud": 2}
ACTION = A2["type_action"]
# Faits PRÉCIS de harcèlement ou de violence : seuls ces faits font un Chaud (règle confirmée le 24/11/2026). « plainte » et « enquête » seules (l'article ne dit pas de quoi il s'agit :
# argent, gestion, harcèlement ?) et « autre » (incendie, dégradation, intrusion...) ne suffisent pas : Tiède.
FAITS_FLOUS = {"plainte", "enquête"}
FAITS_PRECIS = set(TYPES) - FAITS_FLOUS - {"autre"}
_SECTIONS = [normaliser_libelle(s) for s in A2["sections_secondaires"]]
_GENERIQUES = {m for s in A2["mots_generiques"] for m in normaliser_libelle(s).split()}


@cache
def _mots_territoires() -> frozenset:
    """Mots des noms de régions et de départements, lus dans la base (pas écrits à la main)."""
    col = referentiel.collection()
    noms = [n for champ in ("region", "departement") for n in col.distinct(champ) if isinstance(n, str)]
    return frozenset(m for n in noms for m in cle_un(n).split())


def est_etranger(*textes) -> bool:
    """« Lycée français de la Nouvelle-Orléans », « université de Cambridge » : établissement à l'étranger."""
    E = A2.get("etranger", {})
    texte = " " + " ".join(cle_un(x) for x in textes if isinstance(x, str)) + " "
    return any(f" {m} " in texte for m in E.get("motifs", []) + E.get("mots", []))


def nom_precis(nom, commune=None) -> bool:
    """« lycée Ampère » est un nom ; « le lycée », « un collège », « une école à Nice » (article indéfini),
    « collège d'Aubagne » (= situé à Aubagne), « un lycée de la région Provence-Alpes-Côte d'Azur » n'en sont pas."""
    if cle_un(nom or "").split()[:1] in (["un"], ["une"], ["des"], ["deux"], ["plusieurs"]):
        return False
    mots = set(cle_un(nom or "").split()) - _GENERIQUES
    mots -= set(cle_un(commune or "").split())
    if mots and mots <= _mots_territoires():           # seulement un nom de région / département
        return False
    return bool(mots)


def nom_a_comparer(nom: str) -> str:
    """Retire les mots qui décrivent sans nommer : « établissement catholique des Chartreux » -> « Chartreux »."""
    mots = [m for m in cle_un(nom).split() if m not in _GENERIQUES]
    return " ".join(mots) or nom


def commune_valide(commune) -> str | None:
    """« près de Lyon », « région lyonnaise »... ne sont pas des communes précises."""
    if not isinstance(commune, str) or not commune.strip():
        return None
    return None if re.search(r"\b(pres|proche|autour|environs|region|metropole|agglomeration)\b",
                             cle_un(commune)) else commune.strip()


RELATIONS = A2["relations"]
_RELATION_PAR_CLE = {normaliser_libelle(r): r for r in RELATIONS}
NON_PRECISE = RELATIONS[-1]


NATURES = {"cas", "action", "exterieur", "incertain"}


def _nature_coherente(type_fait: str, nature: str) -> str:
    """La nature donnée par l'IA doit être cohérente avec le fait. Un fait PRÉCIS de harcèlement ou de violence (menaces, violences sexuelles, agression, harcèlement...) est un cas,
    même si l'article ne dit pas qui s'en prend à qui (jamais « incertain »). Une plainte, une enquête ou un fait « autre » n'est un cas que si l'article précise de quoi il s'agit :
    sinon « incertain » (Tiède). Les faits extérieurs (police, manifestation) et les actions de prévention ne changent pas."""
    if nature in ("exterieur", "action") or type_fait == ACTION:
        return nature
    return "cas" if type_fait in FAITS_PRECIS else "incertain"


class CasTitre(BaseModel):
    index: int
    etablissement: str | None = None
    commune: str | None = None
    type_fait: str = "autre"
    relation: str = ""
    nature: str = "cas"


class CasTitres(BaseModel):
    cas: list[CasTitre] = []


def _cle(serie: pd.Series) -> pd.Series:
    return cle_texte(serie.fillna("").astype(str))


def _maintenant() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 1-2. Requêtes et collecte
# ---------------------------------------------------------------------------
def nom_departement(departement: str) -> str:
    """« 69 - Rhône » (Onisep) -> « Rhône » (Annuaire de l'éducation)."""
    # le numéro commence TOUJOURS par un chiffre (01, 2A, 971) : « Bas-Rhin » ou « Val-d'Oise » ne sont pas coupés
    return re.sub(r"^\s*\d[\dAB]{0,2}\s*-\s*", "", str(departement or "")).strip()


def filtre_departement(departement: str) -> dict:
    """Les établissements du département, quelle que soit l'écriture (« Rhône » ou « 69 - Rhône »)."""
    return {"departement": {"$regex": f"^(\\d[\\dAB]{{0,2}}\\s*-\\s*)?{re.escape(nom_departement(departement))}$",
                            "$options": "i"}}


def principales_communes(departement: str) -> list[str]:
    """Les a2.villes_par_departement communes du département qui ont le plus d'établissements du périmètre
    (« Lyon 5e Arrondissement » compte pour « Lyon »)."""
    villes = pd.Series([d.get("ville", "") for d in referentiel.collection().find(
        {"departement": departement, "dans_perimetre": True}, {"ville": 1})], dtype=str)
    villes = villes.str.replace(r"\s+\d+\s*(e|er|eme)?\s+arrondissement$", "", regex=True, case=False).str.strip()
    return villes[villes.ne("")].value_counts().head(A2["villes_par_departement"]).index.tolist()


def construire_requetes(lieux: list[str]) -> list[str]:
    requetes = []
    for lieu in lieux:
        for groupe in A2["requetes"].values():
            requetes += [m.format(niveau=n, lieu=lieu) for m in groupe["modeles"] for n in groupe["niveaux"]
                         if "{niveau}" in m] + [m.format(lieu=lieu) for m in groupe["modeles"] if "{niveau}" not in m]
    return list(dict.fromkeys(" ".join(r.split()) for r in requetes))       # lieu vide : espaces en trop retirés


def _sites_presse(lignes: list[dict], nombre: int) -> list[str]:
    """Les `nombre` journaux qui ont publié le plus d'articles pertinents au 1er passage."""
    if not lignes:
        return []
    articles = prefiltrer(pd.DataFrame(lignes).reindex(columns=["titre", "resume", "domaine"]).fillna(""))
    exclus = set(A2["sites_presse"]["exclus"]) | set(A2["republication"])
    domaines = articles["domaine"][articles["domaine"].ne("") & ~articles["domaine"].isin(exclus)]
    return domaines.value_counts().head(nombre).index.tolist()


PROGRESSION = RACINE / "journaux" / "progression_a2.json"


def _progression(departements: list[str]) -> dict:
    """Ce qui est déjà fait pour CETTE liste de départements (reprise après un arrêt)."""
    cle = hashlib.sha1("|".join(departements).encode()).hexdigest()[:12]
    try:
        etat = json.loads(PROGRESSION.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        etat = {}
    return etat if etat.get("cle") == cle else {"cle": cle, "faits": [], "etapes": []}


def _noter(etat: dict, cle: str, quoi: str) -> None:
    if quoi not in etat[cle]:
        etat[cle].append(quoi)
    PROGRESSION.parent.mkdir(parents=True, exist_ok=True)
    PROGRESSION.write_text(json.dumps(etat, ensure_ascii=False), encoding="utf-8")


def _plein(articles: list[dict]) -> bool:
    """Google a renvoyé (presque) son maximum : il y a sans doute d'autres articles sur cette période."""
    return sum(a.get("source_api") == "google_news" for a in articles) >= A2["periodes"].get("seuil_plein", 80)


def _executer(travaux: list[tuple], departement: str, libelle: str) -> list[dict]:
    """Exécute les recherches. Recherche adaptative : une période « pleine » est remplacée par ses sous-périodes
    (années, puis trimestres, puis mois), jusqu'à ce que Google ne renvoie plus son maximum."""
    pile, lignes, faites, decoupees = list(travaux), [], 0, 0
    while pile:
        requete, periode = pile.pop(0)
        faites += 1
        print(f"  {libelle} {faites} (reste {len(pile)}, périodes redécoupées {decoupees})", end="\r", flush=True)
        trouves = presse.rechercher(requete, periode)
        lignes += [{**a, "departement": departement, "requete": requete} for a in trouves]
        if periode and A2["periodes"].get("adaptatif") and _plein(trouves):
            sous = presse.decouper(periode)
            if sous:
                pile[0:0] = [(requete, s) for s in sous]       # explorées tout de suite (la mémoire reste chaude)
                decoupees += 1
    print()
    return lignes


def collecter(departements: list[str]) -> pd.DataFrame:
    """Toutes les sources actives, département par département (département + principales communes, et par
    période d'un an), puis les journaux qui ont le plus publié (et ceux toujours interrogés), aussi par période
    pour explorer leurs archives. Tout est en mémoire : un arrêt (Ctrl+C) puis la même commande reprend."""
    lignes, periodes = [], presse.periodes()
    etat = _progression(departements)
    if etat["faits"]:
        print(f"Reprise : {len(etat['faits'])}/{len(departements)} départements déjà faits (repris de la mémoire)",
              flush=True)
    print(f"Sources actives : {', '.join(n for n in presse.actives() if presse.S[n].get('usage') != 'seconde_source')}"
          f" (+ 2e source : {', '.join(presse.actives())})", flush=True)
    for d, departement in enumerate(departements, start=1):
        lieux = [departement, *principales_communes(departement)]
        travaux = [(q, None) for q in construire_requetes(lieux)]
        if CONFIG["a2"]["periodes"]["sur"] == "departement":
            travaux += [(q, p) for q in construire_requetes([departement]) for p in periodes]
        entete = f"[{d}/{len(departements)}] " if len(departements) > 1 else ""
        deja = " (déjà fait : mémoire)" if departement in etat["faits"] else ""
        print(f"{entete}{departement} : {len(travaux)} recherches de départ ({', '.join(lieux)} ; {len(periodes)} périodes"
              f"{', redécoupées si pleines' if A2['periodes'].get('adaptatif') else ''}){deja}",
              flush=True)
        lignes += _executer(travaux, departement, "recherche")
        _noter(etat, "faits", departement)
    # journaux qui ont le plus publié + journaux toujours interrogés, aussi par période (archives)
    nombre = A2["sites_presse"]["nombre" if len(departements) == 1 else "nombre_plusieurs_departements"]
    sites = list(dict.fromkeys(_sites_presse(lignes, nombre) + A2["sites_presse"].get("toujours", [])))
    periodes_sites = [None, *(periodes if A2["periodes"].get("sur_journaux") else [])]
    requetes_sites = [(f"{q} site:{s}", p) for s in sites for q in construire_requetes([""]) for p in periodes_sites]
    print(f"  journaux interrogés directement ({len(sites)}) : {', '.join(sites)}", flush=True)
    lignes += _executer(requetes_sites, departements[0] if len(departements) == 1 else "", "recherche ciblée")
    _noter(etat, "etapes", "collecte")
    return mettre_en_forme(lignes)


def mettre_en_forme(lignes: list[dict]) -> pd.DataFrame:
    """Articles bruts -> tableau : clé du titre, nom lisible du journal, doublons retirés."""
    articles = pd.DataFrame(lignes, columns=["titre", "journal", "domaine", "lien", "date", "resume", "site_journal",
                                             "source_api", "departement", "requete"])
    articles["cle_titre"] = _cle(articles["titre"])
    # nom lisible du journal (« Le Progrès ») plutôt que son domaine (« www.leprogres.fr ») quand une source le donne
    lisibles = articles[~articles["journal"].fillna("").str.contains(r"\.[a-z]{2,}$", regex=True)]
    noms = lisibles.groupby("domaine")["journal"].agg(lambda s: s.mode().iloc[0]) if not lisibles.empty else {}
    articles["journal"] = articles["domaine"].map(noms).fillna(
        articles["journal"].fillna("").str.replace(r"^www\.", "", regex=True))
    # même article trouvé par plusieurs sources : on garde la version qui a le plus de texte (Webz.io)
    articles = articles.assign(_long=articles["resume"].fillna("").str.len()).sort_values("_long", ascending=False)
    return articles.drop_duplicates("cle_titre", ignore_index=True).drop(columns="_long")


# ---------------------------------------------------------------------------
# 3. Pré-filtre gratuit (vectorisé)
# ---------------------------------------------------------------------------
def prefiltrer(articles: pd.DataFrame) -> pd.DataFrame:
    texte = " " + _cle(articles["titre"] + " " + articles["resume"]) + " "
    motif = lambda mots: "|".join(re.escape(normaliser_libelle(m)) for m in mots)
    garder = (texte.str.contains(motif(A2["prefiltre"]["mots_etablissement"]))
              & texte.str.contains(motif(A2["prefiltre"]["mots_faits"])))
    return articles[garder].reset_index(drop=True)


# ---------------------------------------------------------------------------
# 4. Extraction (LLM) + anti-invention
# ---------------------------------------------------------------------------
def _extraire_lot(lot: pd.DataFrame) -> list[dict]:
    consignes = Template((RACINE / "prompts" / "extraction_cas.md").read_text(encoding="utf-8")).substitute(
        types=", ".join([*TYPES, ACTION]), relations=", ".join(RELATIONS), action=ACTION)
    longueur = A2["longueur_texte"]
    liste = "\n".join(f"{i}. {t} — {str(r)[:longueur]}" for i, t, r in zip(lot.index, lot["titre"], lot["resume"]))
    try:
        reponse = llm.appeler_llm("extraction_cas", [{"role": "user", "content": liste}],
                                  systeme=consignes, schema=CasTitres)
    except llm.EchecLLM:
        return None                                        # échec : rien n'est mémorisé, le lot sera relu
    sortie = []
    for cas in reponse.donnees.cas:
        if cas.index not in lot.index:
            continue
        source = set(cle_texte(pd.Series([f"{lot.at[cas.index, 'titre']} {lot.at[cas.index, 'resume']}"]))[0].split())
        present = lambda valeur: bool(valeur) and set(cle_un(valeur).split()) <= source
        type_fait = ACTION if normaliser_libelle(cas.type_fait) == normaliser_libelle(ACTION) else _TYPE_PAR_CLE.get(normaliser_libelle(cas.type_fait), "autre")
        sortie.append({"index": cas.index,
                       # la commune n'est pas retirée ici : « collège de Calvisson » est traité au rattachement
                       "etablissement": cas.etablissement
                       if present(cas.etablissement) and nom_precis(cas.etablissement) else None,
                       "commune": commune_valide(cas.commune) if present(cas.commune) else None,
                       "type_fait": type_fait,
                       "relation": _RELATION_PAR_CLE.get(normaliser_libelle(cas.relation), NON_PRECISE),
                       "nature": _nature_coherente(type_fait, cas.nature if cas.nature in NATURES else "cas")})
    return sortie


def _motif(mots: list[str]) -> str:
    return "|".join(re.escape(normaliser_libelle(m)) for m in mots)


def corriger_dates(cas: pd.DataFrame) -> pd.DataFrame:
    """« Il y a 10 ans : ... » dans un article de 2026 -> le fait date de 2016 (on retire N années à la date)."""
    if cas.empty:
        return cas
    # « y a » devient « ya » au nettoyage (règle des sigles) : on accepte les deux écritures
    annees = _cle(cas["titre"]).str.extract(r"\bil y ?a (\d{1,2}) ans?\b")[0].astype(float)
    dates = pd.to_datetime(cas["date"], errors="coerce")
    decalees = [d - pd.DateOffset(years=int(n)) if pd.notna(n) and pd.notna(d) else d for d, n in zip(dates, annees)]
    cas["date"] = pd.Series(decalees, index=cas.index).dt.strftime("%Y-%m-%d").fillna(cas["date"])
    return cas


def corriger_natures(cas: pd.DataFrame) -> pd.DataFrame:
    """Règles fixes du code (filet de sécurité, en plus du LLM) :
    - action de prévention -> nature « action » ;
    - mot « extérieur » (police, manifestation, drogue...) alors que le LLM dit « cas » -> « incertain » (un humain voit) ;
    - mot « incertain » (incendie, dégradation, intrusion...) alors que le LLM dit « cas » -> « incertain »."""
    if cas.empty:
        return cas
    cas["nature"] = cas.get("nature", pd.Series("cas", index=cas.index)).fillna("cas")
    cas.loc[cas["type_fait"].eq(ACTION), "nature"] = "action"
    titre = " " + _cle(cas["titre"]) + " "
    douteux = titre.str.contains(_motif(A2["mots_exterieurs"])) | titre.str.contains(_motif(A2["mots_incertains"]))
    cas.loc[douteux & cas["nature"].eq("cas"), "nature"] = "incertain"
    return cas


@cache
def _communes_connues() -> frozenset:
    return frozenset(c for c in referentiel.collection().distinct("cle_ville") if c)


@cache
def _departements_connus() -> dict:
    return {cle_un(nom_departement(d)): d for d in referentiel.collection().distinct("departement") if d}


def completer_lieu(cas: pd.DataFrame) -> pd.DataFrame:
    """Lieu lu dans le titre quand le LLM ne l'a pas donné : « Lyon 9e », « 11e arrondissement de Paris »,
    « aux Abymes » (-> Les Abymes), « au François », « à Brest », et le département cité (« Doubs »)."""
    if cas.empty:
        return cas
    cas["departement_cite"] = ""
    communes, departements = _communes_connues(), _departements_connus()
    for i, titre in cas["titre"].items():
        texte = str(titre)
        if not (isinstance(cas.at[i, "commune"], str) and cas.at[i, "commune"].strip()):
            m = (re.search(r"\b(Paris|Lyon|Marseille)\s*(\d{1,2})\s*(?:e|er|ème|eme)\b", texte, re.I)
                 or re.search(r"\b(\d{1,2})\s*(?:e|er|ème|eme)\s+arrondissement\s+de\s+(Paris|Lyon|Marseille)", texte, re.I))
            if m:
                ville, numero = (m.group(1), m.group(2)) if not m.group(1).isdigit() else (m.group(2), m.group(1))
                cas.at[i, "commune"] = f"{ville.capitalize()} {int(numero)}e"
            else:
                for prep, mot in re.findall(r"\b(à|au|aux|en)\s+((?:[A-ZÉÈÀÂÎÔ][\w'’-]+)(?:[\s-](?:[A-ZÉÈÀÂÎÔ][\w'’-]+|sur|en|de|du|la|les|lès|le))*)", texte):
                    article = {"au": "Le ", "aux": "Les "}.get(prep.lower(), "")
                    for candidat in (article + mot, mot):
                        if cle_un(candidat) in communes:
                            cas.at[i, "commune"] = candidat
                            break
                    if isinstance(cas.at[i, "commune"], str) and cas.at[i, "commune"]:
                        break
        mots_titre = " " + cle_un(texte) + " "
        cite = next((d for cle, d in departements.items() if len(cle) > 3 and f" {cle} " in mots_titre), "")
        cas.at[i, "departement_cite"] = cite
    return cas


def corriger_actions(cas: pd.DataFrame) -> pd.DataFrame:
    """Règle fixe : un titre avec un mot d'action et aucun fait grave est une action de prévention, quoi qu'en
    dise le LLM (qui ne répond pas toujours pareil)."""
    if cas.empty:
        return cas
    titre = " " + _cle(cas["titre"]) + " "
    action = titre.str.contains(_motif(A2["mots_actions"])) & ~titre.str.contains(_motif(A2["mots_faits_graves"]))
    cas.loc[action, "type_fait"] = ACTION
    return cas


def _memoire_lecture(articles: pd.DataFrame) -> tuple[list[dict], pd.DataFrame]:
    """Titres déjà lus par le LLM (mémoire) -> leurs faits ; et les titres restant à lire."""
    duree = timedelta(hours=A2["google_news"]["memoire_heures"])
    deja, a_lire = [], []
    for i, cle in articles["cle_titre"].items():
        garde = memoire.lire("lecture_titres_v2", cle, duree)
        if garde is None:
            a_lire.append(i)
        else:
            deja += [{**f, "index": i} for f in garde["faits"]]
    return deja, articles.loc[a_lire]


def extraire(articles: pd.DataFrame) -> pd.DataFrame:
    taille = A2["titres_par_appel"]
    tous = articles                                        # pour relier ensuite chaque fait à son article
    lignes, articles_a_lire = _memoire_lecture(articles)
    if len(articles_a_lire) < len(articles):
        print(f"  {len(articles) - len(articles_a_lire)} titres déjà lus (mémoire), {len(articles_a_lire)} à lire", flush=True)
    articles = articles_a_lire
    lots = [articles.iloc[debut:debut + taille] for debut in range(0, len(articles), taille)]
    with ThreadPoolExecutor(max_workers=A2["extraction_paralleles"]) as groupe:   # plusieurs lots en même temps
        for n, (lot, resultat) in enumerate(zip(lots, groupe.map(_extraire_lot, lots)), start=1):
            print(f"  extraction : lot {n}/{len(lots)}", end="\r", flush=True)
            lignes += resultat or []
            if resultat is not None:                       # mémoriser chaque titre lu (même sans fait)
                par_titre = {}
                for f in resultat:
                    par_titre.setdefault(f["index"], []).append({k: v for k, v in f.items() if k != "index"})
                for i in lot.index:
                    memoire.ecrire("lecture_titres_v2", lot.at[i, "cle_titre"], {"faits": par_titre.get(i, [])})
    print()
    cas = pd.DataFrame(lignes, columns=["index", "etablissement", "commune", "type_fait", "relation", "nature"])
    cas = corriger_dates(corriger_actions(cas.merge(tous, left_on="index", right_index=True).drop(columns="index")))
    return completer_lieu(corriger_natures(cas))


# ---------------------------------------------------------------------------
# 5. Rattachement au référentiel
# ---------------------------------------------------------------------------
CHAMPS_BASE = {"uai": 1, "nom": 1, "ville": 1, "departement": 1, "cle_ville": 1, "type": 1, "secteur": 1, "dans_perimetre": 1,
               "site_web": 1, "sources": 1}


def _base(filtre: dict, memo: dict) -> pd.DataFrame:
    cle = str(filtre)
    if cle not in memo:
        memo[cle] = pd.DataFrame(list(referentiel.collection().find(filtre, CHAMPS_BASE)))
    return memo[cle]


def _choisir(trouves: pd.DataFrame) -> pd.DataFrame:
    """Plusieurs établissements de même nom : on garde l'établissement principal (pas sa SEP, sa SEGPA, une
    annexe) ; pour une université ou une école, celui de la liste des établissements « mères » du ministère."""
    if len(trouves) <= 1:
        return trouves
    if "dans_perimetre" in trouves and trouves["dans_perimetre"].any():     # un collège plutôt qu'une école primaire
        trouves = trouves[trouves["dans_perimetre"].astype(bool)]
        if len(trouves) == 1:
            return trouves
    secondaire = cle_texte(trouves["nom"]).map(lambda n: any(n.startswith(s) or f" {s} " in f" {n} " for s in _SECTIONS))
    if (~secondaire).sum() >= 1:
        trouves = trouves[~secondaire]
    if len(trouves) > 1 and "sources" in trouves:
        meres = trouves[trouves["sources"].fillna("").str.contains("esr_principaux")]
        trouves = meres if len(meres) >= 1 else trouves
    if len(trouves) > 1 and "sources" in trouves and trouves["sources"].fillna("").str.contains("esr_principaux").all():
        trouves = trouves.loc[[trouves["nom"].str.len().idxmin()]]      # l'université elle-même, pas une composante
    return trouves


_FAMILLES = {"college": "college", "lycee": "lycee", "ecole": "ecole", "universite": "universite",
             "faculte": "universite", "iut": "iut"}


@cache
def _famille(nom: str) -> str | None:
    """Type d'établissement écrit dans le nom (« collège Jules Michelet » -> college), sinon None."""
    return next((_FAMILLES[m] for m in cle_un(nom).split() if m in _FAMILLES), None)


_ROMAINS = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8}


@cache
def _numeros(nom: str) -> frozenset:
    """Numéros d'un nom (« Lyon 2 » -> {2}, « Lyon-I » -> {1}) : deux noms aux numéros différents ne sont
    jamais le même établissement."""
    mots = cle_un(nom).split()
    return frozenset(int(m) if m.isdigit() else _ROMAINS[m] for m in mots if m.isdigit() or m in _ROMAINS)


def _chercher(nom: str, candidats: pd.DataFrame, seuil: int) -> pd.DataFrame:
    """1) comparaison du nom complet (sigles et abréviations compris) ;
    2) sinon, comparaison des seuls mots distinctifs, qui doivent être EXACTEMENT les mêmes (« chartreux » =
       « chartreux », mais « lyon 2 » ≠ « lyon »), et seulement avec des établissements du même type si l'article
       en précise un (un « collège » ne peut pas être une « école »)."""
    if candidats.empty:
        return candidats
    numeros = _numeros(nom)
    candidats = candidats[candidats["nom"].map(lambda n: _numeros(n) == numeros)]
    if candidats.empty:
        return candidats
    famille = _famille(nom)
    if famille:
        compatibles = candidats[candidats["nom"].map(lambda n: _famille(n) in (famille, None))]
        candidats = compatibles if not compatibles.empty else candidats
    complets = candidats[candidats["nom"].map(lambda n: meme_nom(nom, n, seuil))]
    if not complets.empty:
        return _choisir(complets)
    distinctifs = set(nom_a_comparer(nom).split())
    return _choisir(candidats[candidats["nom"].map(lambda n: set(nom_a_comparer(n).split()) == distinctifs)])


_PETITS_MOTS = {"de", "d", "du", "des", "la", "le", "les", "l", "a", "au", "aux", "en", "sur"}


def _sans_commune(nom: str, commune) -> str:
    """« lycée Pergaud de Besançon » -> « lycée Pergaud » : la commune n'appartient pas au nom (sauf s'il ne
    resterait rien de distinctif)."""
    if not isinstance(commune, str) or not commune.strip():
        return nom
    mots_commune = set(cle_un(commune).split())
    garde = [m for m in cle_un(nom).split() if m not in mots_commune]
    while garde and garde[-1] in _PETITS_MOTS:          # « lycée pergaud de » -> « lycée pergaud »
        garde.pop()
    return " ".join(garde) if set(garde) - _GENERIQUES else nom


def rattacher(cas: pd.DataFrame) -> pd.DataFrame:
    """On cherche l'établissement : 1) dans la commune de l'article, 2) dans le département, 3) dans toute la France
    (accepté seulement s'il n'y en a qu'un). Google renvoie aussi des articles des départements voisins, et la
    commune de l'article n'est pas toujours la commune officielle (fusions de communes, commune voisine...)."""
    cas = cas.assign(uai="", nom_base="", ville_base="", departement_base="", type_base="", secteur="", rattachement="",
                     candidats="")
    if "departement_cite" not in cas:
        cas["departement_cite"] = ""
    cas.loc[cas["etablissement"].isna(), "rattachement"] = "établissement non nommé"
    seuil, memo = CONFIG["a1a"]["correspondance"]["seuil_sur"], {}
    a_rattacher = cas[cas["etablissement"].notna()]
    for n, (i, c) in enumerate(a_rattacher.iterrows(), start=1):
        if len(a_rattacher) >= 50 and (n % 25 == 0 or n == len(a_rattacher)):
            print(f"  rattachement : {n}/{len(a_rattacher)}", end="\r", flush=True)
        if est_etranger(c["etablissement"], c.get("commune")):          # hors cible : rejeté, sans recherche
            cas.loc[i, "rattachement"] = "hors périmètre (étranger)"
            continue
        nom = _sans_commune(c["etablissement"], c["commune"])
        etapes = []
        if isinstance(c["commune"], str) and c["commune"].strip():
            ville = cle_texte(pd.Series([c["commune"]]))[0]
            etapes.append({"cle_ville": {"$regex": f"^{re.escape(ville)}( |$)"}})
        if c["departement_cite"]:                          # département écrit dans le titre (« Doubs »)
            etapes.append(filtre_departement(c["departement_cite"]))
        if c["departement"]:
            etapes.append(filtre_departement(c["departement"]))
        trouves = pd.DataFrame()
        for filtre in etapes:
            trouves = _chercher(nom, _base(filtre, memo), seuil)
            if len(trouves) >= 1:
                break
        mention = ""
        if trouves.empty:                                  # « collège de Calvisson » : désigné par sa commune
            trouves, mention = _par_commune(c, memo)
        if trouves.empty and not mention:                  # toute la France, seulement si le nom est unique
            mots = [m for m in cle_un(nom).split() if m not in _GENERIQUES] or ["?"]
            mot = max(mots, key=len)                       # mot le plus distinctif (« grenoble », pas « universite »)
            nationaux = _chercher(nom, _base({"cle_nom": {"$regex": re.escape(mot)}}, memo), seuil)
            # unique -> rattaché ; quelques possibles -> candidats pour la recherche approfondie ; trop -> nom trop vague
            limite = A2.get("resolution", {}).get("max_candidats", 30)
            trouves = nationaux if len(nationaux) <= limite else nationaux.iloc[0:0]
        if len(trouves) == 1:
            t = trouves.iloc[0]
            # le lien Google News est une redirection : on compare avec le site du journal source
            propre_site = bool(t.get("site_web")) and referentiel_domaine(t["site_web"]) == referentiel_domaine(c["site_journal"])
            cas.loc[i, ["uai", "nom_base", "ville_base", "departement_base", "type_base", "secteur"]] = [
                t["uai"], t["nom"], t.get("ville", ""), t.get("departement", ""), t["type"],
                str(t.get("secteur") or "").capitalize()]
            cas.loc[i, "rattachement"] = ("source = site de l'établissement (refusée)" if propre_site
                                          else ("rattaché" + mention) if t["dans_perimetre"] else "hors périmètre")
        elif len(trouves) > 1 and not trouves["dans_perimetre"].fillna(False).astype(bool).any():
            cas.loc[i, "rattachement"] = "hors périmètre"  # seulement des écoles primaires possibles : hors cible
        else:
            cas.loc[i, "rattachement"] = "à confirmer (plusieurs possibles)" if len(trouves) > 1 else "non trouvé"
            if len(trouves) > 1:                           # candidats proposés à la personne qui décide
                cas.loc[i, "candidats"] = " | ".join(f"{n} ({u}, {v})" for n, u, v in
                                                     zip(trouves["nom"], trouves["uai"], trouves.get("ville", "")))
    if len(a_rattacher) >= 50:
        print()
    return cas


_MOTS_FILIERE = {"lycee", "lycees", "college", "general", "generale", "technologique", "technologiques", "professionnel",
                 "professionnelle", "polyvalent", "polyvalente", "micro", "section", "enseignement", "sep", "metiers",
                 "cite", "scolaire", "ensemble", "des", "du", "de", "la", "le", "les", "l", "d", "et", "en", "et"}


def _principal_meme_lieu(trouves: pd.DataFrame):
    """Candidats qui sont le MÊME établissement sous plusieurs UAI (même nom distinctif, même ville : lycée général et
    technologique, lycée professionnel, micro-lycée...) -> l'index du principal (polyvalent, puis général et
    technologique, puis lycée, puis professionnel, puis micro-lycée / section). None s'ils sont différents ou si
    deux candidats se valent (deux collèges « Jean Moulin » à Lyon : une personne décide)."""
    dedans = trouves[trouves["dans_perimetre"].fillna(False).astype(bool)]
    if len(dedans) < 2 or dedans["ville"].fillna("").map(cle_un).nunique() != 1:
        return None
    villes = set(cle_un(dedans["ville"].iloc[0]).split())
    noyaux = dedans["nom"].map(lambda n: " ".join(m for m in cle_un(n).split() if m not in _MOTS_FILIERE and m not in villes))
    if noyaux.nunique() != 1 or not noyaux.iloc[0]:
        return None

    def rang(nom):
        cle = f" {cle_un(nom)} "
        return (5 if (" micro " in cle or " section " in cle) else 0 if " polyvalent" in cle else 1 if " general" in cle
                else 3 if " professionnel" in cle else 2)
    rangs = dedans["nom"].map(rang)
    return rangs.idxmin() if (rangs == rangs.min()).sum() == 1 else None


def _par_commune(c: pd.Series, memo: dict) -> tuple[pd.DataFrame, str]:
    """« collège de Calvisson », « lycée d'Étampes » : le nom ne contient que le type et une commune connue.
    On prend les établissements de ce type dans cette commune ; un seul -> c'est lui."""
    famille = _famille(c["etablissement"])
    reste = " ".join(m for m in cle_texte(pd.Series([c["etablissement"]]))[0].split()
                     if m not in _GENERIQUES and m not in _PETITS_MOTS)
    if not famille or not reste:
        return pd.DataFrame(), ""
    if isinstance(c["commune"], str) and c["commune"].strip():
        commune = cle_texte(pd.Series([c["commune"]]))[0]
        if not set(reste.split()) <= set(commune.split()):    # le nom doit être la commune de l'article
            return pd.DataFrame(), ""
    elif reste in _communes_connues():                       # pas de commune lue : le nom lui-même est une commune
        commune = reste
    else:
        return pd.DataFrame(), ""
    base = _base({"cle_ville": {"$regex": f"^{re.escape(commune)}( |$)"}}, memo)
    if base.empty:
        return base, ""
    du_type = base[base["nom"].map(_famille).eq(famille)]
    return _choisir(du_type), " (désigné par sa commune)"


def referentiel_domaine(url: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", (url or "").lower()).split("/")[0]


# ---------------------------------------------------------------------------
# 6-7. Regroupement en cas + justification neutre
# ---------------------------------------------------------------------------
COLONNES_CAS = ["uai", "nom_base", "ville_base", "departement_base", "secteur", "date", "date_premier", "faits",
                "relation", "gravite", "journaux", "domaines", "nb_journaux", "sources", "titres", "nb_sources",
                "categorie", "classe", "raison", "resume", "verification", "justification"]
_REPUBLICATION = set(A2["republication"])
CLASSES = {"chaud": "Chaud – harcèlement / violence",
           "incident_interne": "Tiède – incident dans l'établissement",
           "incident_abords": "Tiède – incident aux abords",
           "prevention": "Tiède – prévention (lutte contre le harcèlement)",
           "a_valider": "À valider"}
_POURQUOI_TIEDE = {
    CLASSES["incident_interne"]: "ce n'est PAS un cas de harcèlement entre personnes, mais un fait grave dans "
                                 "l'établissement (incendie, dégradation, intrusion...) qui révèle un climat tendu.",
    CLASSES["prevention"]: "aucun cas de harcèlement, mais l'établissement AGIT contre le harcèlement (sensibilisation, "
                           "ateliers, ambassadeurs, pHARe...) : il est sensibilisé au sujet.",
    CLASSES["incident_abords"]: "ce n'est PAS un cas de harcèlement dans l'établissement : le fait s'est produit aux "
                                "abords et implique des personnes extérieures (police, manifestation, drogue...), "
                                "mais il touche l'environnement des élèves."}


_POURQUOI_FLOU = ("l'article parle d'une plainte ou d'une enquête sans dire de quels faits il s'agit (harcèlement, violence, menace... ou tout autre sujet : argent, gestion...). "
                  "On ne peut pas la classer Chaud tant que les faits ne sont pas connus.")


def _faits_de(faits) -> set[str]:
    return {f.strip() for f in str(faits).split(",") if f.strip()}


def _relation(serie: pd.Series) -> str:
    precises = [r for r in serie if r != NON_PRECISE]
    return pd.Series(precises).mode().iloc[0] if precises else NON_PRECISE


def _journal_origine(journal: str, domaine: str) -> tuple[str, str]:
    """Un site qui republie (Yahoo, MSN...) n'est pas un journal : « Libération via MSN » -> Libération ;
    sans journal d'origine connu, il ne compte pas (domaine vide)."""
    if domaine not in _REPUBLICATION:
        return journal, domaine
    origine = re.split(r"\s+via\s+", str(journal or ""), flags=re.I)[0].strip()
    if origine and origine.lower() not in {"yahoo actualités", "yahoo", "msn", "google news"}:
        return origine, "journal:" + cle_un(origine)
    return str(journal or domaine), ""


def regrouper(cas: pd.DataFrame) -> pd.DataFrame:
    """Un cas = articles sur le même établissement à moins de a2.regroupement_jours d'écart.
    Catégorie : « chaud » (fait vérifié, au moins a2.journaux_min_chaud journal), « a_valider » (fait incertain :
    une personne décide). Les faits extérieurs, rejetés et les actions sont traités à part (voir separer)."""
    if cas.empty or "rattachement" not in cas:
        return pd.DataFrame(columns=COLONNES_CAS)
    natures = ["cas", "incertain", "action"] + (["exterieur"] if A2.get("incidents_en_tiede") else [])
    desaccord = cas.get("desaccord", pd.Series("", index=cas.index)).fillna("").ne("")
    r = cas[cas["rattachement"].str.startswith("rattaché") & cas["nature"].isin(natures)
            & cas["verdict"].ne("non") & ~desaccord].copy()
    if r.empty:
        return pd.DataFrame(columns=COLONNES_CAS)
    origines = [_journal_origine(j, d) for j, d in zip(r["journal"], r["domaine"].fillna(""))]
    # « Le Progrès via Yahoo » = le même journal que leprogres.fr : on retrouve son domaine par son nom
    nom_vers_domaine = {cle_un(j): d for j, d in zip(cas["journal"].fillna(""), cas["domaine"].fillna(""))
                        if d and d not in _REPUBLICATION}
    origines = [(j, nom_vers_domaine.get(cle_un(j), d)) if d.startswith("journal:") else (j, d)
                for j, d in origines]
    r["journal"], r["domaine_journal"] = [o[0] for o in origines], [o[1] for o in origines]
    from outils import google_liens                      # vraie adresse si déjà décodée (mémoire, gratuit)
    r["lien"] = r["lien"].map(lambda l: google_liens.depuis_memoire(l) if isinstance(l, str) else l)
    r["jour"] = pd.to_datetime(r["date"], errors="coerce")
    r["groupe"] = np.where(r["nature"].eq("action"), "prevention", "fait")   # une action n'est jamais mêlée à un cas
    r = r.sort_values(["uai", "groupe", "jour"])
    nouvel_episode = r.groupby(["uai", "groupe"])["jour"].diff().dt.days.fillna(np.inf) > A2["regroupement_jours"]
    r["episode"] = nouvel_episode.groupby([r["uai"], r["groupe"]]).cumsum()
    r["gravite"] = r["type_fait"].map(TYPES).fillna(TYPES["autre"])
    # un fait de harcèlement ou de violence est Chaud, que le vérificateur dise « oui » ou « incertain »
    # (souvent : texte de l'article non lisible) ; seul « non » le rejette (déjà écarté plus haut).
    # Il faut un fait PRÉCIS (harcèlement, violence, menace...) : une plainte ou une enquête dont on ignore l'objet, ou un incendie, restent Tiède.
    # « Tiède – incident » est réservé aux faits « autre » (incendie...), aux plaintes et enquêtes sans objet connu, et aux faits « exterieur » (police...).
    r["sur"] = r["nature"].isin(["cas", "incertain"]) & r["type_fait"].isin(FAITS_PRECIS) & r["verdict"].isin(["oui", "", "incertain"])
    r["exterieur"] = r["nature"].eq("exterieur")
    premier_non_vide = lambda s: next((x for x in reversed(list(s)) if isinstance(x, str) and x.strip()), "")
    agg = r.groupby(["uai", "groupe", "episode"]).agg(
        nom_base=("nom_base", "first"), ville_base=("ville_base", "first"),
        departement_base=("departement_base", "first"), secteur=("secteur", "first"),
        date=("jour", "max"), date_premier=("jour", "min"), gravite=("gravite", "max"),
        faits=("type_fait", lambda s: ", ".join(dict.fromkeys(s))), relation=("relation", _relation),
        journaux=("journal", lambda s: list(dict.fromkeys(s))),
        domaines=("domaine_journal", lambda s: [d for d in dict.fromkeys(s) if d]),
        sources=("lien", lambda s: list(dict.fromkeys(s))), titres=("titre", lambda s: list(dict.fromkeys(s))),
        sur=("sur", "any"), exterieur=("exterieur", "all"), resume=("resume_fait", premier_non_vide),
        verification=("raison_verification", premier_non_vide)).reset_index()
    agg["nb_journaux"] = agg["domaines"].str.len().clip(lower=1)
    agg["nb_sources"] = agg["sources"].str.len()
    autre = "tiede" if A2.get("incidents_en_tiede") else "a_valider"
    agg["categorie"] = np.where(agg["groupe"].eq("prevention"), "tiede",
                                np.where(agg["sur"] & (agg["nb_journaux"] >= A2["journaux_min_chaud"]), "chaud", autre))
    prevention = agg["groupe"].eq("prevention")
    flou = agg["faits"].map(lambda f: _faits_de(f) <= FAITS_FLOUS)         # « plainte », « enquête » : l'article ne dit pas de quoi il s'agit
    conditions = [agg["categorie"].eq("chaud"), prevention, agg["categorie"].eq("tiede") & agg["exterieur"],
                  agg["categorie"].eq("tiede") & flou, agg["categorie"].eq("tiede")]
    agg["raison"] = np.select(conditions, ["", "action de prévention menée par l'établissement",
                                           "incident extérieur aux abords (police, manifestation, drogue...)",
                                           "plainte ou enquête dont les faits ne sont pas précisés (ni harcèlement, ni violence, ni menace établis)",
                                           "incident ou fait incertain (incendie, dégradation, intrusion...)"],
                              "type de fait incertain : une personne décide")
    agg["classe"] = np.select(conditions, [CLASSES["chaud"], CLASSES["prevention"], CLASSES["incident_abords"],
                                           CLASSES["incident_interne"], CLASSES["incident_interne"]], CLASSES["a_valider"])
    agg["faits"] = np.where(prevention, "action de prévention", agg["faits"])
    for colonne in ["date", "date_premier"]:                # date inconnue -> texte vide (jamais NaN)
        agg[colonne] = agg[colonne].dt.strftime("%Y-%m-%d").fillna("")
    agg["justification"] = [_justifier(e) for _, e in agg.iterrows()]
    return agg[COLONNES_CAS]


def a_verifier(cas: pd.DataFrame, episodes: pd.DataFrame) -> pd.DataFrame:
    """Tout ce que l'agent n'a pas pu classer seul, avec la raison et sa proposition."""
    if cas.empty or "rattachement" not in cas:
        return pd.DataFrame()
    garde = cas["verdict"].ne("non") & cas["nature"].ne("exterieur") | cas["rattachement"].str.startswith("à confirmer")
    raisons = pd.Series("", index=cas.index)
    raisons[cas["rattachement"].str.startswith("à confirmer")] = "établissement ambigu : plusieurs possibles"
    raisons[cas["rattachement"].eq("non trouvé")] = "établissement introuvable dans la base"
    if "desaccord" in cas:
        raisons[cas["desaccord"].fillna("").ne("") & cas["rattachement"].str.startswith("rattaché")] = (
            "le vérificateur n'est pas d'accord sur l'établissement")
    deja = decisions_prises()
    lignes = cas[raisons.ne("") & garde & ~cas["lien"].isin(deja)].copy()
    lignes["raison"] = raisons[lignes.index]
    if not episodes.empty:                                   # faits au type incertain (si non classés en Tiède)
        incertains = episodes[episodes["categorie"].eq("a_valider")]
        if not incertains.empty:
            lignes = pd.concat([lignes, pd.DataFrame({
                "date": incertains["date"], "etablissement": incertains["nom_base"], "commune": incertains["ville_base"],
                "type_fait": incertains["faits"], "nature": "incertain", "raison": incertains["raison"],
                "uai": incertains["uai"], "lien": incertains["sources"].str[0], "titre": incertains["titres"].str[0]})])
    return lignes


def separer(cas: pd.DataFrame) -> dict:
    """Ce qui n'est pas un cas : actions (Tièdes), faits extérieurs, rejetés à la vérification, établissements
    ambigus (plusieurs candidats : une personne choisit)."""
    vide = pd.DataFrame()
    if cas.empty or "rattachement" not in cas:
        return {"actions": vide, "exterieurs": vide, "rejetes": vide, "ambigus": vide}
    rattache = cas["rattachement"].str.startswith("rattaché")
    return {"actions": cas[rattache & cas["nature"].eq("action") & cas["verdict"].ne("non")],
            "exterieurs": cas.iloc[0:0] if A2.get("incidents_en_tiede") else cas[rattache & cas["nature"].eq("exterieur")],
            "rejetes": cas[cas["verdict"].eq("non")],
            "ambigus": cas[cas["rattachement"].str.startswith("à confirmer") & cas["verdict"].ne("non")
                           & cas["nature"].isin(["cas", "incertain", "action"])]}


def _jour(iso) -> str:
    try:
        return datetime.fromisoformat(str(iso)[:10]).strftime("%d/%m/%Y")
    except ValueError:
        return str(iso or "?")


def _justifier(e: pd.Series) -> str:
    """Justification lisible en quelques secondes : verdict, pourquoi, quoi, type, qui, où, quand, vérification.
    Écrite par le code à partir d'éléments contrôlés ; le résumé (LLM) ne contient aucun nom de personne."""
    n = int(e["nb_journaux"])
    classe = e.get("classe") or CLASSES.get(e["categorie"], CLASSES["a_valider"])
    relation = "" if e["relation"] == NON_PRECISE else f" ({e['relation']})"
    quand = (f"article du {_jour(e['date'])}" if e["date"] == e["date_premier"]
             else f"articles du {_jour(e['date_premier'])} au {_jour(e['date'])}")
    sources = f"rapporté par {n} {'journaux' if n > 1 else 'journal'} ({', '.join(e['journaux'])}) ; {quand}."
    if e["categorie"] == "tiede":
        pourquoi = _POURQUOI_FLOU if classe == CLASSES["incident_interne"] and _faits_de(e["faits"]) and _faits_de(e["faits"]) <= FAITS_FLOUS \
            else _POURQUOI_TIEDE.get(classe, e.get("raison", ""))
        lignes = [f"Classe : {classe.upper()} – {e['faits'].capitalize()}.",
                  f"Pourquoi Tiède et pas Chaud : {pourquoi}",
                  f"Sources : {sources}"]
    elif e["categorie"] == "chaud":
        precis = ", ".join(f for f in _faits_de(e["faits"]) if f in FAITS_PRECIS)
        qui = ("la relation entre les personnes n'est pas précisée dans l'article" if e["relation"] == NON_PRECISE else f"relation : {e['relation']}")
        detail = f" (« {precis} » ; {qui})" if precis else ""
        lignes = [f"Classe : {classe.upper()} – {e['faits'].capitalize()}{relation}.",
                  f"Pourquoi Chaud : fait de harcèlement ou de violence impliquant des membres de l'établissement{detail}, {sources}"]
    else:
        lignes = [f"Classe : À VALIDER – {e['faits'].capitalize()}{relation}.",
                  f"Pourquoi : {e.get('raison') or 'type de fait incertain'} ; {sources}"]
    if e.get("resume"):
        lignes.append(f"Quoi (résumé automatique) : {e['resume']}")
    lignes.append(f"Où : {e['nom_base']}, {e['ville_base']} ({nom_departement(e['departement_base'])}).")
    if e.get("verification"):
        lignes.append(f"Vérification : {e['verification']}")
    return "\n".join(lignes)


class CasArticle(BaseModel):
    etablissement: str | None = None
    commune: str | None = None
    type_fait: str = "autre"
    relation: str = ""


_robots: dict = {}
_derniere_page: dict = {}
_verrou_pages = threading.Lock()


def _lecture_autorisee(url: str) -> bool:
    """Respect du robots.txt du journal (une seule lecture par site)."""
    site = presse.domaine(url)
    if site not in _robots:
        lecteur = robotparser.RobotFileParser()
        try:
            reponse = httpx.get(f"https://{site}/robots.txt", timeout=10, follow_redirects=True)
            lecteur.parse(reponse.text.splitlines() if reponse.status_code == 200 else [])
        except httpx.HTTPError:
            lecteur.parse([])
        _robots[site] = lecteur
    return _robots[site].can_fetch("*", url)


def _adresse_reelle(article: pd.Series) -> str | None:
    """Google News donne un lien de redirection : on retrouve l'article chez le même journal en cherchant son
    titre exact sur Bing (gratuit). Les autres sources donnent déjà la vraie adresse."""
    if presse.domaine(article["lien"]) != "news.google.com":
        return article["lien"]
    try:                                                   # 1. décodage du lien Google (gratuit, méthode MIT)
        from outils import google_liens
        decodee = google_liens.adresse_reelle(article["lien"])
        if decodee:
            return decodee
    except Exception:
        pass                                               # 2. sinon : titre exact cherché sur Bing
    if "bing_news" not in presse.actives():
        return None
    try:
        resultats = presse.SOURCES["bing_news"](f'"{article["titre"]}"', None)
    except Exception:                                     # panne, réponse vide ou illisible : pas d'adresse
        return None
    return next((r["lien"] for r in resultats if r["domaine"] == article["domaine"]), None)


def _lire_un_article(article: pd.Series) -> dict | None:
    L = A2["lecture_articles"]
    url = _adresse_reelle(article)
    if not url or presse.domaine(url) in L["sites_bloques"] or not _lecture_autorisee(url):
        return None
    site = presse.domaine(url)
    with _verrou_pages:                                    # politesse : une page à la fois par journal
        attente = L["pause_par_site_s"] - (time.monotonic() - _derniere_page.get(site, 0))
        _derniere_page[site] = time.monotonic() + max(attente, 0)
    if attente > 0:
        time.sleep(attente)
    texte = recherche_web.lire_page(url)[: L["longueur"]]
    if len(texte) < 200:                                   # page vide, payante ou protégée
        return None
    consignes = Template((RACINE / "prompts" / "lecture_article.md").read_text(encoding="utf-8")).substitute(
        types=", ".join(TYPES), relations=", ".join(RELATIONS))
    try:
        reponse = llm.appeler_llm("extraction_cas", [{"role": "user", "content": f"TITRE : {article['titre']}\n\nTEXTE : {texte}"}],
                                  systeme=consignes, schema=CasArticle)
    except llm.EchecLLM:
        return None
    nom = reponse.donnees.etablissement
    source = set(cle_texte(pd.Series([f"{article['titre']} {texte}"]))[0].split())
    ecrit = lambda v: bool(v) and set(cle_un(v).split()) <= source   # anti-invention
    if not ecrit(nom) or not nom_precis(nom, reponse.donnees.commune):
        return None
    return {"etablissement": nom, "commune": commune_valide(reponse.donnees.commune) if ecrit(reponse.donnees.commune) else None,
            "type_fait": _TYPE_PAR_CLE.get(normaliser_libelle(reponse.donnees.type_fait), "autre"),
            "relation": _RELATION_PAR_CLE.get(normaliser_libelle(reponse.donnees.relation), NON_PRECISE), "lien_lu": url}


def lire_articles_non_nommes(cas: pd.DataFrame) -> int:
    """Faits « établissement non nommé » : on lit le texte de l'article pour y trouver l'établissement.
    Renvoie le nombre d'établissements trouvés ainsi (le rattachement se fait ensuite comme d'habitude)."""
    L = A2["lecture_articles"]
    cibles = cas.index[cas["etablissement"].isna() & cas["type_fait"].ne(ACTION)][: L["max_articles"]]
    if len(cibles) == 0:
        return 0
    trouves = 0
    with ThreadPoolExecutor(max_workers=L["paralleles"]) as groupe:
        for n, (i, resultat) in enumerate(zip(cibles, groupe.map(lambda i: _lire_un_article(cas.loc[i]), cibles)), start=1):
            print(f"  lecture des articles non nommés : {n}/{len(cibles)}", end="\r", flush=True)
            if resultat:
                for cle in ["etablissement", "type_fait", "relation"]:
                    cas.at[i, cle] = resultat[cle]
                if resultat["commune"]:
                    cas.at[i, "commune"] = resultat["commune"]
                cas.at[i, "lien"] = resultat["lien_lu"]            # vraie adresse de l'article
                trouves += 1
    print()
    return trouves


def _ville_courte(ville) -> str:
    return re.sub(r"\s+\d+\s*(e|er|eme)?\s+arrondissement$", "", str(ville or ""), flags=re.I).strip()


def chercher_seconde_source(episodes: pd.DataFrame) -> int:
    """Pour chaque cas cité par un seul journal : recherche ciblée sur l'établissement dans tous les moteurs
    (dont Webz.io, réservé à cet usage) pour RENFORCER la preuve (plus de journaux = score plus haut). Un article est
    ajouté seulement si : autre journal, titre qui contient le nom distinctif de l'établissement ET un fait (pas une
    simple action de prévention), date à ± a2.seconde_source.ecart_jours du cas. Renvoie le nombre de cas renforcés."""
    R2 = A2["seconde_source"]
    a_traiter = episodes.index[episodes["nb_journaux"].le(1)][: R2["max_cas"]]
    faits = _motif(A2["prefiltre"]["mots_faits"])
    devenus = 0
    for n, i in enumerate(a_traiter, start=1):
        print(f"  2e source : cas {n}/{len(a_traiter)}", end="\r", flush=True)
        e = episodes.loc[i]
        distinctifs = set(nom_a_comparer(e["nom_base"]).split())
        if not distinctifs:
            continue
        type_mot = {"college": "collège", "lycee": "lycée", "universite": "université", "iut": "IUT",
                    "ecole": "école"}.get(_famille(e["nom_base"]) or "", "")
        # vrai nom, avec accents et majuscules (les moteurs trouvent mieux) : « collège Jules Michelet Vénissieux »
        mots_nom = [m for m in re.split(r"[\s\-]+", str(e["nom_base"]))
                    if m and cle_un(m) not in _GENERIQUES]
        requete = " ".join(f"{type_mot} {' '.join(mots_nom)} {_ville_courte(e['ville_base'])}".split())
        trouves = pd.DataFrame(presse.rechercher(requete, usage="seconde_source"))
        if trouves.empty:
            continue
        titre = " " + _cle(trouves["titre"]) + " "
        nomme = titre.map(lambda x: distinctifs <= set(x.split()))
        fait = titre.str.contains(faits) & ~(titre.str.contains(_motif(A2["mots_actions"]))
                                            & ~titre.str.contains(_motif(A2["mots_faits_graves"])))
        ecart = (pd.to_datetime(trouves["date"], errors="coerce") - pd.Timestamp(e["date"])).dt.days.abs()
        nouveau = ~trouves["domaine"].isin(e["domaines"]) & trouves["domaine"].fillna("").ne("")
        bons = trouves[nomme & fait & (ecart <= R2["ecart_jours"]) & nouveau].drop_duplicates("domaine")
        if bons.empty:
            continue
        journaux = list(dict.fromkeys(e["journaux"] + bons["journal"].tolist()))
        domaines = list(dict.fromkeys(e["domaines"] + bons["domaine"].tolist()))
        episodes.at[i, "journaux"], episodes.at[i, "domaines"] = journaux, domaines
        episodes.at[i, "sources"] = list(dict.fromkeys(e["sources"] + bons["lien"].tolist()))
        episodes.at[i, "titres"] = list(dict.fromkeys(e["titres"] + bons["titre"].tolist()))
        episodes.at[i, "nb_journaux"] = len(domaines)
        episodes.at[i, "nb_sources"] = len(episodes.at[i, "sources"])
        episodes.at[i, "justification"] = _justifier(episodes.loc[i])
        devenus += 1
    print()
    return devenus


def chercher_chauds(departements: list[str], articles: pd.DataFrame | None = None, sites: bool = True) -> dict:
    """articles : déjà collectés (veille quotidienne) ; sites : lire aussi les sites officiels (Tièdes)."""
    articles = collecter(departements) if articles is None else articles
    pertinents = prefiltrer(articles)
    nommes_par_lecture, resolus, retrouves = 0, 0, 0
    if not pertinents.empty:
        extraits = extraire(pertinents)
        if A2["lecture_articles"]["actif"] and not extraits.empty:
            nommes_par_lecture = lire_articles_non_nommes(extraits)
        from outils import inconnus, resolution, verification_cas   # import ici : évite un import circulaire
        cas = rattacher(extraits)
        retrouves = inconnus.rechercher(cas)                    # introuvables : lecture, puis vérification web
        resolus = resolution.resoudre(cas)                      # ambigus : départage
        cas = verification_cas.verifier(cas)
    else:
        cas = pd.DataFrame(columns=["rattachement", "departement", "relation", "nature", "verdict"])
    from outils import sites_officiels                          # Tièdes : sites officiels, en plus de la presse
    sur_les_sites = sites_officiels.chercher(departements) if sites else pd.DataFrame()
    if not sur_les_sites.empty:
        cas = pd.concat([cas, sur_les_sites], ignore_index=True)
    episodes = regrouper(cas)
    renforces = chercher_seconde_source(episodes) if A2["seconde_source"]["actif"] and not episodes.empty else 0
    return {"departements": departements, "articles": len(articles), "pertinents": len(pertinents),
            "par_source": articles["source_api"].value_counts().to_dict(), "etat_sources": presse.etat_sources(),
            "renforces_par_seconde_source": renforces, "nommes_par_lecture": nommes_par_lecture,
            "resolus_par_recherche": resolus, "inconnus_retrouves": retrouves,
            "actions_sites_officiels": len(sur_les_sites),
            "cas": cas, "episodes": episodes, **separer(cas),
            "a_verifier": a_verifier(cas, episodes), "depense_claude": llm.depense_claude()}


# ---------------------------------------------------------------------------
# 8. Enregistrement (statut qui ne peut que monter) + score de tous
# ---------------------------------------------------------------------------
def _appliquer(col, uai: str, tous: list[dict], methode: str) -> UpdateOne | None:
    """Statut et justification à partir de la liste des cas ; le statut ne peut que monter."""
    doc = col.find_one({"_id": uai}, {"classification": 1}) or {}
    actuel = (doc.get("classification") or {}).get("statut", "froid")
    chauds = [c for c in tous if c["categorie"] == "chaud"]
    tiedes = [c for c in tous if c["categorie"] == "tiede"]
    nouveau = "chaud" if chauds else "tiede" if tiedes else actuel
    statut = max(actuel, nouveau, key=ORDRE_STATUTS.get)
    modifs = {"cas_harcelement": tous, "classification.statut": statut, "etape": "qualifié",
              "classification.date_classement": _maintenant(), "classification.methode": methode,
              "classification.a_valider": sum(c["categorie"] == "a_valider" for c in tous)}
    if chauds or tiedes:                                   # justification = le cas le plus récent du statut
        dernier = max(chauds or tiedes, key=lambda c: str(c.get("date") or ""))
        modifs.update({"classification.classe": dernier.get("classe", ""),
                       "classification.date_fait": dernier["date"], "classification.sources": dernier["sources"]})
        if not (doc.get("classification") or {}).get("justification_manuelle"):      # texte changé à la main (outils/justification.py) : jamais réécrit par A2
            modifs["classification.justification"] = dernier["justification"]
    return UpdateOne({"_id": uai}, {"$set": modifs}), statut != actuel


def marquer_verifies(departements: list[str]) -> int:
    """Date de dernière vérification = maintenant, pour les établissements du périmètre de ces départements
    (la fiche d'un établissement ne cherchera ensuite que les nouveautés depuis cette date)."""
    col, maintenant = referentiel.collection(), _maintenant()
    if len(departements) >= 100:
        return col.update_many({"dans_perimetre": True},
                               {"$set": {"classification.date_derniere_verification": maintenant}}).modified_count
    return sum(col.update_many({"dans_perimetre": True, **filtre_departement(d)},
                               {"$set": {"classification.date_derniere_verification": maintenant}}).modified_count
               for d in departements)


def decisions_prises() -> set[str]:
    """Liens déjà tranchés par une personne (« À vérifier ») : ne sont plus jamais reproposés."""
    return {d["_id"] for d in referentiel._base()["decisions_a_verifier"].find({}, {"_id": 1})}


DERNIER_RESULTAT = RACINE / "journaux" / "dernier_resultat_a2.pkl"


def sauvegarder_resultat(resultat: dict) -> None:
    """Résultat complet gardé sur disque AVANT l'enregistrement : un échec d'enregistrement ne fait plus rien perdre
    (python -m agents.a2 --enregistrer-dernier)."""
    import pickle
    DERNIER_RESULTAT.parent.mkdir(parents=True, exist_ok=True)
    with open(DERNIER_RESULTAT, "wb") as f:
        pickle.dump(resultat, f)


def charger_resultat() -> dict | None:
    import pickle
    if not DERNIER_RESULTAT.exists():
        return None
    with open(DERNIER_RESULTAT, "rb") as f:
        return pickle.load(f)


_RANG = {"a_valider": 1, "tiede": 2, "chaud": 3}


def enregistrer(resultat: dict) -> dict:
    episodes = resultat["episodes"]
    col = referentiel.collection()
    docs = {d["uai"]: d for d in col.find({"_id": {"$in": episodes["uai"].unique().tolist()}},
                                          {"uai": 1, "cas_harcelement": 1})}
    operations, montees, a_valider = [], 0, 0
    for uai, groupe in episodes.groupby("uai"):
        existants = list(docs[uai].get("cas_harcelement", []))
        nouveaux, remplaces = [], 0
        for _, e in groupe.iterrows():
            cas_nouveau = {**{k: e[k] for k in ["date", "date_premier", "faits", "relation", "journaux", "sources",
                                                "categorie", "classe", "raison", "resume", "verification", "justification"]},
                           # RGPD : les titres (qui peuvent nommer une personne) ne sont gardés que pour la validation
                           "titres": e["titres"] if e["categorie"] == "a_valider" else [],
                           "nb_journaux": int(e["nb_journaux"]), "gravite": float(e["gravite"]),
                           "date_collecte": _maintenant()}
            memes = [c for c in existants if set(c.get("sources", [])) & set(e["sources"])]
            if memes and all(_RANG.get(c.get("categorie"), 0) < _RANG.get(e["categorie"], 0) for c in memes):
                existants = [c for c in existants if c not in memes]      # même fait, mieux classé : remplacé
                nouveaux.append(cas_nouveau)
                remplaces += 1
            elif not set(e["sources"]) <= {s for c in existants + nouveaux for s in c.get("sources", [])}:
                nouveaux.append(cas_nouveau)
        if not nouveaux:
            continue
        a_valider += sum(c["categorie"] == "a_valider" for c in nouveaux)
        operation, monte = _appliquer(col, uai, existants + nouveaux, "presse (Google News RSS)")
        operations.append(operation)
        montees += monte
    if operations:
        col.bulk_write(operations, ordered=False)
    return {"etablissements_mis_a_jour": len(operations), "statut_monte (froid->tiede->chaud)": montees,
            "cas_a_valider_ajoutes": a_valider, **recalculer_scores()}


def a_valider() -> pd.DataFrame:
    """Cas rapportés par un seul journal, en attente d'une décision humaine."""
    docs = referentiel.collection().find({"classification.a_valider": {"$gt": 0}},
                                         {"uai": 1, "nom": 1, "ville": 1, "cas_harcelement": 1})
    lignes = [{"uai": d["uai"], "etablissement": d["nom"], "ville": d.get("ville", ""), "date": c["date"],
               "faits": c["faits"], "relation": c["relation"], "journal": ", ".join(c["journaux"]),
               "titre": (c.get("titres") or [""])[0], "lien": c["sources"][0], "raison": c.get("raison", ""),
               "justification": c.get("justification", "")}
              for d in docs for c in d.get("cas_harcelement", []) if c["categorie"] == "a_valider"]
    return pd.DataFrame(lignes).sort_values("date", ascending=False) if lignes else pd.DataFrame()


def valider(uai: str, date: str, confirmer: bool, par: str, raison: str = "") -> str:
    """Décision humaine sur un cas « à valider » (identifié par l'UAI et la date AAAA-MM-JJ)."""
    col = referentiel.collection()
    doc = col.find_one({"_id": uai.strip().upper()}, {"cas_harcelement": 1})
    cas = [c for c in (doc or {}).get("cas_harcelement", []) if c["date"] == date and c["categorie"] == "a_valider"]
    if not cas:
        return f"Aucun cas à valider pour {uai} au {date}."
    for c in cas:
        c["categorie"] = "chaud" if confirmer else "rejeté"
        c["titres"] = []                                     # RGPD : titre plus utile après la décision
        c["decision"] = {"par": par, "date": _maintenant(), "raison": raison,
                         "resultat": "confirmé" if confirmer else "rejeté"}
    operation, monte = _appliquer(col, doc["_id"], doc["cas_harcelement"], "presse + validation humaine")
    col.bulk_write([operation], ordered=False)
    recalculer_scores()
    return (f"Cas du {date} {'CONFIRMÉ' if confirmer else 'REJETÉ'} par {par}"
            + (" : l'établissement devient Chaud." if monte else "."))


def _nb_preuves(cas: dict) -> int:
    """Le nombre de JOURNAUX DIFFÉRENTS d'un cas (cinq articles du même journal font une seule preuve) ; à défaut : les journaux nommés, puis les liens différents."""
    return int(cas.get("nb_journaux") or 0) or len({str(j) for j in cas.get("journaux") or []}) or len(set(cas.get("sources") or []))


def force_des_cas(cas: pd.DataFrame, reglages: dict) -> pd.Series:
    """La force de chaque cas Chaud, de 0 à 1 : sa récence, ses journaux (preuves) et sa gravité, avec les poids de config.yaml. `cas` a les colonnes age (années), nb (journaux) et gravite."""
    w, reference = reglages["poids"], max(cas["nb"].quantile(reglages["quantile_preuves"]), reglages["preuves_reference_min"])
    recence = np.exp(-cas["age"] / reglages["constante_recence_annees"])
    preuves = np.minimum(cas["nb"] / reference, 1)
    total = w["recence"] + w["preuves"] + w["gravite"]
    return (w["recence"] * recence + w["preuves"] * preuves + w["gravite"] * cas["gravite"]) / total


def combiner_les_cas(cas: pd.DataFrame, decroissance: float) -> pd.Series:
    """Le score des cas d'un établissement : 1 - produit de (1 - force x decroissance^rang), du cas le plus fort au plus faible. Chaque cas de plus en ajoute, de moins en moins ; jamais plus de 1."""
    cas = cas.sort_values(["uai", "force"], ascending=[True, False]).copy()
    cas["rang"] = cas.groupby("uai").cumcount()
    cas["reste"] = 1 - cas["force"] * decroissance ** cas["rang"]
    return 1 - cas.groupby("uai")["reste"].prod()


def recalculer_scores() -> dict:
    """Score de TOUS les établissements classés, recalculé à partir des dates (gratuit, vectorisé). Un Chaud : ses cas (force de chaque cas, combinés avec des poids décroissants) et son type d'établissement
    (poids dans config.yaml) ; un Tiède ou un Froid n'a pas de score (0)."""
    col = referentiel.collection()
    docs = pd.DataFrame(list(col.find({"classification.statut": {"$exists": True}},
                                      {"uai": 1, "classification": 1, "cas_harcelement": 1, "secteur": 1, "contrat": 1, "nom": 1})))
    if docs.empty:
        return {"scores_recalcules": 0}
    S = A2["score"]
    cas = docs[["uai", "cas_harcelement"]].explode("cas_harcelement").dropna().reset_index(drop=True)
    nb = cas["cas_harcelement"].map(_nb_preuves)
    cas = pd.concat([cas[["uai"]], pd.json_normalize(cas["cas_harcelement"].tolist())], axis=1).assign(nb=nb)
    cas = cas[cas["categorie"].eq("chaud")].copy()
    statut = docs.set_index("uai")["classification"].map(lambda c: c.get("statut", "froid"))
    score_cas = pd.Series(0.0, index=statut.index)
    if not cas.empty:
        cas["age"] = (pd.Timestamp.now() - pd.to_datetime(cas["date"])).dt.days / 365.25
        cas["gravite"] = pd.to_numeric(cas["gravite"], errors="coerce").fillna(TYPES["autre"])
        cas["force"] = force_des_cas(cas, S)
        score_cas = combiner_les_cas(cas, S["decroissance_cas"]).reindex(statut.index).fillna(0.0)
    info = docs.set_index("uai").reindex(statut.index)
    for colonne in ("secteur", "contrat", "nom"):
        if colonne not in info.columns:
            info[colonne] = ""
    categories = pd.Series([type_etablissement.categorie(s, c, n) for s, c, n in zip(info["secteur"], info["contrat"], info["nom"])], index=statut.index)
    type_ = categories.map(lambda k: float(S["type_etablissement"][k]))                # catholique > privé sous contrat > hors contrat > public
    w = S["poids"]
    q = (w["recence"] + w["preuves"] + w["gravite"]) * score_cas + w["type"] * type_
    bas = statut.map(lambda s: S["bandes"].get(s, [0, 0])[0])
    haut = statut.map(lambda s: S["bandes"].get(s, [0, 0])[1])
    score = (bas + (haut - bas) * q).round(3)
    col.bulk_write([UpdateOne({"_id": uai}, {"$set": {"classification.score": float(v), "classification.type_etablissement": categories[uai],
                                                      "classification.date_score": _maintenant()}})
                    for uai, v in score.items()], ordered=False)
    return {"scores_recalcules": int(len(score))}
