"""
Outils Odoo de l'agent A3 (les « mains » d'A3).

  chercher_dans_odoo(uai=..., email=..., nom=...)  -> lecture seule
  lister_opportunites(ville=..., statut=..., nom=...) -> lecture seule : liste des opportunités (ex. les Chauds de Lyon)
  enregistrer_lot(fiches, simulation=...)          -> crée ou met à jour, sans doublon :
        société   (établissement, reconnue par son code UAI, champ « ref » d'Odoo)
        contacts  (personnes cibles, reconnues par leur email, sinon par leur nom dans la société)
        opportunité (une par établissement, avec statut, score et justification)
  resumer(resultats)                                -> tableau court pour l'agent

Tout ce qu'A1b a trouvé est enregistré : les informations IMPORTANTES dans des champs dédiés (réseaux sociaux, adresses de fonction, LinkedIn, catégorie, moyen de joindre : champs « x_netethic_* » créés
automatiquement sur res.partner, filtrables dans Odoo), TOUT LE RESTE (sources, numéros libellés, autres emails…) dans une note « Fiche NetEthic » ajoutée à la fin des Notes, qui ne touche jamais au texte
écrit à la main.

Règles :
  - mode simulation : rien n'est écrit, on voit ce qui SERAIT fait ;
  - seuls les champs qui changent sont écrits (2e lancement = 0 modification) ;
  - une valeur absente dans la fiche n'efface jamais une valeur déjà présente dans Odoo ;
  - les lectures sont groupées (une requête pour tous les UAI, une pour tous les emails...).
"""
from __future__ import annotations

import html
import math
import os
import re
import xmlrpc.client
from functools import cache

import numpy as np
import pandas as pd
from bs4 import BeautifulSoup
from pydantic import ValidationError

from config import CONFIG, variable_env
from contrats import FicheEtablissement
from outils.texte import normaliser_libelle

REGLAGES = CONFIG["a3"]
CHAMP_SCORE = REGLAGES["champ_score"]
STATUTS = CONFIG["classification"]["statuts"]

CHAMPS_M2O = {"parent_id", "country_id", "partner_id"}      # Odoo les renvoie sous la forme [id, nom]
CHAMPS_HTML = {"comment", "description"}                     # comparés sur leur texte, pas sur le HTML
CHAMPS_SOCIETE = ["name", "is_company", "ref", "city", "country_id", "category_id"]
CHAMPS_CONTACT = ["name", "parent_id", "type", "function", "email", "phone", "mobile", "comment"]
CHAMPS_LEAD = ["name", "type", "partner_id", "priority", "description", "tag_ids"]
COLONNES = ["uai", "objet", "nom", "action", "detail"]
STANDARD_SOCIETE = ["website", "phone", "email", "street", "zip"]
CHAMPS_PERSONNALISES = {       # champ Odoo -> libellé ; tous de type texte, sur res.partner (société ET contact), créés au besoin
    "x_netethic_linkedin": "LinkedIn", "x_netethic_facebook": "Facebook", "x_netethic_instagram": "Instagram", "x_netethic_youtube": "YouTube", "x_netethic_x": "X (Twitter)",
    "x_netethic_tiktok": "TikTok", "x_netethic_email_direction": "Email de la direction", "x_netethic_email_vie_scolaire": "Email de la vie scolaire",
    "x_netethic_email_secretariat": "Email du secrétariat", "x_netethic_categorie": "Catégorie NetEthic", "x_netethic_moyen_contact": "Moyen de contact NetEthic"}
FONCTION_VERS_CHAMP = {"Direction": "x_netethic_email_direction", "Vie scolaire": "x_netethic_email_vie_scolaire", "Secrétariat / accueil": "x_netethic_email_secretariat"}
NOMS_RESEAUX = {"linkedin": "LinkedIn", "facebook": "Facebook", "instagram": "Instagram", "youtube": "YouTube", "x": "X", "tiktok": "TikTok"}
TITRE_NOTE = "Fiche NetEthic"
MARQUE_NOTE = re.compile(rf"<h3[^>]*>\s*{TITRE_NOTE}\s*</h3>", re.I)
NOTE_ANCIENNE = re.compile(r"\s*(?:<p>)?\s*Source : \S+\s*(?:</p>)?\s*")           # l'ancien commentaire de contact (la source seule) : remplacé, pas dupliqué


