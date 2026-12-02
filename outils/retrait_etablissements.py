"""RETIRER des établissements du pipeline et d'Odoo, sans jamais rien perdre : par exemple les fiches créées par A2 depuis la presse (identifiants NE-…) qui ne sont pas de vraies écoles de France.

Ce que fait le retrait, pour chaque établissement :
  1. SAUVEGARDE JSON complète de tout ce qu'on sait de lui (établissement, fiche, personnes, coordonnées trouvées, suivi, accroche, message) et des identifiants Odoo ;
  2. MongoDB : tout cela est supprimé ;
  3. Odoo : l'opportunité, la société et ses contacts sont ARCHIVÉS (ils disparaissent des listes mais peuvent être rétablis) ;
  4. une LISTE D'EXCLUSION (collection meta) empêche A2 et les imports de le recréer demain depuis la même source.
Tout se rétablit avec la sauvegarde : le retour en arrière remet MongoDB, désarchive Odoo et retire l'exclusion.

    python -m outils.retrait_etablissements                          SIMULATION : la liste de ce qui serait retiré (les Chauds créés par A2 depuis la presse)
    python -m outils.retrait_etablissements --ecrire                 retire (sauvegarde d'abord)
    python -m outils.retrait_etablissements --uai UAI ...            seulement ceux-là (n'importe quel établissement)
    python -m outils.retrait_etablissements --restaurer FICHIER --confirmer
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

from bson import json_util

from config import CONFIG, RACINE
from outils import decideurs_mongo as mongo
from outils import odoo_crm, referentiel, verification_etab

PAR_UAI = (mongo.FICHES, mongo.DECIDEURS, mongo.A_VERIFIER, mongo.COMPLEMENTS, mongo.SUIVI, mongo.ACCROCHES, mongo.MESSAGES)      # collections où un établissement est repéré par son champ « uai »
CONTEXTE = {"active_test": False}                          # lire aussi ce qui est déjà archivé dans Odoo


def _ecriture_permise() -> None:
    if CONFIG["agent"]["mode_simulation"]:
        raise ValueError("Mode démonstration (config agent.mode_simulation) : aucune écriture.")


def _dossier(dossier: Path | None = None) -> Path:
    cible = Path(dossier) if dossier else Path(RACINE) / "donnees" / "sauvegardes"
    base = (Path(RACINE) / "donnees").resolve()
    if cible.resolve() != base and base not in cible.resolve().parents:
        raise ValueError(f"Écriture refusée hors de donnees/ ({cible}).")
    cible.mkdir(parents=True, exist_ok=True)
    return cible


def candidats(col) -> list[str]:
    """Les établissements Chauds créés par A2 depuis la presse (identifiant NE-…) : pas de code UAI officiel."""
    return sorted(d["_id"] for d in col.find({"_id": {"$regex": "^NE-"}, "classification.statut": "chaud"}, {"_id": 1}))


def _cle_exclusion(doc: dict) -> str:
    return f"{doc.get('cle_nom') or referentiel.cle_un(doc.get('nom'))}|{doc.get('cle_ville') or referentiel.cle_un(doc.get('ville'))}"


def _odoo_de(o, uais: list[str]) -> dict[str, dict]:
    """{uai: {societe, contacts, opportunites}} : les identifiants Odoo (archivés compris). Lecture seule."""
    societes = {s["id"]: s["ref"] for s in o("res.partner", "search_read", [("ref", "in", uais), ("is_company", "=", True)], fields=["ref"], context=CONTEXTE)}
    sortie = {u: {"societe": None, "contacts": [], "opportunites": []} for u in uais}
    for pid, uai in societes.items():
        sortie[uai]["societe"] = pid
    if societes:
        for c in o("res.partner", "search_read", [("parent_id", "in", list(societes))], fields=["parent_id"], context=CONTEXTE):
            sortie[societes[c["parent_id"][0]]]["contacts"].append(c["id"])
        for l in o("crm.lead", "search_read", [("partner_id", "in", list(societes))], fields=["partner_id"], context=CONTEXTE):
            sortie[societes[l["partner_id"][0]]]["opportunites"].append(l["id"])
    return sortie


def plan(col, base, o, uais: list[str] | None = None) -> dict:
    """Ce qui serait retiré. Lecture seule."""
    uais = [u.strip().upper() for u in uais] if uais else candidats(col)
    lignes, inconnus = [], []
    odoo = _odoo_de(o, uais) if uais else {}
    for u in uais:
        doc = col.find_one({"_id": u})
        if doc is None:
            inconnus.append(u)
            continue
        c = doc.get("classification") or {}
        lignes.append({"uai": u, "nom": doc.get("nom", ""), "ville": doc.get("ville", ""), "type": doc.get("type", ""), "statut": c.get("statut"), "score": c.get("score"),
                       "docs": {nom: base[nom].count_documents({"uai": u}) for nom in PAR_UAI}, "odoo": odoo.get(u, {})})
    return {"lignes": lignes, "inconnus": inconnus}


def retirer(col, base, o, p: dict, ecrire: bool = False, dossier: Path | None = None, maintenant: datetime | None = None) -> dict:
    """Simulation par défaut. Avec `ecrire` : sauvegarde JSON complète, archivage dans Odoo, suppression dans MongoDB, ajout à la liste d'exclusion. Renvoie {retires, sauvegarde, annulation}."""
    resultat = {"retires": 0, "sauvegarde": None, "annulation": None}
    if not ecrire or not p["lignes"]:
        return resultat
    _ecriture_permise()
    quand = maintenant or datetime.now()
    fichier = _dossier(dossier) / f"retrait_etablissements_{quand.strftime('%Y%m%d_%H%M%S')}.jsonl"
    uais = [l["uai"] for l in p["lignes"]]
    with open(fichier, "w", encoding="utf-8") as f:
        for l in p["lignes"]:
            f.write(json_util.dumps({"type": "etablissement", "doc": col.find_one({"_id": l["uai"]}), "odoo": l["odoo"]}, json_options=json_util.CANONICAL_JSON_OPTIONS, ensure_ascii=False) + "\n")
            for nom in PAR_UAI:
                for doc in base[nom].find({"uai": l["uai"]}):
                    f.write(json_util.dumps({"type": nom, "doc": doc}, json_options=json_util.CANONICAL_JSON_OPTIONS, ensure_ascii=False) + "\n")
    for l in p["lignes"]:                                                                       # Odoo d'abord : archivé, jamais supprimé
        ids = l["odoo"]
        for modele, liste in (("crm.lead", ids.get("opportunites") or []), ("res.partner", [*(ids.get("contacts") or []), *([ids["societe"]] if ids.get("societe") else [])])):
            if liste:
                o(modele, "write", liste, {"active": False})
    cles = sorted({_cle_exclusion(col.find_one({"_id": u})) for u in uais})
    for u in uais:
        for nom in PAR_UAI:
            base[nom].delete_many({"uai": u})
        col.delete_one({"_id": u})
    exclus = verification_etab.cles_exclues() | set(cles)
    referentiel._meta().update_one({"_id": verification_etab.EXCLUS}, {"$set": {"cles": sorted(exclus), "modifie_le": quand.isoformat(timespec="seconds")}}, upsert=True)
    resultat.update(retires=len(uais), sauvegarde=str(fichier), annulation=f'python -m outils.retrait_etablissements --restaurer "{fichier}" --confirmer')
    return resultat


