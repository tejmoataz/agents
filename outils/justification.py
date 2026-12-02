"""Changer à la main la JUSTIFICATION d'un établissement (le texte qui explique son statut), à la demande d'une personne.

Ce qui change : seulement le texte `classification.justification`. Les faits (cas, sources, dates) et le statut ne bougent jamais ici.
Règles :
  - la personne qui demande (son nom) et la raison sont obligatoires, et gardées avec la date ;
  - AVANT d'écrire : sauvegarde JSON de l'ancien bloc dans donnees/sauvegardes, et commande d'annulation ;
  - sans `ecrire`, rien n'est écrit (simulation : on montre l'ancien et le nouveau texte) ;
  - le texte est contrôlé : pas vide, pas trop long, ni lien ni email ; aucun nom de personne ne doit y figurer (règle du projet : la phrase vient d'un modèle écrit par le code) ;
  - A2 ne réécrit plus ce texte quand il a été changé à la main (champ `classification.justification_manuelle`) ; les nouveaux cas et le statut continuent d'être enregistrés.

    python -m outils.justification --voir UAI
    python -m outils.justification --uai UAI --texte "..." --par "Prénom Nom" --raison "..." [--ecrire]
    python -m outils.justification --annuler FICHIER_DE_SAUVEGARDE --confirmer
"""
from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from pathlib import Path

from config import CONFIG, RACINE
from outils import referentiel

MAX = CONFIG["principal"]["justification_max_caracteres"]
LIEN = re.compile(r"https?://|www\.|\S+@\S+\.\S+", re.I)


def _dossier(dossier: Path | None = None) -> Path:
    cible = Path(dossier) if dossier else Path(RACINE) / "donnees" / "sauvegardes"
    base = (Path(RACINE) / "donnees").resolve()
    if cible.resolve() != base and base not in cible.resolve().parents:
        raise ValueError(f"Écriture refusée hors de donnees/ ({cible}).")
    cible.mkdir(parents=True, exist_ok=True)
    return cible


def controler(texte: str) -> list[str]:
    """Problèmes du nouveau texte (liste vide = acceptable)."""
    t = (texte or "").strip()
    problemes = []
    if not t:
        problemes.append("le texte est vide")
    if len(t) > MAX:
        problemes.append(f"le texte dépasse {MAX} caractères")
    if LIEN.search(t):
        problemes.append("le texte contient un lien ou un email")
    return problemes


def courante(col, uai: str) -> dict:
    doc = col.find_one({"_id": uai.strip().upper()}, {"nom": 1, "ville": 1, "classification": 1})
    if not doc:
        raise ValueError(f"{uai} : établissement introuvable dans la base.")
    c = doc.get("classification") or {}
    return {"uai": doc["_id"], "nom": doc.get("nom", ""), "ville": doc.get("ville", ""), "statut": c.get("statut", "froid"), "justification": c.get("justification", ""),
            "modifiee_a_la_main": bool(c.get("justification_manuelle")), "manuelle": c.get("justification_manuelle")}


def voir(col, uai: str) -> str:
    d = courante(col, uai)
    t = [f"{d['nom']} ({d['uai']}), {d['ville']} – statut {d['statut'].upper()}", f"Justification actuelle : {d['justification'] or '(aucune)'}"]
    if d["modifiee_a_la_main"]:
        m = d["manuelle"]
        t.append(f"Modifiée à la main le {m.get('date')} par {m.get('par')} ({m.get('raison')}).")
    return "\n".join(t)


