"""
Répare dans la base les noms, villes et adresses où le fichier officiel a écrit « ? » à la place de « œ », et recalcule les
clés de recherche (cle_nom, cle_ville) des noms qui contiennent un œ.

    python -m outils.reparer_oe            -> SIMULATION : liste ce qui serait réparé, ne modifie rien
    python -m outils.reparer_oe --ecrire   -> enregistre les réparations, après avoir sauvegardé les anciennes valeurs
                                              dans donnees/sauvegardes/reparation_oe_AAAAMMJJ_HHMM.json

Ne touche qu'à nom, ville, adresse, cle_nom et cle_ville des établissements français. Jamais aux données d'A2. Peut se relancer sans risque.
"""
from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

from pymongo import UpdateOne

from config import RACINE
from outils import referentiel
from outils.referentiel import cle_un, reparer_oe_texte

CHAMPS = ("nom", "ville", "adresse")
FILTRE = {"$and": [{"_id": {"$not": {"$regex": "^NE-"}}},                       # les établissements hors de France ne sont pas concernés
                   {"$or": [{c: {"$regex": "[?œŒæÆ]"}} for c in CHAMPS]}]}


def analyser(col) -> list[dict]:
    """Liste des réparations à faire : [{id, avant: {...}, apres: {...}}]."""
    changements = []
    for doc in col.find(FILTRE, {"nom": 1, "ville": 1, "adresse": 1, "cle_nom": 1, "cle_ville": 1}):
        apres = {c: reparer_oe_texte(doc.get(c)) for c in CHAMPS if isinstance(doc.get(c), str)}
        apres["cle_nom"] = cle_un(apres.get("nom", doc.get("nom")))
        apres["cle_ville"] = cle_un(apres.get("ville", doc.get("ville")))
        avant = {c: doc.get(c) for c in (*CHAMPS, "cle_nom", "cle_ville") if c in doc}
        if any(apres.get(c) != avant.get(c) for c in apres):
            changements.append({"id": doc["_id"], "avant": avant, "apres": apres})
    return changements


def appliquer(col, changements: list[dict], dossier: Path) -> Path:
    """Sauvegarde les anciennes valeurs, puis écrit les réparations."""
    dossier.mkdir(parents=True, exist_ok=True)
    fichier = dossier / f"reparation_oe_{datetime.now():%Y%m%d_%H%M}.json"
    fichier.write_text(json.dumps([{"id": c["id"], "avant": c["avant"]} for c in changements], ensure_ascii=False, indent=1), encoding="utf-8")
    col.bulk_write([UpdateOne({"_id": c["id"]}, {"$set": {**c["apres"], "date_reparation_oe": datetime.now().isoformat(timespec="seconds")}})
                    for c in changements], ordered=False)
    return fichier


def resume(changements: list[dict]) -> str:
    mots = Counter()
    for c in changements:
        for champ in CHAMPS:
            avant, apres = c["avant"].get(champ), c["apres"].get(champ)
            if avant != apres and isinstance(avant, str):
                mots[(re.findall(r"\S*\?\S*", avant) or [avant])[0] + "  ->  " + (re.findall(r"\S*[œŒ]\S*", apres) or [apres])[0]] += 1
    lignes = [f"{len(changements)} établissement(s) à réparer ; {len(mots)} mot(s) différent(s) :"]
    lignes += [f"  {mot} ({n})" for mot, n in mots.most_common(60)]
    return "\n".join(lignes)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Répare les « ? » à la place des « œ » dans la base des établissements.")
    parser.add_argument("--ecrire", action="store_true", help="enregistre les réparations (sans cette option : simulation)")
    args = parser.parse_args()
    col = referentiel.collection()
    liste = analyser(col)
    print(resume(liste))
    if not liste:
        print("Rien à réparer.")
    elif args.ecrire:
        fichier = appliquer(col, liste, RACINE / "donnees" / "sauvegardes")
        print(f"\nRéparé. Anciennes valeurs sauvegardées dans : {fichier.relative_to(RACINE).as_posix()}")
    else:
        print("\nSIMULATION : rien n'a été modifié. Pour enregistrer : python -m outils.reparer_oe --ecrire")
