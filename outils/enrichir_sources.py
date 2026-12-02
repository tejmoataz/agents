"""
Complète un Excel de découverte (donnees/exports/decouverte_*.xlsx) avec des sources ouvertes gratuites :
  1. ROR et Wikidata        : ville, coordonnées, identifiants (gardés seulement si LE SITE OFFICIEL a le même domaine que la ligne) ;
  2. export OSM/HDX         : rapprochement par nom (ville/province/région, coordonnées, adresse, téléphone absent de cette source) ;
  3. lieu OSM le plus proche (< 1,5 km) pour les lignes qui ont des coordonnées mais pas de province ;
  4. domaines « Non retenus » : récupérés si ROR ou Wikidata les identifie par leur domaine.
Ajoute la feuille « OSM_hors_liste » : tous les autres établissements OSM du pays (sans site), pour avoir la liste la plus complète possible.
Ne touche ni à la base ni au fichier d'origine : écrit « *_enrichi.xlsx ».
Usage : python -m outils.enrichir_sources [fichier.xlsx]   (sans argument : le dernier decouverte_*.xlsx, hors *_enrichi)
"""
from __future__ import annotations

import sys
import time
from math import cos, hypot, radians
from pathlib import Path
from urllib.parse import urlparse

import pandas as pd
from rapidfuzz import fuzz, process

from outils import hdx_osm
from outils import sources_ouvertes as so

RACINE = Path(__file__).resolve().parent.parent
CODE = {"Égypte": "EG", "Maroc": "MA"}
SUFFIXE_PAYS = {"edu.eg": "Égypte", "ac.ma": "Maroc"}
SEUIL = 90


def _domaine(url: str | None) -> str:
    h = urlparse(url if url and "//" in url else f"//{url or ''}").netloc.lower()
    return h[4:] if h.startswith("www.") else h


def _ror_wikidata(noms: list, pays: str, dom: str) -> dict:
    plus: dict = {}
    for nom in [n for n in noms if isinstance(n, str) and n.strip()]:
        for o in so.ror(nom, CODE.get(pays), 5):
            if _domaine(o["site_web"]) == dom:
                plus.update(ville_ror=o["ville"], ror_id=o["ror_id"])
                break
        for w in so.wikidata(nom, "fr", 5):
            if _domaine(w["site_web"]) == dom:
                plus.update(latitude=w["latitude"], longitude=w["longitude"], wikidata=w["qid"])
                break
        if plus:
            break
        time.sleep(0.2)
    return plus


class Index:
    """Lieux OSM d'un pays : recherche par nom (flou strict) et par position."""
    def __init__(self, df: pd.DataFrame):
        self.df = df.reset_index(drop=True)
        self.noms, self.pos = [], []
        for i, ligne in self.df.iterrows():
            for n in ligne["noms"]:
                t = hdx_osm.norm(n)
                if len(t.split()) >= 2:                      # un seul mot (« school ») ne prouve rien
                    self.noms.append(t)
                    self.pos.append(i)

    def par_nom(self, noms: list) -> int | None:
        for n in noms:
            t = hdx_osm.norm(n)
            if len(t.split()) < 2:
                continue
            m = process.extractOne(t, self.noms, scorer=fuzz.token_sort_ratio, score_cutoff=SEUIL)
            if m:
                return self.pos[m[2]]
        return None

    def proche(self, lat: float, lon: float, km: float = 1.5) -> int | None:
        d = self.df.dropna(subset=["latitude", "longitude"])
        dist = ((d["latitude"] - lat) * 111).pow(2) + ((d["longitude"] - lon) * 111 * cos(radians(lat))).pow(2)
        if dist.empty or dist.min() > km * km:
            return None
        return int(dist.idxmin())


def main(chemin: str | None = None) -> Path:
    dossier = RACINE / "donnees" / "exports"
    src = Path(chemin) if chemin else max((p for p in dossier.glob("decouverte_*.xlsx") if "_enrichi" not in p.stem), key=lambda p: p.stat().st_mtime)
    feuilles = pd.read_excel(src, sheet_name=None)
    base = feuilles["Nouveaux"].copy()
    index = {p: Index(hdx_osm.charger(c)) for p, c in CODE.items()}

    colonnes = ["ville_ror", "ror_id", "latitude", "longitude", "wikidata", "province", "region", "commune", "adresse_osm", "osm_id", "source_osm"]
    for c in colonnes:
        base[c] = None
    pris = {p: set() for p in CODE}
    for i, r in base.iterrows():
        pays, dom = r["pays"], _domaine(r["site_web"])
        for k, v in _ror_wikidata([r["nom"], r["domaine"]], pays, dom).items():
            base.at[i, k] = v
        ix = index.get(pays)
        if ix is None:
            continue
        j = ix.par_nom([r["nom"], r["nom_local"]])
        if j is None and pd.notna(base.at[i, "latitude"]):
            j = ix.proche(base.at[i, "latitude"], base.at[i, "longitude"])
        if j is not None:
            o = ix.df.loc[j]
            pris[pays].add(j)
            base.at[i, "province"], base.at[i, "region"], base.at[i, "commune"] = o["province"], o["region"], o["commune"]
            base.at[i, "adresse_osm"], base.at[i, "osm_id"], base.at[i, "source_osm"] = o["adresse"], o["osm_id"], hdx_osm.LICENCE
            if pd.isna(base.at[i, "latitude"]):
                base.at[i, "latitude"], base.at[i, "longitude"] = o["latitude"], o["longitude"]
    base["ville"] = base["ville"].fillna(base["ville_ror"]).fillna(base["commune"]).fillna(base["province"])
    feuilles["Nouveaux"] = base

    # domaines « Non retenus » identifiés par ROR / Wikidata
    rec = []
    rejets = feuilles.get("Non retenus", pd.DataFrame())
    for _, r in rejets.iterrows():
        pays = SUFFIXE_PAYS.get(r["suffixe"])
        stem = str(r["domaine"]).split(".")[0]
        trouve = _ror_wikidata([r["domaine"], stem, r.get("titre")], pays, _domaine(r["domaine"]))
        if trouve:
            rec.append({"nom": None, "pays": pays, "domaine": r["domaine"], "site_web": f"https://{r['domaine']}", **trouve})
    feuilles["Recuperes"] = pd.DataFrame(rec)

    # le reste des établissements OSM (sans site connu)
    reste = [ix.df.drop(index=list(pris[p])).drop(columns=["noms"]) for p, ix in index.items()]
    feuilles["OSM_hors_liste"] = pd.concat(reste, ignore_index=True)

    sortie = src.with_name(src.stem + "_enrichi.xlsx")
    with pd.ExcelWriter(sortie) as w:
        for nom, d in feuilles.items():
            d.to_excel(w, sheet_name=nom, index=False)
    print(f"{len(base)} lignes ; ville connue : {base['ville'].notna().sum()} ; province : {base['province'].notna().sum()} ; "
          f"coordonnées : {base['latitude'].notna().sum()} ; récupérés : {len(rec)} ; OSM hors liste : {len(feuilles['OSM_hors_liste'])} -> {sortie}")
    return sortie


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)
