"""Présentation des opportunités dans Odoo : UN SEUL niveau d'étoile pour tous, et le favori « Chauds – meilleur score d'abord » (tri par score décroissant, ouvert par défaut).

    python -m outils.odoo_presentation --etoiles                      SIMULATION : combien d'opportunités changeraient
    python -m outils.odoo_presentation --etoiles --ecrire             passe TOUTES les opportunités à a3.etoiles étoile(s) ; sauvegarde JSON des anciennes valeurs AVANT
    python -m outils.odoo_presentation --annuler-etoiles FICHIER --confirmer
    python -m outils.odoo_presentation --favori                       SIMULATION : ce qui serait créé
    python -m outils.odoo_presentation --favori --ecrire              crée (ou met à jour) le favori, sans doublon
    python -m outils.odoo_presentation --doublons-notes               SIMULATION : les notes « Brouillon de message (A4) » IDENTIQUES posées deux fois sur une même opportunité
    python -m outils.odoo_presentation --doublons-notes --ecrire      supprime les notes EN TROP (la plus ancienne de chaque paire est gardée) ; sauvegarde JSON de ce qui est supprimé AVANT
    python -m outils.odoo_presentation --restaurer-notes FICHIER --confirmer       recrée les notes supprimées, depuis la sauvegarde

Le classement des établissements se fait par le champ « Score NetEthic » (x_netethic_score), pas par les étoiles. Aucune écriture en mode démonstration (config agent.mode_simulation).
"""
from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from pathlib import Path

from config import CONFIG, RACINE
from outils import odoo_crm

NOM_FAVORI = "Chauds – meilleur score d'abord"
LOT = 200
FAVORI = {"name": NOM_FAVORI, "model_id": "crm.lead", "domain": "[('type', '=', 'opportunity')]", "context": "{}", "sort": json.dumps([f"{odoo_crm.CHAMP_SCORE} desc"]), "is_default": True, "user_id": False}


def _ecriture_permise() -> None:
    if CONFIG["agent"]["mode_simulation"]:
        raise ValueError("Mode démonstration (config agent.mode_simulation) : aucune écriture dans Odoo.")


def _dossier(dossier: Path | None = None) -> Path:
    cible = Path(dossier) if dossier else Path(RACINE) / "donnees" / "sauvegardes"
    base = (Path(RACINE) / "donnees").resolve()
    if cible.resolve() != base and base not in cible.resolve().parents:
        raise ValueError(f"Écriture refusée hors de donnees/ ({cible}).")
    cible.mkdir(parents=True, exist_ok=True)
    return cible


# ---------------------------------------------------------------------------
# Les étoiles
# ---------------------------------------------------------------------------
def plan_etoiles(o=None) -> dict:
    """Lit TOUTES les opportunités et dit lesquelles n'ont pas le niveau voulu. Ne fait que LIRE."""
    o = o or odoo_crm.odoo()
    niveau = odoo_crm.niveau_etoiles()
    leads = o("crm.lead", "search_read", [("type", "=", "opportunity")], fields=["priority"], limit=0)
    a_changer = [{"id": l["id"], "avant": str(l["priority"] or "0")} for l in leads if str(l["priority"] or "0") != niveau]
    repartition = {}
    for x in a_changer:
        repartition[x["avant"]] = repartition.get(x["avant"], 0) + 1
    return {"niveau": niveau, "total": len(leads), "a_changer": a_changer, "deja": len(leads) - len(a_changer), "repartition": repartition}


def appliquer_etoiles(plan: dict, o=None, ecrire: bool = False, dossier: Path | None = None, maintenant: datetime | None = None) -> dict:
    """Simulation par défaut. Avec `ecrire` : sauvegarde JSON des anciennes valeurs, puis écriture par lots. Renvoie le plan complété de `sauvegarde`, `annulation`, `ecrites`."""
    resultat = {**plan, "ecrites": 0, "sauvegarde": None, "annulation": None}
    if not ecrire or not plan["a_changer"]:
        return resultat
    _ecriture_permise()
    o = o or odoo_crm.odoo()
    fichier = _dossier(dossier) / f"odoo_etoiles_{(maintenant or datetime.now()).strftime('%Y%m%d_%H%M%S')}.json"
    fichier.write_text(json.dumps({"niveau": plan["niveau"], "avant": plan["a_changer"]}, ensure_ascii=False), encoding="utf-8")
    par_ancien: dict[str, list[int]] = {}
    for x in plan["a_changer"]:
        par_ancien.setdefault(x["avant"], []).append(x["id"])
    for ids in par_ancien.values():
        for i in range(0, len(ids), LOT):
            o("crm.lead", "write", ids[i:i + LOT], {"priority": plan["niveau"]})
            resultat["ecrites"] += len(ids[i:i + LOT])
    resultat.update(sauvegarde=str(fichier), annulation=f'python -m outils.odoo_presentation --annuler-etoiles "{fichier}" --confirmer')
    return resultat