# ---------------------------------------------------------------------------
# Connexion
# ---------------------------------------------------------------------------
def _url_odoo() -> str:
    """L'adresse d'Odoo. Dans un conteneur Docker (Airflow), « localhost » désigne le conteneur lui-même, pas votre PC : on le remplace par host.docker.internal."""
    url = variable_env("ODOO_URL")
    if os.path.exists("/.dockerenv"):
        url = re.sub(r"//(?:localhost|127\.0\.0\.1)(?=[:/]|$)", "//host.docker.internal", url)
    return url


class Odoo:
    def __init__(self):
        url = _url_odoo()
        self.base, self.cle = variable_env("ODOO_DB"), variable_env("ODOO_API_KEY")
        commun = xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/common")
        self.uid = commun.authenticate(self.base, variable_env("ODOO_LOGIN"), self.cle, {})
        if not self.uid:
            raise PermissionError("Odoo : authentification refusée (vérifier ODOO_LOGIN et ODOO_API_KEY)")
        self._objet = xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/object", allow_none=True)

    def __call__(self, modele: str, methode: str, *arguments, **options):
        return self._objet.execute_kw(self.base, self.uid, self.cle, modele, methode, list(arguments), options)


@cache
def odoo() -> Odoo:
    return Odoo()


# ---------------------------------------------------------------------------
# Lecture seule
# ---------------------------------------------------------------------------
def chercher_dans_odoo(uai: str | None = None, email: str | None = None, nom: str | None = None) -> list[dict]:
    """Cherche des sociétés (par UAI) ou des contacts (par email, ou par morceau de nom)."""
    if uai:
        domaine = [("ref", "=", uai.strip().upper()), ("is_company", "=", True)]
    elif email:
        domaine = [("email", "=ilike", email.strip())]
    elif nom:
        domaine = [("name", "ilike", nom.strip())]
    else:
        raise ValueError("indiquer uai, email ou nom")
    champs = ["name", "is_company", "ref", "city", "parent_id", "function", "email", "phone", "mobile"]
    trouves = odoo()("res.partner", "search_read", domaine, fields=champs, limit=REGLAGES["limite_recherche"])
    _ajouter_contacts_et_opportunites(trouves)
    return trouves


def lister_opportunites(ville: str | None = None, statut: str | None = None, nom: str | None = None,
                        limite: int | None = None) -> list[dict]:
    """Opportunités d'Odoo (lecture seule), filtrées par ville de l'établissement, statut (étiquette, ex. Chaud) et/ou
    morceau de nom. Une ligne par opportunité : code UAI, établissement, ville, statut, étoiles, score, téléphone, email."""
    domaine = [("type", "=", "opportunity")]
    if ville:
        domaine.append(("partner_id.city", "ilike", ville.strip()))
    if statut:
        domaine.append(("tag_ids.name", "ilike", statut.strip()))
    if nom:
        domaine.append(("name", "ilike", nom.strip()))
    champs = ["name", "partner_id", "priority", "tag_ids"] + ([CHAMP_SCORE] if champ_score_existe() else [])
    leads = odoo()("crm.lead", "search_read", domaine, fields=champs, limit=int(limite or REGLAGES.get("limite_liste", 2000)),
                   order="priority desc, id desc")
    ids_p = sorted({lead["partner_id"][0] for lead in leads if lead["partner_id"]})
    partenaires = {p["id"]: p for p in odoo()("res.partner", "read", ids_p, fields=["ref", "city", "phone", "email"])} if ids_p else {}
    ids_t = sorted({i for lead in leads for i in lead["tag_ids"]})
    etiquettes = {t["id"]: t["name"] for t in odoo()("crm.tag", "read", ids_t, fields=["name"])} if ids_t else {}
    lignes = []
    for lead in leads:
        p = partenaires.get(lead["partner_id"][0], {}) if lead["partner_id"] else {}
        lignes.append({"uai": p.get("ref") or "", "etablissement": lead["partner_id"][1] if lead["partner_id"] else lead["name"],
                       "ville": p.get("city") or "", "statut": ", ".join(etiquettes[i] for i in lead["tag_ids"]),
                       "etoiles": int(lead["priority"] or 0), "score": lead.get(CHAMP_SCORE) or "",
                       "telephone": p.get("phone") or "", "email": p.get("email") or ""})
    return lignes


