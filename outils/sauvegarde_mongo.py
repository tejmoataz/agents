"""Sauvegarde COMPLÈTE de la base MongoDB en fichiers JSON (avant toute modification en masse), et commande de retour en arrière.

Un dossier par sauvegarde : donnees/sauvegardes/complete_AAAAMMJJ_HHMMSS/ avec un fichier .jsonl par collection (un document par ligne, format MongoDB étendu : les dates et les identifiants reviennent à l'identique)
et un manifeste.json (date, nombre de documents par collection). La grosse collection `etablissements` (la liste officielle) n'est sauvegardée qu'avec --avec-etablissements.
Ces fichiers contiennent des noms de personnes : ils restent dans donnees/ (jamais dans git, jamais envoyés).

    python -m outils.sauvegarde_mongo                                   sauvegarde toutes les collections SAUF etablissements
    python -m outils.sauvegarde_mongo --avec-etablissements             sauvegarde tout
    python -m outils.sauvegarde_mongo --liste                           les sauvegardes existantes
    python -m outils.sauvegarde_mongo --restaurer DOSSIER --collection NOM --confirmer
                                                                        REMPLACE le contenu de cette collection par celui de la sauvegarde
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

from bson import json_util

from config import RACINE
from outils import referentiel

GROSSE = "etablissements"
LOT = 1000


def _racine_sauvegardes(dossier: Path | None = None) -> Path:
    cible = Path(dossier) if dossier else Path(RACINE) / "donnees" / "sauvegardes"
    base = (Path(RACINE) / "donnees").resolve()
    if cible.resolve() != base and base not in cible.resolve().parents:
        raise ValueError(f"Écriture refusée hors de donnees/ ({cible}) : ces fichiers contiennent des noms de personnes.")
    cible.mkdir(parents=True, exist_ok=True)
    return cible


def sauvegarder(base=None, dossier: Path | None = None, avec_etablissements: bool = False, maintenant: datetime | None = None) -> dict:
    """Écrit un fichier .jsonl par collection. Renvoie {dossier, collections: {nom: nombre}}. Ne modifie jamais la base."""
    base = base if base is not None else referentiel._base()
    quand = maintenant or datetime.now()
    racine = _racine_sauvegardes(dossier)
    cible = racine / f"complete_{quand.strftime('%Y%m%d_%H%M%S')}"
    cible.mkdir(parents=True, exist_ok=False)
    comptes = {}
    for nom in sorted(base.list_collection_names()):
        if nom == GROSSE and not avec_etablissements:
            continue
        n = 0
        with open(cible / f"{nom}.jsonl", "w", encoding="utf-8") as f:
            for doc in base[nom].find({}):
                f.write(json_util.dumps(doc, json_options=json_util.CANONICAL_JSON_OPTIONS, ensure_ascii=False) + "\n")
                n += 1
        comptes[nom] = n
    (cible / "manifeste.json").write_text(json.dumps({"date": quand.isoformat(timespec="seconds"), "avec_etablissements": avec_etablissements, "collections": comptes}, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"dossier": str(cible), "collections": comptes}


def lister(dossier: Path | None = None) -> list[dict]:
    racine = _racine_sauvegardes(dossier)
    sauvegardes = []
    for m in sorted(racine.glob("complete_*/manifeste.json")):
        info = json.loads(m.read_text(encoding="utf-8"))
        sauvegardes.append({"dossier": str(m.parent), "date": info["date"], "collections": info["collections"]})
    return sauvegardes


def restaurer(base, dossier: str | Path, collection: str, confirmer: bool = False) -> int:
    """Remplace le contenu de la collection par celui de la sauvegarde. Refuse sans `confirmer`, hors de donnees/, ou si la collection n'est pas dans la sauvegarde."""
    if not confirmer:
        raise ValueError("Restauration refusée sans confirmation : elle REMPLACE le contenu actuel de la collection.")
    chemin = Path(dossier).resolve()
    if (Path(RACINE) / "donnees").resolve() not in chemin.parents:
        raise ValueError("Sauvegarde refusée : le dossier doit être dans donnees/.")
    fichier = chemin / f"{collection}.jsonl"
    if not fichier.exists():
        raise ValueError(f"La collection {collection} n'est pas dans cette sauvegarde.")
    docs = [json_util.loads(ligne) for ligne in fichier.read_text(encoding="utf-8").splitlines() if ligne.strip()]
    base[collection].delete_many({})
    for i in range(0, len(docs), LOT):
        base[collection].insert_many(docs[i:i + LOT])
    return len(docs)


def texte(r: dict) -> str:
    lignes = [f"SAUVEGARDE ÉCRITE : {r['dossier']}"] + [f"  {nom}: {n} document(s)" for nom, n in r["collections"].items()]
    lignes.append(f"Pour revenir en arrière sur une collection : python -m outils.sauvegarde_mongo --restaurer \"{r['dossier']}\" --collection NOM --confirmer")
    return "\n".join(lignes)


def main() -> None:
    p = argparse.ArgumentParser(description="Sauvegarde complète de MongoDB en JSON, et retour en arrière.")
    p.add_argument("--avec-etablissements", action="store_true", help="sauvegarde aussi la liste officielle (grosse)")
    p.add_argument("--liste", action="store_true")
    p.add_argument("--restaurer", metavar="DOSSIER")
    p.add_argument("--collection")
    p.add_argument("--confirmer", action="store_true")
    a = p.parse_args()
    try:
        if a.liste:
            for s in lister():
                print(f"{s['date']} · {s['dossier']} · {sum(s['collections'].values())} documents")
        elif a.restaurer:
            if not a.collection:
                p.error("--restaurer demande --collection NOM")
            print(f"{restaurer(referentiel._base(), a.restaurer, a.collection, a.confirmer)} document(s) restaurés dans {a.collection}.")
        else:
            print(texte(sauvegarder(avec_etablissements=a.avec_etablissements)))
    except ValueError as e:
        raise SystemExit(f"Refusé : {e}")


if __name__ == "__main__":
    main()
