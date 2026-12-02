"""
Référentiel des établissements (agent A1a) – sans LLM, gratuit.

  charger_sources()          -> télécharge chaque source officielle (ou lit sa copie locale si le site est indisponible)
  mettre_a_jour(simulation)  -> met au même format, fusionne par UAI, compare avec MongoDB, écrit seulement ce qui change
  verifier_liste(...)        -> vérifie une liste (UAI ou nom + ville) dans le référentiel ; peut la marquer pour A2
  chercher(...), etat()      -> lecture seule
  inspecter_sources()        -> affiche les colonnes de chaque source (pour régler config.yaml)

Toutes les règles (adresses, colonnes, types, seuils) sont dans config.yaml, section a1a.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from functools import cache, lru_cache
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
from pymongo import InsertOne, MongoClient, UpdateOne
from rapidfuzz import fuzz, process

from config import CONFIG, RACINE, variable_env
from contrats import TYPES as TYPES_PERIMETRE
from outils.texte import normaliser_libelle

R = CONFIG["a1a"]
MOTIF_UAI = CONFIG["contrat"]["motif_uai"]
CHAMPS = ["nom", "type", "type_source", "secteur", "contrat", "formations", "adresse", "code_postal", "ville", "departement",
          "academie", "region", "telephone", "email", "site_web", "latitude", "longitude"]
COMPARES = CHAMPS + ["sources", "dans_perimetre", "present_dans_sources", "cle_nom", "cle_ville"]


class SourceInvalide(Exception):
    """Une source téléchargée n'a pas les colonnes attendues."""


# ---------------------------------------------------------------------------
# MongoDB
# ---------------------------------------------------------------------------
@cache
def _base():
    return MongoClient(variable_env("MONGO_URL"), serverSelectionTimeoutMS=5000)[variable_env("MONGO_DB")]


def collection():
    return _base()[R["collection"]]


def _meta():
    return _base()[R["collection_meta"]]


def _maintenant() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Texte vectorisé (colonnes entières)
# ---------------------------------------------------------------------------
@lru_cache(maxsize=300_000)
def _cle_un(texte: str) -> str:
    return cle_texte(pd.Series([texte]))[0]


def cle_un(texte) -> str:
    """Clé d'UN texte, mise en mémoire : chaque nom n'est normalisé qu'une fois (rapide sur des millions d'appels)."""
    if texte is None or (isinstance(texte, float) and texte != texte):
        return ""
    return _cle_un(str(texte))


_ARABE_VARIANTES = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ة": "ه", "ؤ": "و", "ئ": "ي",
                                  **{chr(0x0660 + i): str(i) for i in range(10)}})          # chiffres arabes -> 0-9


def _mots_arabes(serie: pd.Series) -> pd.Series:
    """Les mots arabes d'un nom, normalisés : sans voyelles brèves ni allongement, hamza et « ة / ه » unifiés (مدرسة = مدرسه)."""
    sans_voyelles = serie.str.replace(r"[\u064B-\u065F\u0670\u0640]", "", regex=True)
    return sans_voyelles.str.findall(r"[\u0621-\u064A\u0671-\u06D3\u0660-\u0669]+").str.join(" ").str.translate(_ARABE_VARIANTES)