def _ajouter_contacts_et_opportunites(partenaires: list[dict]) -> None:
    """Pour chaque société trouvée : ajoute ses contacts et son opportunité (statut, score, étoiles)."""
    societes = {p["id"]: p for p in partenaires if p["is_company"]}
    if not societes:
        return
    ids = list(societes)
    for societe in societes.values():
        societe["contacts"], societe["opportunite"] = [], None

    champs_contact = ["name", "parent_id", "function", "email", "phone", "mobile"]
    for contact in odoo()("res.partner", "search_read", [("parent_id", "in", ids)], fields=champs_contact):
        societes[contact.pop("parent_id")[0]]["contacts"].append(contact)

    champs_lead = ["name", "partner_id", "priority", "tag_ids"] + ([CHAMP_SCORE] if champ_score_existe() else [])
    leads = odoo()("crm.lead", "search_read", [("partner_id", "in", ids), ("type", "=", "opportunity")],
                   fields=champs_lead)
    ids_etiquettes = sorted({i for lead in leads for i in lead["tag_ids"]})
    noms = {t["id"]: t["name"] for t in odoo()("crm.tag", "read", ids_etiquettes, fields=["name"])} \
        if ids_etiquettes else {}
    for lead in leads:
        societes[lead.pop("partner_id")[0]]["opportunite"] = {
            "nom": lead["name"], "etoiles": lead["priority"],
            "score": lead.get(CHAMP_SCORE), "statut": [noms[i] for i in lead["tag_ids"]]}


def champ_score_existe() -> bool:
    return bool(odoo()("ir.model.fields", "search_count", [("model", "=", "crm.lead"), ("name", "=", CHAMP_SCORE)]))


def niveau_etoiles() -> str:
    """Le niveau d'étoile donné à TOUT établissement (config a3.etoiles), vérifié dans Odoo."""
    niveau, niveaux = str(REGLAGES["etoiles"]), niveaux_priorite()
    if niveau not in niveaux:
        raise ValueError(f"a3.etoiles = {niveau} : ce niveau n'existe pas dans Odoo ({', '.join(niveaux)}).")
    return niveau


def niveaux_priorite() -> list[str]:
    """Valeurs possibles du champ « priorité » (étoiles) des opportunités, lues dans Odoo."""
    selection = odoo()("crm.lead", "fields_get", ["priority"], attributes=["selection"])["priority"]["selection"]
    return sorted(cle for cle, _ in selection)


# ---------------------------------------------------------------------------
# Comparaison avant écriture
# ---------------------------------------------------------------------------
def _texte_html(valeur) -> str:
    return " ".join(BeautifulSoup(valeur or "", "html.parser").get_text(" ").split())


def _en_html(lignes: list[str]) -> str:
    return "<p>" + "<br>".join(html.escape(ligne) for ligne in lignes) + "</p>"


def _differences(actuel: dict, voulu: dict) -> dict:
    """Champs de 'voulu' dont la valeur diffère de celle déjà enregistrée."""
    differences = {}
    for champ, valeur in voulu.items():
        present = actuel.get(champ)
        if champ in CHAMPS_M2O and isinstance(present, list):
            present = present[0]
        if champ in CHAMPS_HTML:
            identique = _texte_html(present) == _texte_html(valeur)
        elif isinstance(valeur, float):
            identique = math.isclose(float(present or 0), valeur, abs_tol=1e-9)
        else:
            identique = (present or False) == (valeur or False)
        if not identique:
            differences[champ] = valeur
    return differences


