"""MongoDB -> Odoo : A3 enregistre dans Odoo les fiches d'établissements construites par A1b (collection `fiches_etablissements`), sans recopier ni inventer quoi que ce soit.

Ce qui part dans Odoo, pour chaque établissement :
  société       nom, code UAI, ville, adresse, site, email et téléphone OFFICIELS, réseaux sociaux (champs dédiés), adresses de fonction (champs dédiés), note complète « Fiche NetEthic »
  contacts      TOUTES les personnes trouvées (sauf les anciens) : nom, prénom, fonction, email et téléphone publiés, LinkedIn, catégorie, moyen de les joindre (champs dédiés), source et autres coordonnées (note) ;
                chaque nouvelle personne, adresse de fonction ou téléphone trouvé laisse une note « Contact ajouté » (source et date de lecture) dans l'opportunité
  opportunité   statut, score, VRAIE justification et sources d'A2
UN CHAUD EST ENREGISTRÉ MÊME SANS PERSONNE TROUVÉE : société et opportunité (avec la justification, les sources et le score d'A2) partent quand même ; les personnes s'ajoutent quand A1b les a trouvées.
Quand A2 change le score ou ajoute un cas, la fiche change : elle repart, et Odoo ne met à jour que l'opportunité.
Après un enregistrement réel, la fiche porte `odoo.partner_id`, `odoo.empreinte_synchronisee` et `a_synchroniser = False` : A3 ne repasse que sur ce qui a changé.

    python -m outils.synchro_odoo                       SIMULATION : montre ce qui serait fait dans Odoo, n'écrit rien
    python -m outils.synchro_odoo --ecrire              écrit dans Odoo, puis note la synchronisation dans MongoDB (annulable côté MongoDB)
    python -m outils.synchro_odoo --uai 0690001A ...    seulement ces établissements (même déjà synchronisés : Odoo ne change que ce qui a changé)
    python -m outils.synchro_odoo --ecrire --limite 100 par lots de 100 (chaque lot est noté à sa fin : une panne ne perd qu'un lot)
    python -m outils.synchro_odoo --rapport             les derniers passages réels vers Odoo (ce qui a été envoyé, ce qui a échoué)

Chaque matin, ce passage est la 4e tâche du DAG d'A2 (airflow/dags/netethic_veille_a2.py) : A2 classe, A1b enrichit les nouveaux Chauds, les fiches sont reconstruites, puis cette commande envoie à Odoo
les établissements nouveaux (créés avec leurs personnes) et ceux qui ont changé (nouveau cas, score, nouvelle personne : seule la partie qui a changé est mise à jour).

Les fiches que le contrat d'A3 refuserait (type inconnu, justification absente...) ne sont jamais envoyées : elles sont comptées, avec la cause."""
from __future__ import annotations

import argparse
import copy
from collections import Counter
from datetime import datetime
from pathlib import Path

from contrats import _telephone_e164
from outils import affichage, odoo_crm, referentiel
from outils.fiches import _date_fr
from outils import decideurs_mongo as mongo

RAPPORTS = "rapports_synchro_odoo"                                  # un document par passage réel : ce qui a été envoyé à Odoo (totaux, jamais de noms)
SANS_SYNCHRO = {"erreur", "refusée", "ignorée"}                    # actions après lesquelles une fiche n'est PAS considérée comme synchronisée


