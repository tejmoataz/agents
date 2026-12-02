"""
Complète les emails et téléphones manquants d'un Excel « *_enrichi.xlsx » en lisant la page d'accueil et les pages « contact » de chaque site
officiel (contacts_site.contacts : robots.txt respecté, adresses professionnelles seulement, numéros valides du pays seulement).
Feuilles traitées : « Nouveaux » et « Recuperes ». Écrit « *_contacts.xlsx » ; ne touche ni à la base ni au fichier d'origine.
Usage : python -m outils.enrichir_contacts [fichier_enrichi.xlsx]
"""
from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd

from outils import contacts_site

RACINE = Path(__file__).resolve().parent.parent
REGION = {"Égypte": "EG", "Maroc": "MA"}


def _lire(ligne: pd.Series) -> dict:
    try:
        return contacts_site.contacts(ligne["site_web"], REGION.get(ligne["pays"]))
    except Exception as e:                                     # un site cassé ne doit pas arrêter les autres
        return {"emails": [], "telephones": [], "erreur": str(e)[:80]}


def main(chemin: str | None = None) -> Path:
    dossier = RACINE / "donnees" / "exports"
    src = Path(chemin) if chemin else max(dossier.glob("*_enrichi.xlsx"), key=lambda p: p.stat().st_mtime)
    feuilles = pd.read_excel(src, sheet_name=None)
    bilan = {}
    for nom in ("Nouveaux", "Recuperes"):
        d = feuilles.get(nom)
        if d is None or d.empty:
            continue
        for c in ("email", "telephone", "source_email"):
            if c not in d:
                d[c] = None
            d[c] = d[c].astype(object)
        manque = d[d["email"].isna() | d["telephone"].isna()]
        with ThreadPoolExecutor(6) as pool:
            resultats = list(pool.map(_lire, [r for _, r in manque.iterrows()]))
        gagnes = {"email": 0, "telephone": 0}
        for i, res in zip(manque.index, resultats):
            if pd.isna(d.at[i, "email"]) and res["emails"]:
                d.at[i, "email"], d.at[i, "source_email"] = res["emails"][0], res.get("source_email")
                gagnes["email"] += 1
            if pd.isna(d.at[i, "telephone"]) and res["telephones"]:
                d.at[i, "telephone"] = res["telephones"][0]
                gagnes["telephone"] += 1
        feuilles[nom] = d
        bilan[nom] = f"{len(manque)} sites lus, +{gagnes['email']} emails, +{gagnes['telephone']} téléphones ; email {d['email'].notna().sum()}/{len(d)}, tél {d['telephone'].notna().sum()}/{len(d)}"
    sortie = src.with_name(src.stem.replace("_enrichi", "") + "_contacts.xlsx")
    with pd.ExcelWriter(sortie) as w:
        for nom, d in feuilles.items():
            d.to_excel(w, sheet_name=nom, index=False)
    print(bilan, "->", sortie)
    return sortie


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)