# ---------------------------------------------------------------------------
# Enregistrement
# ---------------------------------------------------------------------------
class _Enregistreur:
    def __init__(self, simulation: bool):
        self.simulation = simulation
        self.lignes: list[dict] = []
        self._ids_par_nom: dict[tuple[str, str], int | None] = {}
        self.ids_societes: dict[str, int | None] = {}

    def noter(self, uai, objet, nom, action, detail=""):
        self.lignes.append(dict(zip(COLONNES, (uai, objet, nom, action, detail))))

    def _id_par_nom(self, modele: str, nom: str, uai: str) -> int | None:
        """Id d'une étiquette (type d'établissement, statut) ; créée si absente."""
        cle = (modele, nom)
        if cle not in self._ids_par_nom:
            ids = odoo()(modele, "search", [("name", "=", nom)], limit=1)
            if ids:
                self._ids_par_nom[cle] = ids[0]
            else:
                self._ids_par_nom[cle] = None if self.simulation else odoo()(modele, "create", {"name": nom})
                self.noter(uai, "étiquette", nom, "créé", modele)
        return self._ids_par_nom[cle]

    def appliquer(self, modele, objet, uai, nom, existant: dict | None, voulu: dict,
                  m2m: dict[str, list[int | None]]) -> int | None:
        """Crée l'enregistrement s'il n'existe pas, sinon n'écrit que ce qui change.
        Une valeur None (inconnue) n'est jamais envoyée : elle n'efface rien dans Odoo."""
        voulu = {champ: valeur for champ, valeur in voulu.items() if valeur is not None}
        m2m = {champ: [i for i in ids if i] for champ, ids in m2m.items()}
        if existant is None:
            valeurs = voulu | {champ: [(6, 0, ids)] for champ, ids in m2m.items()}
            nouvel_id = None if self.simulation else odoo()(modele, "create", valeurs)
            self.noter(uai, objet, nom, "créé")
            return nouvel_id

        differences = _differences(existant, voulu)
        for champ, ids in m2m.items():
            manquants = sorted(set(ids) - set(existant.get(champ) or []))
            if manquants:
                differences[champ] = [(4, i) for i in manquants]
        if differences:
            if not self.simulation:
                odoo()(modele, "write", [existant["id"]], differences)
            self.noter(uai, objet, nom, "mis à jour", ", ".join(differences))
        else:
            self.noter(uai, objet, nom, "inchangé")
        return existant["id"]


def _lire(modele, domaine, champs) -> list[dict]:
    return odoo()(modele, "search_read", domaine, fields=champs) if domaine else []


def _preparer_champ_score(e: _Enregistreur) -> bool:
    """Crée dans Odoo le champ « Score NetEthic » des opportunités s'il n'existe pas."""
    if champ_score_existe():
        return True
    if not e.simulation:
        id_modele = odoo()("ir.model", "search", [("model", "=", "crm.lead")])[0]
        odoo()("ir.model.fields", "create", {
            "name": CHAMP_SCORE, "field_description": REGLAGES["libelle_champ_score"],
            "model_id": id_modele, "ttype": "float", "state": "manual"})
    e.noter("", "champ Odoo", CHAMP_SCORE, "créé", "crm.lead")
    return not e.simulation


def _preparer_champs_partenaire(e: _Enregistreur) -> set[str]:
    """Crée sur res.partner les champs « x_netethic_* » qui manquent (comme le score des opportunités) et renvoie ceux qu'on peut lire et écrire. En simulation : noté, non créé."""
    existants = set(odoo()("res.partner", "fields_get", attributes=["type"]))
    manquants = [nom for nom in CHAMPS_PERSONNALISES if nom not in existants]
    if manquants and not e.simulation:
        id_modele = odoo()("ir.model", "search", [("model", "=", "res.partner")])[0]
        for nom in manquants:
            odoo()("ir.model.fields", "create", {"name": nom, "field_description": CHAMPS_PERSONNALISES[nom], "model_id": id_modele, "ttype": "char", "state": "manual"})
    for nom in manquants:
        e.noter("", "champ Odoo", nom, "créé", "res.partner")
    return existants & set(CHAMPS_PERSONNALISES) if e.simulation else existants & set(CHAMPS_PERSONNALISES) | set(manquants)


def _note(lignes: list[str]) -> str | None:
    lignes = [ligne for ligne in lignes if ligne]
    return f"<h3>{TITRE_NOTE}</h3><p>" + "<br>".join(html.escape(ligne) for ligne in lignes) + "</p>" if lignes else None


def _fusionner_note(existant: str | None, bloc: str | None) -> str | None:
    """La note NetEthic remplace l'ancienne note NetEthic ; tout ce qui a été écrit à la main avant elle est conservé."""
    if bloc is None:
        return None
    texte = existant or ""
    marque = MARQUE_NOTE.search(texte)
    if marque:
        return texte[:marque.start()] + bloc
    return ("" if NOTE_ANCIENNE.fullmatch(texte) else texte) + bloc


