"""Le MESSAGE dans Odoo : des champs modifiables sur chaque opportunité, et la relecture de ce que l'équipe y corrige.

Dans la fiche de l'opportunité (onglet « Message NetEthic ») : statut (À valider / Validé / Refusé), objet, texte, destinataire, email, version.
  - Le brouillon d'A4 y est écrit à chaque nouvelle version (en plus de la note dans l'historique).
  - L'équipe corrige l'objet ou le texte directement dans Odoo, ou passe le statut à « Validé » ou « Refusé ».
  - `relire` lit ces corrections et les enregistre dans MongoDB : un texte corrigé à la main devient une nouvelle version PROTÉGÉE (jamais réécrite par un passage automatique) ; « Validé » valide le brouillon
    (refusé s'il reste « [À COMPLÉTER » ou un avertissement : Odoo est alors remis à « À valider »). Rien n'est jamais envoyé.

    python -m outils.odoo_message --preparer                 SIMULATION : les champs, l'onglet et les filtres qui seraient créés dans Odoo
    python -m outils.odoo_message --preparer --ecrire        les crée (sans doublon)
    python -m outils.odoo_message --remplir [--ecrire] [--limite N]     écrit les champs des brouillons qui ne les ont pas encore (sans nouvelle note)
    python -m outils.odoo_message --relire [--ecrire]        lit les corrections faites dans Odoo (SIMULATION sans --ecrire : on les compte)
"""
from __future__ import annotations

import argparse
import re
from collections import Counter

from config import CONFIG
from outils import decideurs_mongo as mongo
from outils import messages, odoo_crm, referentiel

STATUTS = (("a_valider", "À valider"), ("valide", "Validé"), ("refuse", "Refusé"))
CHAMPS = {"x_netethic_msg_statut": ("Message – statut", "selection"), "x_netethic_msg_objet": ("Message – objet", "char"), "x_netethic_msg_texte": ("Message – texte", "text"),
          "x_netethic_msg_destinataire": ("Message – destinataire", "char"), "x_netethic_msg_email": ("Message – email du destinataire", "char"), "x_netethic_msg_version": ("Message – version", "integer")}
VUE = "crm.lead.form.netethic.message"
FILTRES = (("Messages à valider", "[('x_netethic_msg_statut', '=', 'a_valider')]"), ("Messages validés", "[('x_netethic_msg_statut', '=', 'valide')]"))
ARCH = """<xpath expr="//page[@name='internal_notes']" position="after">
  <page string="Message NetEthic" name="netethic_message">
    <div class="text-muted mb-2">Corrigez l'objet ou le texte ici, puis passez le statut à « Validé ». Rien n'est envoyé automatiquement : la personne qui envoie le fait depuis sa propre messagerie. Si l'adresse du destinataire est vide, saisissez-la : sans elle, le message ne peut pas être validé.</div>
    <group>
      <group><field name="x_netethic_msg_statut"/><field name="x_netethic_msg_version" readonly="1"/></group>
      <group><field name="x_netethic_msg_destinataire" readonly="1"/><field name="x_netethic_msg_email"/></group>
    </group>
    <group><field name="x_netethic_msg_objet" colspan="2"/><field name="x_netethic_msg_texte" colspan="2"/></group>
  </page>
</xpath>"""
LOT = 100


def _ecriture_permise() -> None:
    if CONFIG["agent"]["mode_simulation"]:
        raise ValueError("Mode démonstration (config agent.mode_simulation) : aucune écriture dans Odoo.")