def fiche_a3_etendue(doc: dict) -> dict:
    """La fiche d'A3 enrichie de tout ce que la fiche d'établissement contient (réseaux, adresses de fonction, LinkedIn, sources…)."""
    fiche = copy.deepcopy(doc["fiche_a3"])
    e = doc["etablissement"]
    fiche.update({"adresse": e.get("adresse") or None, "code_postal": e.get("code_postal") or None, "site_web": e.get("site_web") or None,
                  "email_officiel": e.get("email_officiel") or None, "telephone_officiel": e.get("telephone_officiel") or None})
    fiche["reseaux"] = {reseau: adresse for reseau, adresse in doc.get("reseaux_sociaux", {}).items() if reseau != "autres" and adresse}
    fiche["adresses_fonction"] = [{"adresse": a["adresse"], "fonction": a.get("fonction", ""), "partagee": bool(a.get("partagee")), "source": a.get("source") or None} for a in doc.get("adresses_fonction", [])]
    fiche["telephones"] = [{"numero": t["numero"], "libelle": t.get("libelle", ""), "source": t.get("source") or None} for t in doc.get("telephones", [])]
    if not fiche["email_officiel"] and fiche["adresses_fonction"]:                              # pas d'email dans la liste officielle : celui trouvé par A1b (la direction d'abord) remplit le champ Email de la société
        choix = next((a for a in fiche["adresses_fonction"] if a["fonction"] == "Direction"), fiche["adresses_fonction"][0])
        fiche["email_officiel"] = choix["adresse"]
    if not fiche["telephone_officiel"] and fiche["telephones"]:                                 # idem pour le téléphone : le premier trouvé (sa source reste dans la note de la société)
        fiche["telephone_officiel"] = fiche["telephones"][0]["numero"]
    riches = {(c["nom"], c.get("prenom") or ""): c for c in doc.get("contacts", []) if c.get("statut") != "ancien"}
    for contact in fiche["contacts"]:
        riche = riches.get((contact["nom"], contact.get("prenom") or ""))
        if not riche:
            continue
        utilises = {_telephone_e164(contact.get("telephone_fixe")), _telephone_e164(contact.get("mobile"))}
        contact.update({"linkedin": riche.get("linkedin") or None, "categorie": riche.get("categorie") or None, "moyen_de_joindre": riche.get("moyen_de_joindre") or None,
                        "emails_autres": [x["adresse"] for x in riche.get("emails", []) if x["adresse"] != contact.get("email")],   # tout sauf l'email nominatif envoyé comme « email » du contact
                        "telephones_autres": [t["numero"] for t in riche.get("telephones", []) if _telephone_e164(t["numero"]) not in utilises],
                        "adresses_fonction": riche.get("adresses_fonction", []), "date_source": riche.get("date_source") or None})
    return fiche


def priorite(d: dict) -> int:
    """L'ordre d'envoi à Odoo : 0 = établissement JAMAIS envoyé (un nouveau Chaud, il doit être dans Odoo avant l'étape des messages), 1 = déjà dans Odoo avec un NOUVEAU cas pas encore signalé, 2 = le reste
    (score, contact, format changés). Sans cela, avec une limite par lot, un nouveau Chaud pouvait attendre derrière des centaines de fiches déjà connues."""
    odoo = d.get("odoo") or {}
    if not odoo.get("partner_id"):
        return 0
    deja = odoo.get("cas_notifies")
    cles = {c["cle"] for c in (d.get("classification") or {}).get("cas") or []}
    return 1 if deja is not None and cles - set(deja) else 2


def choisir(uais: list[str] | None = None, base=None, limite: int | None = None) -> tuple[list[dict], list[dict]]:
    """(fiches à envoyer à A3, fiches que le contrat d'A3 refuserait). Sans `uais` : celles qui ont changé depuis la dernière synchronisation (tout Chaud, avec ou sans personne trouvée) ;
    avec `uais` : celles-là, même déjà synchronisées. `limite` : les N premières, pour travailler par lots ; les nouveaux établissements d'abord, puis ceux qui ont un nouveau cas, puis le reste (par code UAI)."""
    base = base if base is not None else referentiel._base()
    filtre = {"uai": {"$in": [u.strip().upper() for u in uais]}} if uais else {"a_synchroniser": True}
    docs = sorted(base[mongo.FICHES].find(filtre, {"_id": 0}), key=lambda d: (priorite(d), d["uai"]))
    valides = [d for d in docs if d.get("fiche_a3_valide")]
    return (valides[:limite] if limite else valides), [d for d in docs if not d.get("fiche_a3_valide")]