def _bloc_societe(fiche: FicheEtablissement) -> str | None:
    lignes: list[str] = []
    if fiche.reseaux:
        lignes += ["Réseaux sociaux :"] + [f"  {NOMS_RESEAUX[r]} : {fiche.reseaux[r]}" for r in NOMS_RESEAUX if r in fiche.reseaux]
    if fiche.adresses_fonction:
        lignes += ["Adresses de fonction :"] + [f"  {a.fonction or 'Établissement'} : {a.adresse}" + (" (partagée)" if a.partagee else "") + (f" — {a.source}" if a.source else "") for a in fiche.adresses_fonction]
    if fiche.telephones:
        lignes += ["Numéros de l'établissement :"] + [f"  {t.libelle or 'Numéro'} : {t.numero}" + (f" — {t.source}" if t.source else "") for t in fiche.telephones]
    return _note(lignes)


def _champs_societe(fiche: FicheEtablissement, dispo: set[str]) -> dict:
    valeurs: dict = {"website": fiche.site_web, "phone": fiche.telephone_officiel, "email": fiche.email_officiel, "street": fiche.adresse, "zip": fiche.code_postal}
    for reseau, adresse in fiche.reseaux.items():
        valeurs[f"x_netethic_{reseau}"] = adresse
    for a in fiche.adresses_fonction:
        champ = FONCTION_VERS_CHAMP.get(a.fonction)
        if champ and champ not in valeurs:
            valeurs[champ] = a.adresse                                    # la première adresse de chaque fonction ; toutes figurent dans la note
    return {champ: valeur for champ, valeur in valeurs.items() if valeur and (champ in STANDARD_SOCIETE or champ in dispo)}


def _commentaire_contact(contact, existant: str | None, etablissement: str | None = None) -> str | None:
    lignes: list[str] = []
    if contact.source:
        lignes.append(f"Source : {contact.source}" + (f" (page du {contact.date_source})" if contact.date_source else ""))
    if contact.categorie:
        lignes.append(f"Catégorie : {contact.categorie}")
    if contact.moyen_de_joindre:
        lignes.append(f"Comment la joindre : {contact.moyen_de_joindre}")
    if contact.emails_autres:
        lignes.append("Autres emails publiés : " + ", ".join(contact.emails_autres))
    if contact.telephones_autres:
        lignes.append("Autres téléphones publiés : " + ", ".join(contact.telephones_autres))
    if contact.adresses_fonction:
        lignes.append("Adresses de sa fonction : " + ", ".join(contact.adresses_fonction))
    if contact.linkedin:
        lignes.append(f"LinkedIn : {contact.linkedin}")
    if not lignes:
        return None
    if lignes == [f"Source : {contact.source}"]:                            # fiche à l'ancienne (la source seule) : comportement inchangé
        return _en_html(lignes)
    if etablissement:
        lignes.insert(0, etablissement)                                     # chaque personne dit à quel établissement elle appartient
    return _fusionner_note(existant, _note(lignes))


def _ligne_personne(c) -> str:
    """Une personne dans l'opportunité : son nom, sa fonction et ce qu'on a de publié. Ce qui manque n'est pas écrit."""
    coordonnees = []
    if c.email:
        coordonnees.append(f"email {c.email}")
    if c.telephone_fixe:
        coordonnees.append(f"tél {c.telephone_fixe}")
    if c.mobile:
        coordonnees.append(f"mobile {c.mobile}")
    if c.linkedin:
        coordonnees.append(f"LinkedIn {c.linkedin}")
    if c.emails_autres:
        coordonnees.append("autres emails " + ", ".join(c.emails_autres))
    if c.telephones_autres:
        coordonnees.append("autres tél " + ", ".join(c.telephones_autres))
    if not coordonnees and c.adresses_fonction:
        coordonnees.append("adresse de sa fonction " + ", ".join(c.adresses_fonction))
    if not coordonnees and c.moyen_de_joindre:
        coordonnees.append(f"à joindre : {c.moyen_de_joindre}")
    return f"  - {c.nom_complet}, {c.fonction}" + (" : " + " ; ".join(coordonnees) if coordonnees else "")