def annuler_etoiles(fichier: str | Path, o=None, confirmer: bool = False) -> int:
    """Remet chaque opportunité à son ancien nombre d'étoiles. Refuse sans confirmation ou hors de donnees/."""
    if not confirmer:
        raise ValueError("Annulation refusée sans --confirmer.")
    chemin = Path(fichier).resolve()
    if (Path(RACINE) / "donnees").resolve() not in chemin.parents:
        raise ValueError("Sauvegarde refusée : le fichier doit être dans donnees/.")
    _ecriture_permise()
    o = o or odoo_crm.odoo()
    avant = json.loads(chemin.read_text(encoding="utf-8"))["avant"]
    par_ancien: dict[str, list[int]] = {}
    for x in avant:
        par_ancien.setdefault(x["avant"], []).append(x["id"])
    for ancien, ids in par_ancien.items():
        for i in range(0, len(ids), LOT):
            o("crm.lead", "write", ids[i:i + LOT], {"priority": ancien})
    return len(avant)


def texte_etoiles(r: dict) -> str:
    etat = "ÉCRIT" if r["ecrites"] else "SIMULATION : rien n'a été écrit"
    t = [f"ÉTOILES – {etat} · niveau voulu : {r['niveau']} étoile(s)",
         f"  Opportunités : {r['total']} · déjà au bon niveau : {r['deja']} · à changer : {len(r['a_changer'])}" + (" (" + ", ".join(f"{n} avec {e} étoile(s)" for e, n in sorted(r["repartition"].items())) + ")" if r["repartition"] else "")]
    if r["ecrites"]:
        t += [f"  Écrites : {r['ecrites']} · sauvegarde : {r['sauvegarde']}", f"  Pour annuler : {r['annulation']}"]
    elif r["a_changer"]:
        t.append("  Pour écrire : ajoutez --ecrire (une sauvegarde JSON et une commande d'annulation sont créées avant).")
    return "\n".join(t)


# ---------------------------------------------------------------------------
# Le favori trié par score
# ---------------------------------------------------------------------------
def favori(o=None, ecrire: bool = False) -> dict:
    """Crée le favori « Chauds – meilleur score d'abord » (tri par score décroissant, par défaut pour tous), ou le met à jour s'il existe : jamais de doublon. Simulation par défaut."""
    o = o or odoo_crm.odoo()
    existants = o("ir.filters", "search_read", [("name", "=", NOM_FAVORI), ("model_id", "=", "crm.lead")], fields=["sort", "is_default", "domain", "user_id"])
    if existants and all(e["sort"] == FAVORI["sort"] and e["is_default"] for e in existants[:1]):
        return {"action": "deja_la", "id": existants[0]["id"], "ecrit": False}
    action = "mise_a_jour" if existants else "creation"
    if not ecrire:
        return {"action": action, "id": existants[0]["id"] if existants else None, "ecrit": False}
    _ecriture_permise()
    if existants:
        o("ir.filters", "write", [existants[0]["id"]], {"sort": FAVORI["sort"], "is_default": True})
        return {"action": action, "id": existants[0]["id"], "ecrit": True}
    return {"action": action, "id": o("ir.filters", "create", dict(FAVORI)), "ecrit": True}


def texte_favori(r: dict) -> str:
    libelles = {"deja_la": "déjà en place", "creation": "serait créé" if not r["ecrit"] else "créé", "mise_a_jour": "serait mis à jour" if not r["ecrit"] else "mis à jour"}
    return (f"FAVORI « {NOM_FAVORI} » (tri : {odoo_crm.CHAMP_SCORE} décroissant, ouvert par défaut) : {libelles[r['action']]}."
            + ("" if r["ecrit"] or r["action"] == "deja_la" else " Pour l'écrire : ajoutez --ecrire. Il apparaît dans CRM, menu « Favoris »."))


# ---------------------------------------------------------------------------
# Les notes posées deux fois
# ---------------------------------------------------------------------------
ENTETE_NOTE = "Brouillon de message (A4)"