def _noter(base, bilan: dict, aujourdhui: str, limite: int | None) -> None:
    base[RAPPORTS].insert_one({"date": aujourdhui, "heure": datetime.now().strftime("%H:%M"), "a_synchroniser": bilan["a_synchroniser"], "invalides": bilan["invalides"], "causes": dict(bilan["causes"]),
                               "synchronisees": bilan["synchronisees"], "non_synchronisees": bilan["non_synchronisees"], "actions": dict(bilan["actions"]), "lot": bilan["lot"], "limite": limite})


def rapports(base=None, combien: int = 5) -> str:
    """Les derniers passages réels vers Odoo (totaux seulement)."""
    base = base if base is not None else referentiel._base()
    derniers = list(base[RAPPORTS].find({}, {"_id": 0}).sort([("date", -1), ("heure", -1)]).limit(combien))
    if not derniers:
        return "Aucun passage réel vers Odoo n'est enregistré."
    lignes = ["DERNIERS PASSAGES VERS ODOO (totaux seulement, aucun nom)"]
    for r in derniers:
        actions = " · ".join(f"{n} × {a}" for a, n in sorted(r["actions"].items(), key=lambda x: -x[1])) or "rien à faire"
        alerte = f" ⚠ {r['non_synchronisees']} non synchronisée(s)" if r["non_synchronisees"] else ""
        lignes.append(f"  {r['date']} {r['heure']} : {r['a_synchroniser']} fiche(s) à envoyer, {r['synchronisees']} synchronisée(s){alerte} · Odoo : {actions}"
                      + (f" · refusées d'avance : {r['invalides']}" if r["invalides"] else ""))
    return "\n".join(lignes)


def lignes_nouveau_cas(c: dict) -> list[str]:
    """La note déposée dans l'opportunité quand un cas NOUVEAU apparaît : date, faits, journaux, résumé, un article lisible (et combien d'autres existent)."""
    n = int(c.get("nb_articles") or 0)
    article = c.get("article") or ""
    autres = f" (+ {n - 1} autre{'s' if n > 2 else ''} article{'s' if n > 2 else ''})" if n > 1 else ""
    lignes = [f"Date : {_date_fr(c.get('date'))}", f"Faits : {c.get('faits') or 'non précisés'}", f"Journaux : {', '.join(c.get('journaux') or [])}" if c.get("journaux") else "",
              f"Résumé : {c['resume']}" if c.get("resume") else "", f"Article : {article}{autres}" if article else (f"Articles : {n}" if n else "")]
    return [ligne for ligne in lignes if ligne]


def _nouveaux_cas(d: dict, notifier, uai: str) -> list[str]:
    """Les clés de cas à noter comme « signalés » pour cette fiche, après avoir déposé une note par cas NOUVEAU. La première fois (aucune liste), rien n'est signalé : ce sont des cas déjà dans la description.
    Un dépôt qui échoue ne marque pas le cas comme signalé : il sera retenté au prochain passage."""
    cas = (d.get("classification") or {}).get("cas") or []
    deja = (d.get("odoo") or {}).get("cas_notifies")
    if deja is None:                                                                            # première fois : ces cas sont déjà dans la description, rien à signaler
        return sorted(c["cle"] for c in cas)
    if notifier is None:                                                                        # sans notificateur (un outil, un test) : les nouveaux cas restent à signaler au prochain passage
        return sorted(deja)
    signales = set(deja)
    for c in cas:
        if c["cle"] in signales:
            continue
        try:
            notifier(uai, "Nouveau cas chaud", lignes_nouveau_cas(c))
            signales.add(c["cle"])
        except Exception:
            pass
    return sorted(signales)