# ---------------------------------------------------------------------------
# Préparer Odoo : les champs, l'onglet, les filtres
# ---------------------------------------------------------------------------
def preparer(o=None, ecrire: bool = False) -> list[str]:
    """Crée (sans doublon) les champs, l'onglet « Message NetEthic » et deux filtres. Renvoie ce qui a été (ou serait) fait. Simulation par défaut."""
    o = o or odoo_crm.odoo()
    actions = []
    existants = {c["name"] for c in o("ir.model.fields", "search_read", [("model", "=", "crm.lead"), ("name", "in", list(CHAMPS))], fields=["name"])}
    manquants = [n for n in CHAMPS if n not in existants]
    id_modele = None
    if manquants and ecrire:
        _ecriture_permise()
        id_modele = o("ir.model", "search", [("model", "=", "crm.lead")])[0]
    for nom in manquants:
        libelle, type_ = CHAMPS[nom]
        if ecrire:
            valeurs = {"name": nom, "field_description": libelle, "model_id": id_modele, "ttype": type_, "state": "manual"}
            if type_ == "selection":
                valeurs["selection_ids"] = [[0, 0, {"value": v, "name": n, "sequence": i}] for i, (v, n) in enumerate(STATUTS, start=1)]
            o("ir.model.fields", "create", valeurs)
        actions.append(f"champ « {libelle} » ({nom}) : {'créé' if ecrire else 'serait créé'}")
    vues = o("ir.ui.view", "search_read", [("name", "=", VUE), ("model", "=", "crm.lead")], fields=["arch_db"])
    if vues and re.search(r'<field name="x_netethic_msg_email"[^>]*readonly', vues[0]["arch_db"] or ""):     # ancienne version de l'onglet : l'email du destinataire n'était pas modifiable
        if ecrire:
            _ecriture_permise()
            o("ir.ui.view", "write", [vues[0]["id"]], {"arch": ARCH})
        mot = "mis à jour (l'email du destinataire devient modifiable)" if ecrire else "serait mis à jour (l'email du destinataire deviendrait modifiable)"
        actions.append(f"onglet « Message NetEthic » : {mot}")
    if not vues:
        if ecrire:
            _ecriture_permise()
            parent = o("ir.model.data", "search_read", [("module", "=", "crm"), ("name", "=", "crm_lead_view_form")], fields=["res_id"], limit=1)
            if not parent:
                raise ValueError("La vue « formulaire des opportunités » du CRM est introuvable.")
            o("ir.ui.view", "create", {"name": VUE, "model": "crm.lead", "type": "form", "inherit_id": parent[0]["res_id"], "mode": "extension", "priority": 99, "arch": ARCH})
        actions.append(f"onglet « Message NetEthic » dans la fiche : {'créé' if ecrire else 'serait créé'}")
    for nom, domaine in FILTRES:
        if not o("ir.filters", "search_count", [("name", "=", nom), ("model_id", "=", "crm.lead")]):
            if ecrire:
                _ecriture_permise()
                o("ir.filters", "create", {"name": nom, "model_id": "crm.lead", "domain": domaine, "context": "{}", "sort": '["x_netethic_score desc"]', "is_default": False, "user_id": False})
            actions.append(f"filtre « {nom} » : {'créé' if ecrire else 'serait créé'}")
    return actions or ["Odoo est déjà prêt : champs, onglet et filtres existent."]


# ---------------------------------------------------------------------------
# Écrire le brouillon dans les champs
# ---------------------------------------------------------------------------
def champs_du_brouillon(doc: dict) -> dict:
    """Ce qui est écrit dans Odoo pour ce brouillon (aussi gardé dans MongoDB pour reconnaître plus tard une correction faite dans Odoo)."""
    d = doc.get("destinataire") or {}
    return {"statut": doc["statut"], "objet": doc["objet"], "texte": doc["corps"], "version": int(doc["version"]),
            "destinataire": ", ".join(x for x in (d.get("nom"), d.get("fonction")) if x) or "la direction de l'établissement", "email": d.get("email") or ""}


def _valeurs_odoo(c: dict) -> dict:
    return {"x_netethic_msg_statut": c["statut"], "x_netethic_msg_objet": c["objet"], "x_netethic_msg_texte": c["texte"], "x_netethic_msg_version": c["version"],
            "x_netethic_msg_destinataire": c["destinataire"], "x_netethic_msg_email": c["email"]}


def _leads_par_uai(o, uais: list[str]) -> dict[str, int]:
    """{uai: id de l'opportunité}. Deux lectures pour tout le lot."""
    societes = {s["id"]: s["ref"] for s in o("res.partner", "search_read", [("ref", "in", uais), ("is_company", "=", True)], fields=["ref"])}
    leads = o("crm.lead", "search_read", [("partner_id", "in", list(societes)), ("type", "=", "opportunity")], fields=["partner_id"]) if societes else []
    return {societes[l["partner_id"][0]]: l["id"] for l in leads}


def ecrire_champs(uai: str, doc: dict, o=None) -> dict:
    """Écrit le brouillon dans les champs de l'opportunité de cet établissement. Renvoie les valeurs écrites. Lève ValueError si l'établissement ou l'opportunité manque."""
    _ecriture_permise()
    o = o or odoo_crm.odoo()
    lead = _leads_par_uai(o, [uai]).get(uai)
    if lead is None:
        raise ValueError(f"{uai} : pas d'opportunité dans Odoo")
    champs = champs_du_brouillon(doc)
    o("crm.lead", "write", [lead], _valeurs_odoo(champs))
    return champs