def cle_texte(serie: pd.Series) -> pd.Series:
    """'Lycée  Jean-Moulin ' -> 'lycee jean moulin' : minuscules, sans accents, sans ponctuation. Les mots arabes sont gardés
    (sans cela, deux écoles arabes différentes avaient la même clé vide et étaient prises pour des doublons)."""
    serie = serie.fillna("").astype(str)
    arabe = _mots_arabes(serie)
    # apostrophes typographiques (’ ‘ ʼ ´ `) -> espace AVANT de retirer les accents, sinon « l’enquête » -> « lenquete »
    s = serie.fillna("").astype(str).str.replace(r"[\u2018\u2019\u02bc\u00b4`]", " ", regex=True)
    s = (s.str.replace("œ", "oe", regex=False).str.replace("Œ", "OE", regex=False)          # « Sacré-Cœur » = « Sacré-Coeur » ; sinon le œ disparaît à l'étape suivante
          .str.replace("æ", "ae", regex=False).str.replace("Æ", "AE", regex=False))
    s = s.str.normalize("NFKD").str.encode("ascii", "ignore").str.decode("ascii")
    s = s.str.lower().str.replace(r"[^a-z0-9]+", " ", regex=True)
    s = s.str.replace(r"(?<=[a-z])(?=\d)|(?<=\d)(?=[a-z])", " ", regex=True).str.strip()   # « lyon1 » -> « lyon 1 »
    s = (" " + s + " ").str.replace(r" st (?=\w)", " saint ", regex=True)                      # « st andre » -> « saint andre »
    s = s.str.replace(r" ste (?=\w)", " sainte ", regex=True).str.strip()
    # sigles écrits avec des points : « i u t » -> « iut », « u f r » -> « ufr »
    s = s.str.replace(r"\b[a-z](?: [a-z]\b)+", lambda m: m.group(0).replace(" ", ""), regex=True)
    return (s + " " + arabe).str.replace(r"\s+", " ", regex=True).str.strip()                   # nom latin d'abord, puis les mots arabes


_OE_ABIME = re.compile(r"(?<=[A-Za-zÀ-ÿ])\?(?=[A-Za-z])")        # un « ? » entre deux lettres


def _remplacement_oe(m: re.Match) -> str:
    avant, apres = m.string[m.start() - 1], m.string[m.end()]
    if avant.islower() and apres.isupper():                       # « d?Albigny » : c'est une apostrophe perdue, pas un œ
        return "?"
    return "Œ" if avant.isupper() and apres.isupper() else "œ"


def reparer_oe(serie: pd.Series) -> pd.Series:
    """Le fichier officiel écrit parfois « ? » à la place de « œ » (Vand?uvre, Sacré-C?ur) : on rétablit le œ."""
    return serie.str.replace(_OE_ABIME, _remplacement_oe, regex=True)


def reparer_oe_texte(texte: str) -> str:
    """Même réparation pour un seul texte."""
    return _OE_ABIME.sub(_remplacement_oe, texte) if isinstance(texte, str) else texte


# ---------------------------------------------------------------------------
# 1. Chargement des sources
# ---------------------------------------------------------------------------
def _dossier(cle: str) -> Path:
    dossier = RACINE / R[cle]
    dossier.mkdir(parents=True, exist_ok=True)
    return dossier


def _telecharger(reglages: dict, fichier: Path) -> None:
    temporaire = fichier.with_suffix(".partiel")
    with httpx.stream("GET", reglages["url"], timeout=R["delai_telechargement_s"], follow_redirects=True) as reponse:
        reponse.raise_for_status()
        with temporaire.open("wb") as sortie:
            for bloc in reponse.iter_bytes(1 << 20):
                sortie.write(bloc)
    temporaire.replace(fichier)          # le fichier local n'est remplacé qu'après un téléchargement complet