def _bloc_opportunite(fiche: FicheEtablissement) -> list[str]:
    """Ce qu'A1b a trouvé sur l'établissement, affiché dans l'opportunité CRM. Seul ce qui existe est écrit ; sans rien trouvé, aucun bloc."""
    infos: list[str] = []
    if fiche.site_web:
        infos.append(f"Site : {fiche.site_web}")
    if fiche.reseaux:
        infos.append("Réseaux sociaux : " + " · ".join(f"{NOMS_RESEAUX[r]} {fiche.reseaux[r]}" for r in NOMS_RESEAUX if r in fiche.reseaux))
    if fiche.adresses_fonction:
        infos.append("Adresses de fonction : " + " · ".join(f"{a.fonction or 'Établissement'} : {a.adresse}" for a in fiche.adresses_fonction))
    if fiche.contacts:
        infos.append("Personnes trouvées :")
        infos += [_ligne_personne(c) for c in fiche.contacts]
    return (["", f"Établissement : {fiche.etablissement} ({fiche.uai}), {fiche.ville}"] + infos) if infos else []


def _traiter(fiches: list[FicheEtablissement], e: _Enregistreur) -> None:
    score_lisible = _preparer_champ_score(e)
    dispo = _preparer_champs_partenaire(e)
    champs_societe = list(dict.fromkeys(CHAMPS_SOCIETE + ["comment"] + STANDARD_SOCIETE + sorted(dispo)))
    champs_contact = list(dict.fromkeys(CHAMPS_CONTACT + sorted(dispo)))

    # Lectures groupées : une requête par type d'objet pour tout le lot
    uais = [f.uai for f in fiches]
    societes = {s["ref"]: s for s in _lire("res.partner", [("ref", "in", uais), ("is_company", "=", True)],
                                           champs_societe)}
    emails = sorted({c.email for f in fiches for c in f.contacts if c.email})
    par_email: dict[str, list[dict]] = {}
    for c in _lire("res.partner", emails and [("email", "in", emails)], champs_contact):
        par_email.setdefault(c["email"].lower(), []).append(c)                       # plusieurs contacts peuvent avoir le même email (la même personne dans deux établissements)
    ids_societes = [s["id"] for s in societes.values()]
    enfants = _lire("res.partner", ids_societes and [("parent_id", "in", ids_societes)], champs_contact)
    par_nom = {(c["parent_id"][0], normaliser_libelle(c["name"])): c for c in enfants}
    champs_lead = CHAMPS_LEAD + ([CHAMP_SCORE] if score_lisible else [])
    leads = {l["partner_id"][0]: l for l in _lire(
        "crm.lead", ids_societes and [("partner_id", "in", ids_societes), ("type", "=", "opportunity")], champs_lead)}
    pays = {p["code"]: p["id"] for p in _lire(
        "res.country", [("code", "in", sorted({f.code_pays for f in fiches}))], ["code"])}

    # Un seul niveau d'étoile pour tous (config a3.etoiles) : le classement se fait par le champ score, pas par les étoiles
    priorites = [niveau_etoiles()] * len(fiches)

    for fiche, priorite in zip(fiches, priorites):
        try:
            _traiter_fiche(fiche, priorite, e, societes, par_email, par_nom, leads, pays, dispo)
        except xmlrpc.client.Fault as erreur:
            e.noter(fiche.uai, "fiche", fiche.etablissement, "erreur", erreur.faultString.strip().splitlines()[-1])


def _contact_de_la_societe(candidats: list[dict] | None, id_societe: int | None) -> dict | None:
    """Parmi les contacts qui ont cet email : celui de CETTE société ; à défaut un contact sans société (saisi à la main). Jamais celui d'un AUTRE établissement : la même personne, dans deux
    établissements, est deux contacts, et chaque synchronisation ne touche que le sien."""
    def parent(c):
        p = c.get("parent_id")
        return p[0] if isinstance(p, (list, tuple)) else p
    for c in candidats or []:
        if id_societe and parent(c) == id_societe:
            return c
    return next((c for c in candidats or [] if not parent(c)), None)


PRECISIONS_TAG = {"Catholique": "Catholique", "Privé sous contrat": "Sous contrat", "Privé hors contrat": "Hors contrat"}     # en plus du tag « Privé » ou « Public »