def remplir(base=None, o=None, ecrire: bool = False, limite: int | None = None, aujourdhui: str | None = None, dossier=None) -> dict:
    """Écrit les champs des brouillons qui ne les ont pas encore (ou dont la version a changé), SANS nouvelle note dans l'historique. Simulation par défaut. `limite` : par lots."""
    base = base if base is not None else referentiel._base()
    docs = [d for d in base[mongo.MESSAGES].find({}, {"_id": 0}) if (d.get("odoo") or {}).get("champs") != champs_du_brouillon(d)]
    stats = Counter(a_remplir=len(docs))
    docs = docs[:limite] if limite else docs
    if not ecrire:
        return {"stats": stats, "erreurs": {}, "lot": None}
    _ecriture_permise()
    o = o or odoo_crm.odoo()
    leads, ops, erreurs = _leads_par_uai(o, [d["uai"] for d in docs]), [], {}
    for d in docs:
        lead = leads.get(d["uai"])
        if lead is None:
            erreurs[d["uai"]] = "pas d'opportunité dans Odoo"
            stats["erreurs"] += 1
            continue
        try:
            champs = champs_du_brouillon(d)
            o("crm.lead", "write", [lead], _valeurs_odoo(champs))
        except Exception as e:                                                                  # une panne sur un établissement n'arrête pas les autres
            erreurs[d["uai"]] = str(e)[:160]
            stats["erreurs"] += 1
            continue
        stats["ecrits"] += 1
        ops.append((mongo.MESSAGES, d["uai"], {**d, "odoo": {**(d.get("odoo") or {}), "champs": champs}}, d))
    stats["reste"] = max(0, stats["a_remplir"] - len(docs))
    return {"stats": stats, "erreurs": erreurs, "lot": mongo.appliquer(base, ops, dossier, sauvegarde_complete=False) if ops else None}


# ---------------------------------------------------------------------------
# Relire les corrections faites dans Odoo
# ---------------------------------------------------------------------------
def lire_odoo(o) -> dict[str, dict]:
    """{uai: {statut, objet, texte}} : ce qu'Odoo contient aujourd'hui, pour les opportunités qui ont un message."""
    leads = o("crm.lead", "search_read", [("x_netethic_msg_texte", "!=", False)], fields=["partner_id", "x_netethic_msg_statut", "x_netethic_msg_objet", "x_netethic_msg_texte", "x_netethic_msg_email"], limit=0)
    refs = {s["id"]: s["ref"] for s in o("res.partner", "search_read", [("id", "in", [l["partner_id"][0] for l in leads if l["partner_id"]])], fields=["ref"])} if leads else {}
    return {refs[l["partner_id"][0]]: {"statut": l["x_netethic_msg_statut"] or "", "objet": l["x_netethic_msg_objet"] or "", "texte": l["x_netethic_msg_texte"] or "", "email": (l.get("x_netethic_msg_email") or "").strip().lower()}
            for l in leads if l["partner_id"] and l["partner_id"][0] in refs}


def _depot_en_attente(base, uai: str) -> bool:
    """Vrai si la version ou le statut actuel du brouillon n'a pas encore été déposé dans Odoo."""
    d = base[mongo.MESSAGES].find_one({"uai": uai}, {"_id": 0, "version": 1, "statut": 1, "odoo": 1})
    return not (d["odoo"].get("version_deposee") == d["version"] and d["odoo"].get("statut_depose") == d["statut"])


def _remettre_a_valider(base, o, uai: str, raison: str, notifier, dossier=None) -> None:
    """Une validation refusée : Odoo est remis d'équerre (statut « À valider ») et une note dit pourquoi, pour que la personne sache quoi corriger."""
    doc = base[mongo.MESSAGES].find_one({"uai": uai}, {"_id": 0})
    champs = ecrire_champs(uai, doc, o)
    messages._ecrire_doc(base, {**doc, "odoo": {**(doc.get("odoo") or {}), "champs": champs}}, doc, dossier)
    notifier(uai, "Validation refusée", [f"Raison : {raison}", "Corrigez le message dans l'onglet « Message NetEthic », puis passez de nouveau le statut à « Validé »."])