def coordonnees_de_la_fiche(d: dict) -> dict[str, tuple[str, list[str]]]:
    """Tout ce que A1b a trouvé dans la fiche et qu'Odoo reçoit : {clé stable: (genre, lignes de la note)}. Genres : « personne » (sauf les anciens), « adresse » de fonction, « téléphone » de l'établissement.
    Chaque élément porte sa source (adresse de la page) et sa date de lecture."""
    trouve: dict[str, tuple[str, list[str]]] = {}
    for c in d.get("contacts", []):
        if c.get("statut") == "ancien":
            continue
        nom = f"{c.get('prenom') or ''} {c['nom']}".strip()
        lignes = [f"Contact : {nom}", f"Fonction : {c['fonction']}" if c.get("fonction") else "",
                  f"Email : {', '.join(e['adresse'] for e in c.get('emails') or [])}" if c.get("emails") else "",
                  f"Téléphone : {', '.join(t['numero'] for t in c.get('telephones') or [])}" if c.get("telephones") else "",
                  f"LinkedIn : {c['linkedin']}" if c.get("linkedin") else "",
                  f"Source : {c['source']}" if c.get("source") else "", f"Lu le : {_date_fr(c['date_source'])}" if c.get("date_source") else ""]
        trouve[c["cle"]] = ("personne", [x for x in lignes if x])
    for a in d.get("adresses_fonction", []):
        lignes = [f"Adresse : {a['adresse']}" + (f" ({a['fonction']})" if a.get("fonction") else ""), f"Source : {a['source']}" if a.get("source") else "", f"Lu le : {_date_fr(a['date'])}" if a.get("date") else ""]
        trouve[f"adresse|{a['adresse']}"] = ("adresse", [x for x in lignes if x])
    for t in d.get("telephones", []):
        lignes = [f"Téléphone : {t['numero']}" + (f" ({t['libelle']})" if t.get("libelle") else ""), f"Source : {t['source']}" if t.get("source") else "", f"Lu le : {_date_fr(t['date'])}" if t.get("date") else ""]
        trouve[f"tel|{t['numero']}"] = ("téléphone", [x for x in lignes if x])
    return trouve


def _nouveaux_contacts(d: dict, notifier, uai: str) -> list[str]:
    """Les clés de coordonnées à noter comme « signalées » pour cette fiche, après avoir déposé une note « Contact ajouté » par élément NOUVEAU (même principe que pour les cas).
    Première fois pour une fiche jamais envoyée : rien n'est signalé (tout arrive avec l'établissement). Première fois pour une fiche DÉJÀ envoyée avant ce suivi : sont considérés déjà dans Odoo les adresses,
    les téléphones et les personnes vérifiées ; les autres personnes (envoyées pour la première fois) reçoivent leur note. Un dépôt qui échoue sera retenté au passage suivant."""
    trouve = coordonnees_de_la_fiche(d)
    odoo = d.get("odoo") or {}
    deja = odoo.get("contacts_notifies")
    if deja is None:
        if not odoo.get("synchronise"):
            return sorted(trouve)
        verifiees = {c["cle"] for c in d.get("contacts", []) if c.get("verifie")}
        deja = [cle for cle, (genre, _) in trouve.items() if genre != "personne" or cle in verifiees]
    if notifier is None:
        return sorted(deja)
    signales = set(deja)
    for cle, (_, lignes) in trouve.items():
        if cle in signales:
            continue
        try:
            notifier(uai, "Contact ajouté", lignes)
            signales.add(cle)
        except Exception:
            pass
    return sorted(signales)