def charger_sources(telecharger: bool = True) -> tuple[dict[str, pd.DataFrame], pd.DataFrame]:
    """Renvoie {source: tableau brut} et l'état de chaque source (téléchargée, copie locale, indisponible...)."""
    bruts, etats = {}, []
    for nom, reglages in R["sources"].items():
        if not reglages["actif"]:
            etats.append({"source": nom, "etat": "désactivée", "detail": ""})
            continue
        fichier = _dossier("dossier_sources") / reglages["fichier"]
        etat, detail = "téléchargée", ""
        if telecharger:
            try:
                _telecharger(reglages, fichier)
            except httpx.HTTPError as erreur:
                etat, detail = "copie locale", f"téléchargement impossible ({type(erreur).__name__})"
        else:
            etat = "copie locale"
        if not fichier.exists():
            etats.append({"source": nom, "etat": "indisponible", "detail": detail or "aucune copie locale"})
            continue
        bruts[nom] = pd.read_csv(fichier, sep=reglages["separateur"], dtype=str, keep_default_na=False,
                                 low_memory=False)
        date = datetime.fromtimestamp(fichier.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        etats.append({"source": nom, "etat": etat, "detail": f"{detail} fichier du {date}".strip()})
    return bruts, pd.DataFrame(etats, columns=["source", "etat", "detail"])


def inspecter_sources(telecharger: bool = True) -> None:
    bruts, etats = charger_sources(telecharger)
    print(etats.to_string(index=False))
    for nom, brut in bruts.items():
        print(f"\n=== {nom} : {len(brut)} lignes, {len(brut.columns)} colonnes ===")
        print(", ".join(brut.columns))
        print(brut.head(3).T.to_string())


# ---------------------------------------------------------------------------
# 2. Mise au même format (vectorisé)
# ---------------------------------------------------------------------------
def normaliser_source(nom: str, brut: pd.DataFrame) -> pd.DataFrame:
    reglages = R["sources"][nom]
    colonnes = reglages["colonnes"]
    if not colonnes:
        raise SourceInvalide(f"{nom} : SOURCE DISPONIBLE, colonnes à régler dans config.yaml "
                             f"(voir : python -m agents.a1a --inspecter). Colonnes : {', '.join(brut.columns[:25])}")
    if "uai" not in colonnes or colonnes["uai"] not in brut.columns:
        raise SourceInvalide(f"{nom} : colonne UAI absente (attendue : {colonnes.get('uai')}). "
                             f"Colonnes reçues : {', '.join(brut.columns[:15])}...")

    filtre = reglages.get("filtre")
    if filtre and filtre["colonne"] in brut.columns:
        brut = brut[cle_texte(brut[filtre["colonne"]]) == normaliser_libelle(filtre["valeur"])]

    df = pd.DataFrame({cle: brut[col] if col in brut.columns else "" for cle, col in colonnes.items()},
                      index=brut.index)
    if "coordonnees" in df:                        # « 45.75, 4.85 » -> latitude / longitude
        parties = df.pop("coordonnees").str.split(",", n=1, expand=True).reindex(columns=[0, 1])
        df["latitude"], df["longitude"] = parties[0].str.strip(), parties[1].str.strip()
    annee_source = df.pop("annee") if "annee" in df else None
    df = df.reindex(columns=["uai", *CHAMPS], fill_value="").fillna("").astype(str)
    if annee_source is not None:
        df["_annee"] = annee_source.astype(str)
    df = df.apply(lambda colonne: colonne.str.strip())
    for colonne in ("nom", "ville", "adresse"):                    # défaut du fichier officiel : « Vand?uvre » -> « Vandœuvre »
        df[colonne] = reparer_oe(df[colonne])

    df["uai"] = df["uai"].str.upper()
    df = df[df["uai"].str.fullmatch(MOTIF_UAI)]
    df["email"] = df["email"].str.lower()
    # Un même UAI peut apparaître plusieurs fois (sites secondaires, formations sur plusieurs lieux) et le site
    # renvoie les lignes dans un ordre variable. On trie donc : d'abord le nom le plus court (en général le site
    # principal, les autres ajoutant « site de ... »), puis toutes les colonnes -> choix toujours identique.
    annee = -pd.to_numeric(df["_annee"], errors="coerce").fillna(0) if "_annee" in df else 0
    df = (df.assign(_longueur_nom=df["nom"].str.len(), _recent=annee)
            .sort_values(["uai", "_recent", "_longueur_nom", *df.columns.drop(["uai", "_annee"], errors="ignore")],
                         kind="stable", ignore_index=True)
            .drop(columns=["_longueur_nom", "_recent", "_annee"], errors="ignore"))

    if reglages.get("agreger_par_uai"):            # une ligne par formation -> une ligne par établissement
        groupes = df.replace("", np.nan).groupby("uai", sort=False)
        formations = groupes["formations"].agg(lambda s: ", ".join(sorted(set(s.dropna()))))
        df = groupes.first().fillna("")
        df["formations"] = formations
        df = df.reset_index()

    # Type NetEthic : premier motif de config.yaml trouvé dans les colonnes indiquées (type_depuis)
    texte = cle_texte(df[reglages.get("type_depuis", ["type_source"])].agg(" ".join, axis=1))
    regles = reglages.get("types", [])
    defaut = reglages.get("type_defaut", "Autre")
    df["type"] = np.select([texte.str.contains(motif, regex=False) for motif, _ in regles],
                           [type_netethic for _, type_netethic in regles], default=defaut) if regles else defaut
    df["sources"] = nom
    return df


def fusionner(tableaux: list[pd.DataFrame]) -> pd.DataFrame:
    """Un établissement par UAI. La source la plus prioritaire gagne ; ses champs vides sont
    complétés par les autres sources (groupby.first prend la première valeur non vide)."""
    tout = pd.concat(tableaux, ignore_index=True).replace("", np.nan)
    groupes = tout.groupby("uai", sort=False)
    fusion = groupes[CHAMPS].first()
    fusion["sources"] = groupes["sources"].agg(lambda s: ", ".join(dict.fromkeys(s)))
    fusion = fusion.fillna("").reset_index()
    fusion["dans_perimetre"] = fusion["type"].isin(TYPES_PERIMETRE)
    fusion["present_dans_sources"] = True
    fusion["cle_nom"], fusion["cle_ville"] = cle_texte(fusion["nom"]), cle_texte(fusion["ville"])
    return fusion


# ---------------------------------------------------------------------------
# 3. Synchronisation avec MongoDB
# ---------------------------------------------------------------------------
def _ecrire(operations: list) -> None:
    taille = R["taille_lot_mongo"]
    for debut in range(0, len(operations), taille):
        collection().bulk_write(operations[debut:debut + taille], ordered=False)


def mettre_a_jour(simulation: bool = True, telecharger: bool = True) -> dict:
    """Met le référentiel MongoDB à jour à partir des sources officielles. Renvoie un résumé."""
    bruts, etats = charger_sources(telecharger)
    tableaux = []
    for nom, brut in bruts.items():
        try:
            tableaux.append(normaliser_source(nom, brut))
        except SourceInvalide as erreur:
            etats.loc[etats["source"] == nom, ["etat", "detail"]] = ["colonnes invalides", str(erreur)]
    completer = {nom for nom, s in R["sources"].items() if s.get("completer_seulement")}
    principaux = [t for t in tableaux if t["sources"].iloc[0] not in completer] if tableaux else []
    connus = set(pd.concat(principaux)["uai"]) if principaux else set()
    tableaux = [t if t["sources"].iloc[0] not in completer else t[t["uai"].isin(connus)] for t in tableaux]
    tableaux = [t for t in tableaux if not t.empty]
    if not principaux:
        return {"erreur": "aucune source exploitable", "sources": etats}

    nouveau = fusionner(tableaux)
    existants = pd.DataFrame(list(collection().find({}, {"_id": 0, "uai": 1, "origine": 1,
                                                         **{c: 1 for c in COMPARES}})))
    existants = existants.reindex(columns=["uai", "origine", *COMPARES])

    fusion = nouveau.merge(existants, on="uai", how="outer", suffixes=("", "_base"), indicator=True)
    est_nouveau = fusion["_merge"].eq("left_only").to_numpy()
    est_absent = fusion["_merge"].eq("right_only").to_numpy()
    commun = fusion["_merge"].eq("both").to_numpy()

    # Fermetures : seulement si TOUTES les sources actives ont été lues (sinon on ne conclut rien)
    obligatoires = [nom for nom, s in R["sources"].items() if s["actif"] and s.get("obligatoire", True)]
    toutes_lues = etats[etats["source"].isin(obligatoires)]["etat"].isin(["téléchargée", "copie locale"]).all()
    deja_ferme = fusion["present_dans_sources_base"].eq(False).to_numpy()
    officiel = fusion["origine"].eq("officiel").to_numpy()        # un établissement ajouté par vérification web
    a_fermer = est_absent & officiel & ~deja_ferme & toutes_lues   # n'est jamais « fermé » par les sources
    nb_actifs = max(int((~deja_ferme & ~est_nouveau).sum()), 1)
    if 100 * a_fermer.sum() / nb_actifs > R["fermetures_max_pct"]:
        return {"erreur": f"{int(a_fermer.sum())} fermetures détectées (> {R['fermetures_max_pct']} %) : "
                          "téléchargement probablement incomplet, rien n'a été écrit.", "sources": etats}

    # Comparaison vectorisée : matrice (établissements x champs) des différences
    valeurs = fusion[COMPARES].astype("string").fillna("").to_numpy()
    valeurs_base = fusion[[f"{c}_base" for c in COMPARES]].astype("string").fillna("").to_numpy()
    differences = valeurs != valeurs_base
    a_modifier = commun & (differences.any(axis=1) | ~officiel)
    champs_changes = [", ".join(np.array(COMPARES)[ligne]) for ligne in differences[a_modifier]]
    details = pd.DataFrame({"uai": fusion.loc[a_modifier, "uai"].to_numpy(),
                            "nom": fusion.loc[a_modifier, "nom"].to_numpy(), "champs": champs_changes})

    maintenant = _maintenant()
    garder = ["uai", *COMPARES]
    operations = (
        [InsertOne({"_id": l["uai"], **l, "origine": "officiel", "date_creation": maintenant,
                    "date_mise_a_jour": maintenant}) for l in fusion.loc[est_nouveau, garder].to_dict("records")]
        + [UpdateOne({"_id": l["uai"]}, {"$set": {**l, "origine": "officiel", "date_mise_a_jour": maintenant}})
           for l in fusion.loc[a_modifier, garder].to_dict("records")]
        + [UpdateOne({"_id": uai}, {"$set": {"present_dans_sources": False, "date_fermeture_constatee": maintenant,
                                             "date_mise_a_jour": maintenant}})
           for uai in fusion.loc[a_fermer, "uai"]]
    )
    if operations and not simulation:
        _ecrire(operations)
        _meta().update_one({"_id": "referentiel"}, {"$set": {"date_maj": maintenant,
                                                             "sources": etats.to_dict("records")}}, upsert=True)

    actions = np.select([est_nouveau, a_modifier, a_fermer, commun, est_absent & ~officiel],
                        ["nouveau", "modifié", "fermé", "inchangé", "ajouté (vérif. web)"], default="déjà fermé")
    par_type = pd.crosstab(fusion["type"].fillna(fusion["type_base"]).fillna("?"), actions,
                           rownames=["type"], colnames=["action"])
    return {"simulation": simulation, "sources": etats, "par_type": par_type,
            "total_officiel": int(len(nouveau)), "dans_perimetre": int(nouveau["dans_perimetre"].sum()),
            "prives": int(cle_texte(nouveau["secteur"] + " " + nouveau["contrat"]).str.contains("prive").sum()),
            "fermetures_verifiees": bool(toutes_lues),
            "modifies": details.head(R["nb_details"]), "nb_modifies": int(a_modifier.sum())}


def date_derniere_maj() -> datetime | None:
    meta = _meta().find_one({"_id": "referentiel"})
    return datetime.fromisoformat(meta["date_maj"]) if meta else None


def maj_necessaire() -> bool:
    derniere = date_derniere_maj()
    return derniere is None or (datetime.now(timezone.utc) - derniere).days >= R["frequence_maj_jours"]


# ---------------------------------------------------------------------------
# 4. Lecture et vérification de listes
# ---------------------------------------------------------------------------
CHAMPS_AFFICHES = {"_id": 0, "uai": 1, "nom": 1, "type": 1, "ville": 1, "departement": 1, "secteur": 1, "contrat": 1, "formations": 1,
                   "telephone": 1, "email": 1, "site_web": 1, "dans_perimetre": 1, "present_dans_sources": 1,
                   "listes": 1, "a_qualifier": 1}


def chercher(uai: str | None = None, nom: str | None = None, ville: str | None = None,
             limite: int | None = None) -> list[dict]:
    limite = limite or CONFIG["a3"]["limite_recherche"]
    if uai:
        return list(collection().find({"_id": uai.strip().upper()}, CHAMPS_AFFICHES))
    filtre = {}
    if ville:                       # « Lyon » trouve aussi « Lyon 5e Arrondissement »
        filtre["cle_ville"] = {"$regex": f"^{re.escape(cle_texte(pd.Series([ville]))[0])}( |$)"}
    if nom:
        filtre["cle_nom"] = {"$regex": re.escape(cle_texte(pd.Series([nom]))[0])}
    if not filtre:
        raise ValueError("indiquer uai, nom ou ville")
    return list(collection().find(filtre, CHAMPS_AFFICHES).limit(limite))


def etat() -> dict:
    derniere = date_derniere_maj()
    groupes = collection().aggregate([{"$group": {"_id": {"type": "$type", "perimetre": "$dans_perimetre",
                                                          "ouvert": "$present_dans_sources"}, "n": {"$sum": 1}}}])
    tableau = pd.DataFrame([{**g["_id"], "n": g["n"]} for g in groupes])
    a_qualifier = collection().count_documents({"a_qualifier": True})
    return {"derniere_maj": derniere.isoformat() if derniere else "jamais", "a_qualifier": a_qualifier,
            "par_type": tableau.pivot_table(index="type", columns="ouvert", values="n", aggfunc="sum", fill_value=0)
            if not tableau.empty else tableau}


def couverture_sites() -> pd.DataFrame:
    """Part des établissements du périmètre (ouverts) qui ont un site web, par type."""
    docs = pd.DataFrame(list(collection().find({"dans_perimetre": True, "present_dans_sources": True},
                                               {"_id": 0, "type": 1, "site_web": 1})))
    if docs.empty:
        return docs
    docs["avec_site"] = docs["site_web"].fillna("").str.strip().ne("")
    tableau = docs.groupby("type")["avec_site"].agg(total="size", avec_site="sum")
    tableau.loc["TOTAL"] = tableau.sum()
    tableau["sans_site"] = tableau["total"] - tableau["avec_site"]
    tableau["part_avec_site"] = (100 * tableau["avec_site"] / tableau["total"]).round(0).astype(int).astype(str) + " %"
    return tableau


def lire_fichier_import(nom_fichier: str) -> pd.DataFrame:
    """Lit un fichier déposé dans le dossier d'imports (et seulement là)."""
    dossier = _dossier("dossier_imports").resolve()
    chemin = (dossier / nom_fichier).resolve()
    if dossier not in chemin.parents or not chemin.exists():
        raise FileNotFoundError(f"fichier introuvable dans {R['dossier_imports']} : {nom_fichier}")
    if chemin.suffix.lower() in {".xlsx", ".xls"}:
        return pd.read_excel(chemin, dtype=str).fillna("")
    return pd.read_csv(chemin, sep=None, engine="python", dtype=str, keep_default_na=False)


def _colonnes_import(entrees: pd.DataFrame) -> pd.DataFrame:
    """Renomme les colonnes du fichier (uai / nom / ville) selon les synonymes de config.yaml."""
    cles = dict(zip(cle_texte(pd.Series(entrees.columns)).str.replace(" ", "_"), entrees.columns))
    sortie = pd.DataFrame(index=entrees.index)
    for champ, synonymes in R["colonnes_import"].items():
        trouvee = next((cles[s] for s in synonymes if s in cles), None)
        sortie[champ] = entrees[trouvee].fillna("").astype(str).str.strip() if trouvee else ""
    return sortie


def verifier_liste(entrees: pd.DataFrame, nom_liste: str, enregistrer: bool = False) -> pd.DataFrame:
    """Vérifie chaque ligne dans le référentiel. Statuts : vérifié / à confirmer / introuvable / UAI inconnu.
    Si enregistrer : les établissements vérifiés sont marqués pour A2 (a_qualifier) et rattachés à la liste."""
    e = _colonnes_import(entrees).reset_index(drop=True)
    e["uai"] = e["uai"].str.upper()
    e[["statut", "uai_trouve", "nom_trouve", "ville_trouvee", "score", "candidats"]] = ["", "", "", "", 0.0, ""]

    # a) par UAI : une seule requête pour toute la liste
    avec_uai = e["uai"].str.fullmatch(MOTIF_UAI)
    connus = {d["uai"]: d for d in collection().find({"_id": {"$in": e.loc[avec_uai, "uai"].tolist()}},
                                                     {"uai": 1, "nom": 1, "ville": 1})}
    trouve = avec_uai & e["uai"].isin(connus)
    e.loc[trouve, "statut"], e.loc[trouve, "score"] = "vérifié", 100.0
    e.loc[trouve, "uai_trouve"] = e.loc[trouve, "uai"]
    e.loc[trouve, "nom_trouve"] = e.loc[trouve, "uai"].map(lambda u: connus[u]["nom"])
    e.loc[trouve, "ville_trouvee"] = e.loc[trouve, "uai"].map(lambda u: connus[u]["ville"])
    e.loc[avec_uai & ~trouve & e["nom"].eq(""), "statut"] = "UAI inconnu"

    # b) par nom (+ ville) : rapidfuzz sur les candidats de la même ville
    reglages = R["correspondance"]
    par_nom = e["statut"].eq("") & e["nom"].ne("")
    e["cle_nom"], e["cle_ville"] = cle_texte(e["nom"]), cle_texte(e["ville"])
    villes = sorted(set(e.loc[par_nom, "cle_ville"]) - {""})
    filtre = ({"cle_ville": {"$regex": "^(" + "|".join(map(re.escape, villes)) + ")( |$)"}}
              if villes and e.loc[par_nom, "cle_ville"].ne("").all() else {})
    referentiel = pd.DataFrame(list(collection().find(filtre, {"uai": 1, "nom": 1, "ville": 1,
                                                               "cle_nom": 1, "cle_ville": 1})))
    for i in e.index[par_nom]:
        ville = e.at[i, "cle_ville"]
        # « Lyon » doit aussi trouver « Lyon 5e Arrondissement » (Paris, Lyon, Marseille)
        candidats = referentiel if referentiel.empty or not ville else referentiel[
            referentiel["cle_ville"].eq(ville) | referentiel["cle_ville"].str.startswith(ville + " ")]
        if candidats.empty:
            e.at[i, "statut"] = "introuvable"
            continue
        meilleurs = process.extract(e.at[i, "cle_nom"], candidats["cle_nom"].tolist(),
                                    scorer=fuzz.token_set_ratio, limit=reglages["nb_candidats"])
        score, position = meilleurs[0][1], meilleurs[0][2]
        meilleur = candidats.iloc[position]
        e.loc[i, ["score", "uai_trouve", "nom_trouve", "ville_trouvee"]] = [score, meilleur["uai"], meilleur["nom"],
                                                                            meilleur["ville"]]
        e.at[i, "candidats"] = " | ".join(f"{candidats.iloc[p]['nom']} ({candidats.iloc[p]['uai']}, {s:.0f})"
                                          for _, s, p in meilleurs)
        # plusieurs établissements différents au-dessus du seuil sûr -> on ne choisit pas au hasard
        surs = {candidats.iloc[p]["uai"] for _, s, p in meilleurs if s >= reglages["seuil_sur"]}
        e.at[i, "statut"] = ("vérifié" if score >= reglages["seuil_sur"] and len(surs) == 1
                             else "à confirmer" if score >= reglages["seuil_possible"] else "introuvable")
        if e.at[i, "statut"] != "vérifié" and e.at[i, "cle_ville"]:
            # sigles et abréviations : « INSA Lyon » = « Institut national des sciences appliquées de Lyon »
            from outils.verification_etab import meme_nom           # import ici : évite un import circulaire
            par_sigle = candidats[candidats["nom"].map(lambda n: meme_nom(e.at[i, "nom"], n, reglages["seuil_sur"]))]
            if len(par_sigle) == 1:
                trouve = par_sigle.iloc[0]
                e.loc[i, ["statut", "score", "uai_trouve", "nom_trouve", "ville_trouvee"]] = [
                    "vérifié", float(reglages["seuil_sur"]), trouve["uai"], trouve["nom"], trouve["ville"]]
            elif len(par_sigle) > 1:
                e.at[i, "statut"] = "à confirmer"
                e.at[i, "candidats"] = " | ".join(f"{n} ({u})" for n, u in zip(par_sigle["nom"], par_sigle["uai"]))
    e.loc[e["statut"].eq(""), "statut"] = "introuvable"
    e.loc[e["statut"].eq("introuvable"), ["uai_trouve", "nom_trouve", "ville_trouvee"]] = ""

    if enregistrer:
        verifies = e.loc[e["statut"].eq("vérifié"), "uai_trouve"].unique().tolist()
        if verifies:
            collection().update_many({"_id": {"$in": verifies}},
                                     {"$set": {"a_qualifier": True, "date_ajout_liste": _maintenant()},
                                      "$addToSet": {"listes": nom_liste}})
    return e.drop(columns=["cle_nom", "cle_ville"])