def relire(base=None, o=None, ecrire: bool = False, deposer=None, dossier=None, notifier=None) -> dict:
    """Compare Odoo avec ce qu'A4 y a écrit en dernier. Un texte ou un objet changé = une NOUVELLE VERSION de la personne (protégée). Un statut passé à Validé ou Refusé = le brouillon est validé ou refusé
    (validation refusée s'il reste « [À COMPLÉTER » ou un avertissement : Odoo est remis à « À valider » et la raison est dite). Simulation par défaut : on compte seulement.
    `deposer(uais)` remet Odoo d'équerre (champs et note de la nouvelle version) pour les brouillons touchés ; par défaut le dépôt réel."""
    base = base if base is not None else referentiel._base()
    o = o or odoo_crm.odoo()
    dans_odoo = lire_odoo(o)
    stats, refus, touches = Counter(lus=len(dans_odoo)), {}, []
    for uai, v in sorted(dans_odoo.items()):
        d = base[mongo.MESSAGES].find_one({"uai": uai}, {"_id": 0})
        champs = ((d or {}).get("odoo") or {}).get("champs")
        if not d or not champs:                                                                 # jamais écrit par nous : rien à comparer
            continue
        texte_change = (v["objet"], v["texte"]) != (champs["objet"], champs["texte"])
        email_change = bool(v["email"]) and v["email"] != (champs.get("email") or "").strip().lower()                  # une adresse saisie ou corrigée dans Odoo (vide = on ne touche à rien)
        statut_change = v["statut"] in ("valide", "refuse") and v["statut"] != champs["statut"]
        if not (texte_change or email_change or statut_change):
            continue
        stats["corriges"] += int(texte_change)
        stats["adresses"] += int(email_change)
        stats["statuts"] += int(statut_change)
        if not ecrire:
            continue
        _ecriture_permise()
        touches.append(uai)
        if texte_change or email_change:
            messages.enregistrer_version(base, uai, v["objet"], v["texte"], "Odoo", "modifié dans Odoo" + (" (adresse du destinataire)" if email_change else ""), dossier=dossier, email=v["email"] if email_change else None)
        if statut_change:
            try:
                (messages.valider(base, uai, dossier=dossier) if v["statut"] == "valide" else messages.refuser(base, uai, "refusé dans Odoo", dossier=dossier))
                stats["valides" if v["statut"] == "valide" else "refuses"] += 1
            except ValueError as e:
                refus[uai] = str(e)[:200]
                stats["validations_refusees"] += 1
    if ecrire and touches:
        a_remettre = [u for u in touches if u in refus]
        a_deposer = [u for u in touches if _depot_en_attente(base, u)]
        if deposer is None:
            from agents import a4
            deposer = lambda uais: a4._deposer(uais)
        if a_deposer:
            deposer(a_deposer)
        for uai in a_remettre:
            _remettre_a_valider(base, o, uai, refus[uai], notifier or odoo_crm.deposer_note_opportunite, dossier)
    return {"stats": stats, "refus": refus, "touches": touches}


def texte(r: dict, titre: str) -> str:
    s = r["stats"]
    return f"{titre} · totaux seulement, aucun nom\n  " + " · ".join(f"{k.replace('_', ' ')} : {v}" for k, v in s.items()) + (f"\n  Validations refusées (raison dite dans la note) : {len(r['refus'])}" if r.get("refus") else "")


def main() -> None:
    p = argparse.ArgumentParser(description="Le message dans Odoo : champs modifiables, remplissage, relecture des corrections.")
    p.add_argument("--preparer", action="store_true")
    p.add_argument("--remplir", action="store_true")
    p.add_argument("--relire", action="store_true")
    p.add_argument("--ecrire", action="store_true")
    p.add_argument("--limite", type=int, default=None)
    a = p.parse_args()
    try:
        if a.preparer:
            print(("ODOO – " + ("ÉCRIT" if a.ecrire else "SIMULATION : rien n'a été écrit (ajoutez --ecrire)")) + "\n  " + "\n  ".join(preparer(ecrire=a.ecrire)))
        elif a.remplir:
            r = remplir(ecrire=a.ecrire, limite=a.limite)
            print(texte(r, "CHAMPS DU MESSAGE – " + ("ÉCRITS" if a.ecrire else "SIMULATION : rien n'a été écrit (ajoutez --ecrire)")) + (f"\n  Erreurs : {r['erreurs']}" if r["erreurs"] else "")
                  + (f"\n  Il en reste {r['stats']['reste']} : relancez la même commande." if r["stats"].get("reste") else ""))
        elif a.relire:
            print(texte(relire(ecrire=a.ecrire), "CORRECTIONS LUES DANS ODOO – " + ("ENREGISTRÉES" if a.ecrire else "SIMULATION : rien n'a été enregistré (ajoutez --ecrire)")))
        else:
            p.error("choisissez --preparer, --remplir ou --relire")
    except ValueError as e:
        raise SystemExit(f"Refusé : {e}")


if __name__ == "__main__":
    main()