def restaurer(col, base, o, fichier: str | Path, confirmer: bool = False) -> int:
    """Remet MongoDB comme avant, désarchive Odoo et retire l'exclusion. Refuse sans confirmation ou hors de donnees/."""
    if not confirmer:
        raise ValueError("Restauration refusée sans --confirmer.")
    chemin = Path(fichier).resolve()
    if (Path(RACINE) / "donnees").resolve() not in chemin.parents:
        raise ValueError("Sauvegarde refusée : le fichier doit être dans donnees/.")
    _ecriture_permise()
    retires, cles = 0, set()
    for ligne in chemin.read_text(encoding="utf-8").splitlines():
        if not ligne.strip():
            continue
        element = json_util.loads(ligne)
        if element["type"] == "etablissement":
            if col.find_one({"_id": element["doc"]["_id"]}, {"_id": 1}) is None:
                col.insert_one(element["doc"])
            cles.add(_cle_exclusion(element["doc"]))
            ids = element["odoo"] or {}
            for modele, liste in (("res.partner", [*(ids.get("contacts") or []), *([ids["societe"]] if ids.get("societe") else [])]), ("crm.lead", ids.get("opportunites") or [])):
                if liste:
                    o(modele, "write", liste, {"active": True})
            retires += 1
        elif base[element["type"]].find_one({"_id": element["doc"]["_id"]}, {"_id": 1}) is None:
            base[element["type"]].insert_one(element["doc"])
    reste = verification_etab.cles_exclues() - cles
    referentiel._meta().update_one({"_id": verification_etab.EXCLUS}, {"$set": {"cles": sorted(reste)}}, upsert=True)
    return retires


def texte(p: dict, r: dict) -> str:
    etat = f"RETIRÉS : {r['retires']}" if r["retires"] else "SIMULATION : rien n'a été retiré"
    t = [f"RETRAIT D'ÉTABLISSEMENTS – {etat} · {len(p['lignes'])} établissement(s) concerné(s)"]
    for l in p["lignes"]:
        o = l["odoo"]
        t.append(f"  {l['uai']} · {l['nom']} · {l['ville']} · {l['type']} · score {round(l['score'] or 0, 2)} · Odoo : {len(o.get('opportunites') or [])} opportunité(s), {len(o.get('contacts') or [])} contact(s)")
    if p["inconnus"]:
        t.append(f"  Inconnus (ignorés) : {', '.join(p['inconnus'])}")
    if r["retires"]:
        t += [f"  Sauvegarde : {r['sauvegarde']}", f"  Pour tout rétablir : {r['annulation']}", "  MongoDB : supprimé · Odoo : ARCHIVÉ (rétablissable) · exclusion : jamais recréé depuis la presse ou un fichier."]
    elif p["lignes"]:
        t.append("  Pour retirer : ajoutez --ecrire (sauvegarde JSON complète d'abord ; Odoo est archivé, pas supprimé).")
    return "\n".join(t)


def main() -> None:
    parser = argparse.ArgumentParser(description="Retirer des établissements (sauvegarde, archivage Odoo, exclusion).")
    parser.add_argument("--uai", nargs="+", metavar="UAI")
    parser.add_argument("--ecrire", action="store_true")
    parser.add_argument("--restaurer", metavar="FICHIER")
    parser.add_argument("--confirmer", action="store_true")
    a = parser.parse_args()
    try:
        col, base, o = referentiel.collection(), referentiel._base(), odoo_crm.odoo()
        if a.restaurer:
            print(f"{restaurer(col, base, o, a.restaurer, a.confirmer)} établissement(s) rétablis.")
            return
        p = plan(col, base, o, a.uai)
        print(texte(p, retirer(col, base, o, p, a.ecrire)))
    except ValueError as e:
        raise SystemExit(f"Refusé : {e}")


if __name__ == "__main__":
    main()