def _traiter_fiche(fiche, priorite, e, societes, par_email, par_nom, leads, pays, dispo=frozenset()) -> None:
    # 1. Société (établissement) : identité, coordonnées officielles, réseaux, adresses de fonction, note complète
    existante = societes.get(fiche.uai)
    voulu_societe = {"name": fiche.etablissement, "is_company": True, "ref": fiche.uai, "city": fiche.ville, "country_id": pays.get(fiche.code_pays)} | _champs_societe(fiche, set(dispo))
    note = _bloc_societe(fiche)
    if note:
        voulu_societe["comment"] = _fusionner_note((existante or {}).get("comment"), note)
    id_societe = e.appliquer("res.partner", "société", fiche.uai, fiche.etablissement, existante, voulu=voulu_societe,
                             m2m={"category_id": [e._id_par_nom("res.partner.category", fiche.type, fiche.uai)]})
    e.ids_societes[fiche.uai] = id_societe

    # 2. Contacts (personnes cibles). Une valeur absente n'efface rien.
    for contact in fiche.contacts:
        existant = _contact_de_la_societe(par_email.get(contact.email), id_societe) if contact.email else None
        if existant is None and id_societe:
            existant = par_nom.get((id_societe, normaliser_libelle(contact.nom_complet)))
        supplements = {"x_netethic_linkedin": contact.linkedin, "x_netethic_categorie": contact.categorie, "x_netethic_moyen_contact": contact.moyen_de_joindre}
        voulu = {champ: valeur for champ, valeur in {
            "name": contact.nom_complet, "parent_id": id_societe, "type": "contact",
            "function": contact.fonction, "email": contact.email,
            "phone": contact.telephone_fixe, "mobile": contact.mobile,
            "comment": _commentaire_contact(contact, (existant or {}).get("comment"), f"Établissement : {fiche.etablissement} ({fiche.uai}), {fiche.ville}"),
        }.items() if valeur is not None} | {champ: valeur for champ, valeur in supplements.items() if valeur and champ in dispo}
        id_contact = e.appliquer("res.partner", "contact", fiche.uai, contact.nom_complet, existant, voulu, {})
        if existant is None:   # évite un doublon si la même personne revient plus loin dans le lot
            memoire = {"id": id_contact, **voulu}
            if contact.email:
                par_email.setdefault(contact.email, []).append(memoire)
            if id_societe:
                par_nom[(id_societe, normaliser_libelle(contact.nom_complet))] = memoire

    # 3. Opportunité (une par établissement)
    statut = STATUTS[fiche.statut]
    description = [f"Statut : {statut['libelle']}", f"Score : {fiche.score:.3f}", f"Type : {fiche.type}"] + ([f"Secteur : {fiche.secteur}"] if fiche.secteur else []) \
        + ([f"Nature : {fiche.nature}"] if fiche.nature and fiche.nature != fiche.secteur else []) + ["", "Justification :", *fiche.justification.split("\n")] + [f"Source : {s}" for s in fiche.sources] + _bloc_opportunite(fiche)
    e.appliquer(
        "crm.lead", "opportunité", fiche.uai, fiche.etablissement, leads.get(id_societe),
        voulu={"name": f"{fiche.etablissement} – {fiche.ville}", "type": "opportunity",
               "partner_id": id_societe, "priority": priorite, CHAMP_SCORE: fiche.score,
               "description": _en_html(description)},
        m2m={"tag_ids": [e._id_par_nom("crm.tag", nom, fiche.uai) for nom in (statut["libelle"], fiche.type, fiche.secteur, PRECISIONS_TAG.get(fiche.nature or "")) if nom]})     # statut, type (Lycée…), secteur (Privé, Public) et précision (Catholique, Sous contrat…) : jamais retirés


ETIQUETTES_NOTE = ("Statut", "Objet", "Destinataire", "Email", "Date", "Faits", "Journaux", "Article", "Résumé", "Contact", "Fonction", "Téléphone", "Adresse", "Source", "Lu le")