def appliquer(col, uai: str, texte: str, par: str, raison: str, ecrire: bool = False, dossier: Path | None = None, maintenant: datetime | None = None) -> dict:
    """Montre (simulation) ou applique le nouveau texte. Renvoie {ancien, nouveau, ecrit, sauvegarde, annulation}."""
    actuel = courante(col, uai)
    if ecrire and (not (par or "").strip() or not (raison or "").strip()):          # pour MONTRER l'ancien et le nouveau texte, ni nom ni raison ; pour ÉCRIRE, les deux
        raise ValueError("Il faut le nom de la personne qui demande ce changement et la raison : sans eux, rien n'est changé.")
    problemes = controler(texte)
    if problemes:
        raise ValueError("Texte refusé : " + " ; ".join(problemes) + ".")
    nouveau = texte.strip()
    r = {"uai": actuel["uai"], "nom": actuel["nom"], "statut": actuel["statut"], "ancien": actuel["justification"], "nouveau": nouveau, "ecrit": False, "sauvegarde": None, "annulation": None}
    if nouveau == actuel["justification"]:
        r["note"] = "Le texte est identique : rien à changer."
        return r
    if not ecrire:
        return r
    quand = maintenant or datetime.now()
    dossier = _dossier(dossier)
    fichier = dossier / f"justification_{actuel['uai']}_{quand.strftime('%Y%m%d_%H%M%S')}.json"
    avant = col.find_one({"_id": actuel["uai"]}, {"classification.justification": 1, "classification.justification_manuelle": 1}) or {}
    ancien_bloc = (avant.get("classification") or {})
    fichier.write_text(json.dumps({"uai": actuel["uai"], "justification": ancien_bloc.get("justification"), "justification_manuelle": ancien_bloc.get("justification_manuelle")}, ensure_ascii=False, indent=2),
                       encoding="utf-8")
    col.update_one({"_id": actuel["uai"]}, {"$set": {"classification.justification": nouveau, "classification.justification_manuelle": {
        "date": quand.strftime("%Y-%m-%d"), "par": par.strip(), "raison": raison.strip(), "ancien_texte": actuel["justification"]}}})
    r.update(ecrit=True, sauvegarde=str(fichier), annulation=f"python -m outils.justification --annuler \"{fichier}\" --confirmer")
    return r


def annuler(col, fichier: str | Path) -> str:
    """Remet le texte (et l'état « modifié à la main ») comme dans la sauvegarde. Refuse un fichier hors de donnees/."""
    chemin = Path(fichier).resolve()
    if (Path(RACINE) / "donnees").resolve() not in chemin.parents:
        raise ValueError("Sauvegarde refusée : le fichier doit être dans donnees/.")
    s = json.loads(chemin.read_text(encoding="utf-8"))
    uai = s["uai"]
    if not col.find_one({"_id": uai}, {"_id": 1}):
        raise ValueError(f"{uai} : établissement introuvable.")
    modifs, retraits = {}, {}
    for champ, cle in (("justification", "classification.justification"), ("justification_manuelle", "classification.justification_manuelle")):
        if s.get(champ) is None:
            retraits[cle] = ""
        else:
            modifs[cle] = s[champ]
    ordre = {}
    if modifs:
        ordre["$set"] = modifs
    if retraits:
        ordre["$unset"] = retraits
    col.update_one({"_id": uai}, ordre)
    return f"{uai} : justification remise comme avant le changement."


def texte(r: dict) -> str:
    t = [f"{r['nom']} ({r['uai']}) – statut {r['statut'].upper()} (inchangé)", f"AVANT : {r['ancien'] or '(aucune)'}", f"APRÈS : {r['nouveau']}"]
    if r.get("note"):
        t.append(r["note"])
    elif r["ecrit"]:
        t += [f"ÉCRIT. Sauvegarde : {r['sauvegarde']}", f"Pour annuler : {r['annulation']}"]
    else:
        t.append("SIMULATION : rien n'est écrit. Pour l'enregistrer : dire « oui » avec votre nom et la raison.")
    return "\n".join(t)


def main() -> None:
    p = argparse.ArgumentParser(description="Changer à la main la justification d'un établissement (sauvegarde et annulation).")
    p.add_argument("--voir", metavar="UAI")
    p.add_argument("--uai")
    p.add_argument("--texte")
    p.add_argument("--par", help="nom de la personne qui demande")
    p.add_argument("--raison")
    p.add_argument("--ecrire", action="store_true")
    p.add_argument("--annuler", metavar="FICHIER")
    p.add_argument("--confirmer", action="store_true")
    a = p.parse_args()
    col = referentiel.collection()
    try:
        if a.annuler:
            if not a.confirmer:
                raise SystemExit("Pour annuler, relancez avec --confirmer.")
            print(annuler(col, a.annuler))
        elif a.voir:
            print(voir(col, a.voir))
        elif a.uai and a.texte:
            print(texte(appliquer(col, a.uai, a.texte, a.par or "", a.raison or "", a.ecrire)))
        else:
            p.error("choisissez --voir UAI, --uai UAI --texte ... --par ... --raison ..., ou --annuler FICHIER")
    except ValueError as e:
        raise SystemExit(f"Refusé : {e}")


if __name__ == "__main__":
    main()