def synchroniser(base=None, uais: list[str] | None = None, simulation: bool = True, enregistrer=None, aujourdhui: str | None = None, dossier: Path | None = None, limite: int | None = None, notifier=None) -> dict:
    base = base if base is not None else referentiel._base()
    enregistrer = enregistrer or odoo_crm.enregistrer_lot
    aujourdhui = aujourdhui or datetime.now().strftime("%Y-%m-%d")
    docs, invalides = choisir(uais, base, limite)
    bilan = {"a_synchroniser": len(docs), "invalides": len(invalides), "causes": Counter(c for d in invalides for c in (d.get("fiche_a3_erreurs") or ["fiche"])), "simulation": simulation, "actions": Counter(),
             "synchronisees": 0, "non_synchronisees": 0, "lot": None, "resultats": None}
    if not docs:
        if not simulation:
            _noter(base, bilan, aujourdhui, limite)
        return bilan
    resultats = enregistrer([fiche_a3_etendue(d) for d in docs], simulation)
    bilan["resultats"] = resultats
    bilan["actions"] = Counter(resultats["action"])
    ids = resultats.attrs.get("ids_societes", {})
    ecartees = set(resultats[resultats["action"].isin(SANS_SYNCHRO)]["uai"])
    bilan["non_synchronisees"] = sum(1 for d in docs if d["uai"] in ecartees)
    if not simulation:
        ops = []
        for d in docs:
            if d["uai"] in ecartees:
                continue
            odoo = {"synchronise": True, "synchronise_le": aujourdhui, "empreinte_synchronisee": d["empreinte"], "partner_id": ids.get(d["uai"]) or (d.get("odoo") or {}).get("partner_id"),
                    "cas_notifies": _nouveaux_cas(d, notifier, d["uai"]), "contacts_notifies": _nouveaux_contacts(d, notifier, d["uai"])}
            ops.append((mongo.FICHES, d["uai"], {**d, "odoo": odoo, "a_synchroniser": False}, d))
        bilan["synchronisees"] = len(ops)
        if ops:
            bilan["lot"] = mongo.appliquer(base, ops, dossier, sauvegarde_complete=False)
        _noter(base, bilan, aujourdhui, limite)
    return bilan


def texte(b: dict) -> str:
    a = b["actions"]
    lignes = ["SYNCHRONISATION MONGODB → ODOO" + (" – SIMULATION : rien n'a été écrit (ajoutez --ecrire)" if b["simulation"] else f" – ÉCRIT (lot {b['lot'] or 'aucun : rien à changer'})") + " · totaux seulement, aucun nom",
              f"  Fiches à envoyer : {b['a_synchroniser']} · refusées d'avance par le contrat d'A3 : {b['invalides']}" + (" (" + " · ".join(f"{n} × {c}" for c, n in b["causes"].most_common()) + ")" if b["causes"] else "")]
    if b["resultats"] is not None:
        lignes.append("  Odoo : " + (" · ".join(f"{n} × {action}" for action, n in a.most_common()) or "rien à faire"))
        lignes.append(f"  Synchronisées (notées dans MongoDB) : {b['synchronisees']} · non synchronisées (erreur, refusée ou ignorée) : {b['non_synchronisees']}")
    if b["lot"]:
        lignes.append(f"  Pour annuler la NOTE de synchronisation dans MongoDB : python -m outils.decideurs_mongo --annuler {b['lot']} --confirmer (Odoo, lui, garde ce qui y a été écrit)")
    return "\n".join(lignes)


def main() -> None:
    parser = argparse.ArgumentParser(description="MongoDB -> Odoo : A3 enregistre les fiches d'établissements d'A1b (SIMULATION sans --ecrire).")
    parser.add_argument("--ecrire", action="store_true", help="écrit dans Odoo (SIMULATION sans cette option)")
    parser.add_argument("--uai", nargs="+", metavar="UAI", help="seulement ces établissements")
    parser.add_argument("--limite", type=int, default=None, help="nombre de fiches par lot")
    parser.add_argument("--rapport", action="store_true", help="affiche les derniers passages réels vers Odoo")
    a = parser.parse_args()
    try:
        if a.rapport:
            print(rapports())
            return
        print(affichage.pour_terminal(texte(synchroniser(uais=a.uai, simulation=not a.ecrire, limite=a.limite, notifier=odoo_crm.deposer_note_opportunite))))
    except (ValueError, PermissionError) as erreur:
        raise SystemExit(f"Refusé : {erreur}")


if __name__ == "__main__":
    main()