def html_note(titre: str, lignes: list[str]) -> str:
    """Le titre, puis des paragraphes : une ligne vide sépare deux paragraphes, « --- » trace un trait, « Objet : ... » met l'étiquette en gras. Tout le texte est protégé (aucune balise venue des données)."""
    esc = lambda t: html.escape(str(t), quote=False)
    parties, bloc = [f"<h3>{esc(titre)}</h3>"], []

    def vider():
        if bloc:
            parties.append("<p>" + "<br>".join(bloc) + "</p>")
            bloc.clear()
    for ligne in lignes:
        ligne = str(ligne).rstrip()
        if ligne.strip() == "---":
            vider()
            parties.append("<hr>")
        elif not ligne.strip():
            vider()
        else:
            etiquette, sep, reste = ligne.partition(" : ")
            bloc.append(f"<b>{esc(etiquette)} :</b> {esc(reste)}" if sep and etiquette in ETIQUETTES_NOTE else esc(ligne))
    vider()
    return "".join(parties)


def deposer_note_opportunite(uai: str, titre: str, lignes: list[str]) -> int:
    """Poste une note interne dans l'opportunité CRM de l'établissement (le fil de l'opportunité garde l'historique). L'établissement doit déjà être dans Odoo : cette fonction ne crée rien d'autre que la note."""
    o = odoo()
    societe = o("res.partner", "search", [("ref", "=", uai), ("is_company", "=", True)], limit=1)
    if not societe:
        raise ValueError(f"{uai} n'est pas encore dans Odoo : synchronisez-le d'abord (python -m outils.synchro_odoo --uai {uai} --ecrire)")
    opportunite = o("crm.lead", "search", [("partner_id", "=", societe[0]), ("type", "=", "opportunity")], limit=1)
    if not opportunite:
        raise ValueError(f"{uai} n'a pas d'opportunité dans Odoo")
    note = o("ir.model.data", "search_read", [("module", "=", "mail"), ("name", "=", "mt_note")], fields=["res_id"], limit=1)
    if not note:
        raise ValueError("Odoo : le type de message « Note interne » est introuvable")
    # message_post traite un texte reçu par RPC comme du TEXTE : les balises s'affichaient telles quelles. On crée donc le message avec un corps HTML (champ Html), comme une note interne : aucun email n'est envoyé.
    return o("mail.message", "create", {"model": "crm.lead", "res_id": opportunite[0], "body": html_note(titre, lignes), "message_type": "comment", "subtype_id": note[0]["res_id"]})


def enregistrer_lot(fiches: list[dict], simulation: bool | None = None) -> pd.DataFrame:
    """Vérifie chaque fiche (contrat), garde les statuts à enregistrer, puis écrit dans Odoo.
    Renvoie une ligne par action (créé / mis à jour / inchangé / ignorée / refusée / erreur)."""
    simulation = CONFIG["agent"]["mode_simulation"] if simulation is None else simulation
    e = _Enregistreur(simulation)
    a_traiter: dict[str, FicheEtablissement] = {}       # une seule fiche par UAI (la dernière gagne)
    for brute in fiches:
        try:
            fiche = FicheEtablissement.model_validate(brute)
        except ValidationError as erreur:
            champs = sorted({str(detail["loc"][0]) if detail["loc"] else "fiche" for detail in erreur.errors()})
            e.noter(str(brute.get("uai", "")), "fiche", brute.get("etablissement", ""), "refusée",
                    f"champs invalides : {', '.join(champs)}")
            continue
        if fiche.statut not in REGLAGES["statuts_a_enregistrer"]:
            e.noter(fiche.uai, "fiche", fiche.etablissement, "ignorée", f"statut {fiche.statut}")
            continue
        a_traiter[fiche.uai] = fiche
    if a_traiter:
        _traiter(list(a_traiter.values()), e)
    resultats = pd.DataFrame(e.lignes, columns=COLONNES)
    resultats.attrs["simulation"] = simulation
    resultats.attrs["ids_societes"] = dict(e.ids_societes)              # uai -> id de la société dans Odoo (None en simulation ou si la société vient d'être créée en simulation)
    return resultats


def resumer(resultats: pd.DataFrame) -> str:
    """Résumé court (pour l'agent et pour l'écran) : nombre d'actions par type d'objet."""
    if resultats.empty:
        return "Aucune fiche à traiter."
    mode = "SIMULATION (rien n'a été écrit)" if resultats.attrs.get("simulation") else "RÉEL"
    tableau = pd.crosstab(resultats["objet"], resultats["action"])
    return f"Mode : {mode}\n{tableau.to_string()}"