def _normaliser(corps: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", corps or "")).strip()


def plan_doublons_notes(o=None) -> dict:
    """Les notes « Brouillon de message (A4) » IDENTIQUES sur une même opportunité (deux dépôts lancés en même temps). Seules NOS notes sont concernées ; la plus ancienne de chaque paire est gardée. Lecture seule."""
    o = o or odoo_crm.odoo()
    notes = o("mail.message", "search_read", [("model", "=", "crm.lead"), ("body", "ilike", ENTETE_NOTE)], fields=["res_id", "body", "date"], limit=0, order="id asc")
    vues, en_trop, total = set(), [], 0
    for n in notes:
        texte = _normaliser(n["body"])
        if not texte.startswith(ENTETE_NOTE):                                                   # un autre message qui cite seulement ce titre : jamais touché
            continue
        total += 1
        cle = (n["res_id"], texte)
        if cle in vues:
            en_trop.append({"id": n["id"], "res_id": n["res_id"], "date": str(n.get("date") or ""), "body": n["body"]})
        else:
            vues.add(cle)
    return {"total": total, "opportunites": len({n["res_id"] for n in notes}), "a_supprimer": en_trop}


def supprimer_doublons_notes(plan: dict, o=None, ecrire: bool = False, dossier: Path | None = None, maintenant: datetime | None = None) -> dict:
    """Simulation par défaut. Avec `ecrire` : sauvegarde JSON complète des notes à supprimer (pour les recréer), puis suppression par lots."""
    resultat = {**plan, "supprimees": 0, "sauvegarde": None, "annulation": None}
    if not ecrire or not plan["a_supprimer"]:
        return resultat
    _ecriture_permise()
    o = o or odoo_crm.odoo()
    fichier = _dossier(dossier) / f"odoo_notes_doublons_{(maintenant or datetime.now()).strftime('%Y%m%d_%H%M%S')}.json"
    fichier.write_text(json.dumps({"notes": plan["a_supprimer"]}, ensure_ascii=False), encoding="utf-8")
    ids = [n["id"] for n in plan["a_supprimer"]]
    for i in range(0, len(ids), LOT):
        o("mail.message", "unlink", ids[i:i + LOT])
        resultat["supprimees"] += len(ids[i:i + LOT])
    resultat.update(sauvegarde=str(fichier), annulation=f'python -m outils.odoo_presentation --restaurer-notes "{fichier}" --confirmer')
    return resultat


def restaurer_notes(fichier: str | Path, o=None, confirmer: bool = False) -> int:
    """Recrée les notes supprimées (même texte, même opportunité, note interne). Refuse sans confirmation ou hors de donnees/."""
    if not confirmer:
        raise ValueError("Restauration refusée sans --confirmer.")
    chemin = Path(fichier).resolve()
    if (Path(RACINE) / "donnees").resolve() not in chemin.parents:
        raise ValueError("Sauvegarde refusée : le fichier doit être dans donnees/.")
    _ecriture_permise()
    o = o or odoo_crm.odoo()
    note = o("ir.model.data", "search_read", [("module", "=", "mail"), ("name", "=", "mt_note")], fields=["res_id"], limit=1)
    if not note:
        raise ValueError("Odoo : le type de message « Note interne » est introuvable.")
    notes = json.loads(chemin.read_text(encoding="utf-8"))["notes"]
    for n in notes:
        o("mail.message", "create", {"model": "crm.lead", "res_id": n["res_id"], "body": n["body"], "message_type": "comment", "subtype_id": note[0]["res_id"]})
    return len(notes)


def texte_doublons(r: dict) -> str:
    etat = "SUPPRIMÉES" if r["supprimees"] else "SIMULATION : rien n'a été supprimé"
    t = [f"NOTES EN DOUBLE – {etat}", f"  Notes « {ENTETE_NOTE} » : {r['total']} sur {r['opportunites']} opportunités · identiques et en trop : {len(r['a_supprimer'])}"]
    if r["supprimees"]:
        t += [f"  Supprimées : {r['supprimees']} · sauvegarde : {r['sauvegarde']}", f"  Pour les recréer : {r['annulation']}"]
    elif r["a_supprimer"]:
        t.append("  Pour supprimer : ajoutez --ecrire (la plus ancienne de chaque paire est gardée ; une sauvegarde JSON est créée avant).")
    return "\n".join(t)


def main() -> None:
    p = argparse.ArgumentParser(description="Présentation des opportunités dans Odoo : un seul niveau d'étoile, favori trié par score.")
    p.add_argument("--etoiles", action="store_true")
    p.add_argument("--annuler-etoiles", metavar="FICHIER")
    p.add_argument("--favori", action="store_true")
    p.add_argument("--doublons-notes", action="store_true")
    p.add_argument("--restaurer-notes", metavar="FICHIER")
    p.add_argument("--ecrire", action="store_true")
    p.add_argument("--confirmer", action="store_true")
    a = p.parse_args()
    try:
        if a.annuler_etoiles:
            print(f"{annuler_etoiles(a.annuler_etoiles, confirmer=a.confirmer)} opportunité(s) remises comme avant.")
        elif a.etoiles:
            print(texte_etoiles(appliquer_etoiles(plan_etoiles(), ecrire=a.ecrire)))
        elif a.favori:
            print(texte_favori(favori(ecrire=a.ecrire)))
        elif a.doublons_notes:
            print(texte_doublons(supprimer_doublons_notes(plan_doublons_notes(), ecrire=a.ecrire)))
        elif a.restaurer_notes:
            print(f"{restaurer_notes(a.restaurer_notes, confirmer=a.confirmer)} note(s) recréées.")
        else:
            p.error("choisissez --etoiles, --favori, --doublons-notes, --annuler-etoiles FICHIER ou --restaurer-notes FICHIER")
    except ValueError as e:
        raise SystemExit(f"Refusé : {e}")


if __name__ == "__main__":
    main()
