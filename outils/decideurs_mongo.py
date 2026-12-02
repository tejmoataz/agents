"""A1b -> MongoDB : les décideurs VÉRIFIÉS entrent automatiquement dans la base, les autres attendent dans une liste « à vérifier ». Rien n'est inventé : chaque information vient d'une page réelle, avec sa source.

Une personne est VÉRIFIÉE (collection `decideurs`) si les trois conditions sont vraies :
  1. son nom et sa fonction sont écrits sur une page que le programme a RELUE lui-même (page_relue = oui) ;
  2. la source n'est pas datée d'avant l'année précédente (en 2026 : pas 2024 ni avant) ;
  3. ce n'est pas un cas suspect : même nom dans des départements différents ; plus de 3 « Direction » dans un collège ou lycée, ou plus de 5 CPE ; source de presse, d'encyclopédie, de réseau social ou de
     moteur de recherche.
Sinon elle va dans `decideurs_a_verifier`, avec la raison. Les informations de l'établissement (numéros nouveaux avec libellé, réseaux officiels) vont dans `etablissements_complements`. `a1b_suivi` garde, par établissement, la date et le résultat du dernier passage de l'agent. `fiches_etablissements` (outils/fiches.py) rassemble tout, par établissement, dans une fiche prête pour A3 et Odoo. `messages_a4` (outils/messages.py) garde les BROUILLONS de messages d'A4, avec toutes leurs versions : rien n'est jamais envoyé. `accroches_etablissements` (outils/accroches.py) garde ce que le site de chaque
établissement dit de son engagement contre le harcèlement (avec la page et la phrase), pour personnaliser les messages.
La collection des établissements n'est JAMAIS modifiée (elle est seulement lue par --rafraichir-contacts et par l'agent, pour l'email et le téléphone officiels).

Chaque fiche porte un bloc `joignable` : comment joindre la personne, du plus direct au moins direct : son email ou téléphone PUBLIÉ par l'établissement ; l'adresse de sa fonction (vie-scolaire@, direction@) ;
la boîte du chef d'établissement (ce.UAI@) ; l'email officiel de l'établissement ; son téléphone. Rien n'est deviné : tout vient d'une page ou de la base officielle.

Mise à jour sans doublon : une personne = un enregistrement (établissement + nom + prénom + catégorie). Un changement de contact est gardé dans son historique. Une personne qui n'est plus trouvée deux fois de
suite, alors que le site a bien été lu, passe en « ancienne » : elle n'est jamais supprimée. Une personne VALIDÉE OU CORRIGÉE À LA MAIN est verrouillée : un passage automatique n'écrase rien.

    python -m outils.decideurs_mongo --charger                      SIMULATION : totaux seulement, rien n'est écrit
    python -m outils.decideurs_mongo --charger --ecrire             écrit (sauvegarde et journal d'abord)
    python -m outils.decideurs_mongo --annuler LOT --confirmer      remet la base comme avant ce lot
    python -m outils.decideurs_mongo --exporter-a-verifier          Excel simple des personnes à vérifier (décision : valider ou refuser ; vous pouvez corriger les cellules)
    python -m outils.decideurs_mongo --importer-decisions FICHIER [--ecrire]
    python -m outils.decideurs_mongo --rafraichir-contacts          SIMULATION : recalcule le bloc « joignable » de chaque personne (lit les établissements, sans réseau)
    python -m outils.decideurs_mongo --rafraichir-contacts --ecrire écrit (journal d'abord, annulable)
    python -m outils.decideurs_mongo --etat-base                    ce que contient la base"""
from __future__ import annotations

import argparse
import json
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import pandas as pd
from openpyxl import Workbook, load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from config import RACINE
from outils import decideurs, referentiel

DECIDEURS, A_VERIFIER, COMPLEMENTS, SUIVI, FICHES, MESSAGES, ACCROCHES = "decideurs", "decideurs_a_verifier", "etablissements_complements", "a1b_suivi", "fiches_etablissements", "messages_a4", "accroches_etablissements"
COLLECTIONS = (DECIDEURS, A_VERIFIER, COMPLEMENTS, SUIVI, FICHES, MESSAGES, ACCROCHES)
ANCIEN_APRES = 2                      # passages successifs sans retrouver la personne (site lu) avant de la passer en « ancienne »
HISTORIQUE_MAX = 20
SEUIL_DIRECTION, SEUIL_CPE = 3, 5
OFFICIEL = re.compile(r"(?:^|\.)(?:gouv\.fr|education\.fr|ac-[a-z\-]+\.fr|univ-[a-z0-9\-]+\.fr|u-[a-z0-9\-]+\.fr)$")
DOUTEUSE = re.compile(r"wikipedia|wikimedia|linkedin|facebook|instagram|twitter|youtube|tiktok|google|bing|ouest-france|francebleu|franceinfo|francetvinfo|^ici\.fr|leparisien|lemonde|lefigaro|liberation|lexpress|"
                      r"sudouest|ladepeche|midilibre|lamontagne|lavoixdunord|^dna\.fr|republicain|estrepublicain|nouvellerepublique|lepopulaire|leprogres|ledauphine|letelegramme|actu\.fr|20minutes|bfmtv|"
                      r"radio|journal|presse|gazette|info\b|infos\b|imazpress|vosgesinfo")
LINKEDIN = re.compile(r"^https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/[\w\-%]+/?$", re.I)
FEUILLE = "À vérifier"
DECISION = "Décision (valider / refuser)"
ENTETES = ["Clé", "UAI", "Établissement", "Ville", "Département", "Catégorie", "Civilité", "Nom", "Prénom", "Fonction (écrite)", "Email", "Téléphone", "LinkedIn", "Page source", "Date de lecture",
           "Raison(s) de vérifier", DECISION, "Remarque"]


def _n(texte) -> str:
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFD", str(texte or "").lower()).encode("ascii", "ignore").decode())


def _domaine(url: str) -> str:
    hote = urlparse(str(url or "").strip()).netloc.lower().removeprefix("www.")
    return ".".join(hote.split(".")[-2:]) if hote else ""


def cle_personne(uai: str, p: dict) -> str:
    return f"{uai}|{_n(p['nom'])}|{_n(p.get('prenom'))}|{p['fonction']}"


# ---------------------------------------------------------------------------
# Qui est vérifié ?
# ---------------------------------------------------------------------------
def raisons_suspectes(resultats: dict[str, dict], contexte: list[tuple[str, str, str]] | None = None) -> dict[tuple[str, int], list[str]]:
    """{(uai, position de la personne) : raisons} des cas à regarder de plus près. `contexte` = [(uai, département, « nom|prénom »)] des personnes DÉJÀ en base dans d'autres établissements : elles servent
    à repérer un homonyme dans un autre département, sans jamais être signalées elles-mêmes."""
    raisons: dict[tuple[str, int], list[str]] = defaultdict(list)
    par_nom: dict[str, list[tuple[str, str, int]]] = defaultdict(list)
    for uai, r in resultats.items():
        for i, p in enumerate(r["personnes"]):
            cle = f"{_n(p['nom'])}|{_n(p.get('prenom'))}"
            if len(cle) > 3:
                par_nom[cle].append((uai, str(r.get("departement", "")), i))
        secondaire = r.get("type") not in decideurs.SUPERIEUR
        directions = [i for i, p in enumerate(r["personnes"]) if p["fonction"] == "Direction"]
        if secondaire and len(directions) > SEUIL_DIRECTION:
            for i in directions:
                raisons[(uai, i)].append(f"plus de {SEUIL_DIRECTION} « Direction » dans l'établissement")
        cpe = [i for i, p in enumerate(r["personnes"]) if p["fonction"] == "CPE"]
        if len(cpe) > SEUIL_CPE:
            for i in cpe:
                raisons[(uai, i)].append(f"plus de {SEUIL_CPE} CPE dans l'établissement")
        for i, p in enumerate(r["personnes"]):
            adresse = str((p.get("sources") or [p.get("source") or ""])[0])
            domaine = _domaine(adresse)
            hebergement = re.match(r"(?:sites|docs|drive|forms)\.google\.", urlparse(adresse).netloc.lower())     # un Google Site d'école n'est pas un moteur de recherche
            if p.get("origine") == "recherche web" and domaine and domaine != _domaine(r.get("site", "")) and not OFFICIEL.search(domaine) and DOUTEUSE.search(domaine) and not hebergement:
                raisons[(uai, i)].append(f"source de presse, d'encyclopédie, de réseau social ou de moteur de recherche ({domaine})")
    deja: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for uai, departement, cle in contexte or []:
        if uai not in resultats:
            deja[cle].append((uai, str(departement)))
    for cle, entrees in par_nom.items():
        tous = [(u, d) for u, d, _ in entrees] + deja.get(cle, [])
        if len({u for u, _ in tous}) > 1 and len({d for _, d in tous}) > 1:
            for uai, _, i in entrees:
                raisons[(uai, i)].append("même nom dans des départements différents")
    return raisons


def raisons_de_verifier(p: dict, suspects: list[str]) -> list[str]:
    """Vide = la personne est VÉRIFIÉE. Sinon, pourquoi elle attend."""
    raisons = []
    if p.get("page_relue") != "oui":
        raisons.append("page non relue par le programme")
    annee = decideurs.annee_source(p.get("date_source"), (p.get("sources") or [p.get("source") or ""])[0])
    if decideurs.source_ancienne(annee):
        raisons.append(f"source datée de {annee}")
    return raisons + list(dict.fromkeys(suspects))


# ---------------------------------------------------------------------------
# Les enregistrements
# ---------------------------------------------------------------------------
def doc_personne(uai: str, p: dict, r: dict, date_lecture: str) -> dict:
    emails = [{"adresse": e["adresse"], "type": e.get("type", ""), "source": e.get("source", ""), "date": e.get("date") or date_lecture} for e in p.get("emails") or []]
    telephones = [{"numero": t["numero"], "type": t.get("type", ""), "source": t.get("source", ""), "date": t.get("date") or date_lecture} for t in p.get("telephones") or []]
    linkedin = {"adresse": p["linkedin"], "source": p.get("linkedin_source") or p.get("source", ""), "date": p.get("linkedin_date") or date_lecture} if p.get("linkedin") else None
    sources = [{"url": u, "date_lecture": date_lecture, "date_page": p.get("date_source") or ""} for u in dict.fromkeys(p.get("sources") or [p.get("source")]) if u]
    return {"cle": cle_personne(uai, p), "uai": uai,
            "etablissement": {"nom": r.get("nom", ""), "ville": r.get("ville", ""), "departement": str(r.get("departement", "")), "type": r.get("type", ""), "site": r.get("site", "")},
            "civilite": p.get("civilite") or "", "nom": p["nom"], "prenom": p.get("prenom") or "", "categorie": p["fonction"], "fonction_ecrite": p.get("fonction_ecrite") or "",
            "emails": emails, "telephones": telephones, "linkedin": linkedin, "sources": sources, "origine": p.get("origine", "site officiel"), "page_relue": p.get("page_relue", ""),
            "date_page": p.get("date_source") or ""}


def _valeurs(doc: dict) -> dict:
    """Ce qui compte pour savoir si une personne a CHANGÉ (les dates de lecture, qui changent à chaque passage, n'en font pas partie)."""
    return {"civilite": doc.get("civilite", ""), "fonction_ecrite": doc.get("fonction_ecrite", ""), "emails": sorted(e["adresse"] for e in doc.get("emails") or []),
            "telephones": sorted(t["numero"] for t in doc.get("telephones") or []), "linkedin": (doc.get("linkedin") or {}).get("adresse", ""), "etablissement": doc.get("etablissement") or {}}


def fusionner_verifiee(existant: dict | None, nouveau: dict, aujourdhui: str) -> tuple[dict, str]:
    """(enregistrement à écrire, « nouvelle » / « mise_a_jour » / « inchangee »)."""
    if existant is None:
        return {**nouveau, "statut": "actif", "verrou_humain": False, "premier_passage": aujourdhui, "dernier_passage": aujourdhui, "verifie_le": aujourdhui, "passages_sans_trouver": 0,
                "historique": []}, "nouvelle"
    resultat = dict(existant)
    if existant.get("verrou_humain"):                                             # validé ou corrigé à la main : le passage automatique n'écrase rien
        resultat.update({"dernier_passage": aujourdhui, "passages_sans_trouver": 0})
        if "joignable" in nouveau:                                                   # donnée dérivée de la base officielle : elle suit, sans toucher à ce qu'une personne a validé
            resultat["joignable"] = nouveau["joignable"]
        return resultat, "inchangee"
    avant, apres = _valeurs(existant), _valeurs(nouveau)
    historique = list(existant.get("historique") or [])
    changements = {k: {"avant": avant[k], "apres": apres[k]} for k in apres if avant.get(k) != apres[k]}
    if existant.get("statut") == "ancien":
        historique.append({"date": aujourdhui, "evenement": "retrouvée"})
    if changements:
        historique.append({"date": aujourdhui, "changements": changements})
        resultat.update({k: nouveau[k] for k in ("etablissement", "civilite", "fonction_ecrite", "emails", "telephones", "linkedin")})
    resultat.update({"sources": nouveau["sources"], "date_page": nouveau["date_page"], "page_relue": nouveau["page_relue"], "statut": "actif", "dernier_passage": aujourdhui, "verifie_le": aujourdhui,
                     "passages_sans_trouver": 0, "historique": historique[-HISTORIQUE_MAX:]})
    if "joignable" in nouveau:
        resultat["joignable"] = nouveau["joignable"]
    return resultat, ("mise_a_jour" if (changements or existant.get("statut") == "ancien") else "inchangee")


def doc_complement(uai: str, r: dict, date_lecture: str) -> dict | None:
    telephones = [{"numero": t["numero"], "type": t.get("type", ""), "libelle": t.get("libelle", ""), "source": t.get("source", ""), "date": t.get("date") or date_lecture, "origine": t.get("origine", ""),
                   "page_relue": t.get("page_relue", "")} for t in r.get("telephones_etab") or [] if t.get("nouveau")]
    reseaux = dict(r.get("reseaux") or {})
    brut = r["emails_etab"] if "emails_etab" in r else decideurs.emails_etablissement([], r.get("personnes") or [], decideurs._hote(r.get("site", "")), "")   # ancien fichier d'état : seulement les boîtes partagées
    emails = [{"adresse": e["adresse"], "fonction": e.get("fonction", ""), "type": e.get("type", ""), "partagee": bool(e.get("partagee")), "source": e.get("source", ""),
               "date": e.get("date") or date_lecture, "nouveau": bool(e.get("nouveau", True))} for e in brut]
    if not telephones and not reseaux and not emails:
        return None
    return {"cle": uai, "uai": uai, "nom": r.get("nom", ""), "ville": r.get("ville", ""), "departement": str(r.get("departement", "")), "type": r.get("type", ""), "site": r.get("site", ""),
            "telephones": telephones, "emails": emails, "reseaux": reseaux, "derniere_lecture": date_lecture}


_CHEF = re.compile(r"^ce\.\d{7}[a-z]@", re.I)
_UAI_DANS_ADRESSE = re.compile(r"\d{7}[a-z]", re.I)


def est_generique(email: dict) -> bool:
    """Boîte d'un service, d'une section ou de l'établissement, et non d'une personne : typée « générique ou fonction » par A1b, OU portant le code UAI de l'établissement dans son nom (surveillant.0020050u@,
    ce.0020050u@) : une adresse nominative ne contient jamais ce code."""
    return email.get("type") == "générique ou fonction" or bool(_UAI_DANS_ADRESSE.search(str(email.get("adresse", "")).partition("@")[0]))
_DIRECTION = ("Direction", "Adjoint(e)", "RH (supérieur)")
_FONCTIONS_DE = {"Direction": ("Direction",), "Adjoint(e)": ("Direction",), "CPE": ("Vie scolaire",), "Vie scolaire / vie étudiante": ("Vie scolaire",),
                 "Référent harcèlement / égalité": ("Vie scolaire", "Direction"), "RH (supérieur)": ("Direction",)}


def joignable(doc: dict, etab: dict | None, emails_etab: list[dict] | None) -> dict:
    """Comment joindre cette personne, du plus direct au moins direct. `etab` = email, téléphone et site OFFICIELS de l'établissement (base) ; `emails_etab` = ses adresses de fonction lues sur son site."""
    etab = etab or {}
    emails_doc = doc.get("emails") or []
    emails = [e["adresse"] for e in emails_doc if not est_generique(e)]                                # nominatif : c'est SON adresse
    generiques = [e["adresse"] for e in emails_doc if est_generique(e)]                               # boîte d'un service ou d'une section, simplement publiée à côté de son nom
    telephones = [t["numero"] for t in doc.get("telephones") or []]
    linkedin = (doc.get("linkedin") or {}).get("adresse", "")
    email_etab, tel_etab = str(etab.get("email") or "").strip().lower(), str(etab.get("telephone") or "").strip()
    fonctions = _FONCTIONS_DE.get(doc.get("categorie", ""), ())
    adresses = [{"adresse": e["adresse"], "fonction": e.get("fonction", ""), "partagee": bool(e.get("partagee"))} for e in emails_etab or [] if e.get("fonction") in fonctions]
    chef = bool(_CHEF.match(email_etab))
    if emails:
        canal = "email personnel publié"
    elif telephones:
        canal = "téléphone personnel publié"
    elif generiques:
        canal = "adresse générique publiée à côté de son nom"
    elif adresses:
        canal = f"adresse de la fonction ({adresses[0]['fonction']})"
    elif chef and doc.get("categorie") in _DIRECTION:
        canal = "boîte du chef d'établissement"
    elif email_etab:
        canal = "email officiel de l'établissement"
    elif tel_etab:
        canal = "téléphone de l'établissement"
    else:
        canal = "aucun moyen de contact connu"
    return {"canal": canal, "personnel": {"emails": emails, "telephones": telephones, "linkedin": linkedin}, "adresses_generiques": generiques, "fonction": adresses,
            "etablissement": {"email": email_etab, "type_email": ("boîte du chef d'établissement (ce.UAI@)" if chef else "adresse de l'établissement") if email_etab else "", "telephone": tel_etab,
                              "site": str(etab.get("site") or "")}}


# ---------------------------------------------------------------------------
# Le plan (simulation) puis l'écriture
# ---------------------------------------------------------------------------
def planifier(resultats: dict[str, dict], existants: dict[str, dict[str, dict]], date_lecture: str, aujourdhui: str, contacts_etab: dict[str, dict] | None = None) -> dict:
    """Calcule ce qu'il faudrait écrire, sans rien écrire. ops = [(collection, cle, nouvel enregistrement ou None pour supprimer, ancien)]. `contacts_etab` = {uai : email, téléphone, site officiels} :
    s'il est donné, chaque personne reçoit son bloc `joignable`."""
    contexte = [(d["uai"], d["etablissement"].get("departement", ""), f"{_n(d['nom'])}|{_n(d.get('prenom'))}") for c in (DECIDEURS, A_VERIFIER) for d in existants[c].values()]
    suspects = raisons_suspectes(resultats, contexte)
    ops: list[tuple[str, str, dict | None, dict | None]] = []
    stats: Counter = Counter()
    pourquoi: Counter = Counter()
    trouvees: dict[str, set[str]] = defaultdict(set)
    comps = {uai: doc_complement(uai, r, date_lecture) for uai, r in resultats.items()}

    def emails_de(uai: str) -> list[dict]:
        return (comps.get(uai) or existants[COMPLEMENTS].get(uai) or {}).get("emails", [])

    for uai, r in resultats.items():
        for i, p in enumerate(r["personnes"]):
            stats["personnes_lues"] += 1
            cle = cle_personne(uai, p)
            trouvees[uai].add(cle)
            doc = doc_personne(uai, p, r, date_lecture)
            if contacts_etab is not None:
                doc["joignable"] = joignable(doc, contacts_etab.get(uai), emails_de(uai))
            raisons = raisons_de_verifier(p, suspects.get((uai, i), []))
            deja = existants[DECIDEURS].get(cle)
            attente = existants[A_VERIFIER].get(cle)
            if not raisons:
                nouveau, etat = fusionner_verifiee(deja, doc, aujourdhui)
                stats[{"nouvelle": "verifiees_nouvelles", "mise_a_jour": "verifiees_mises_a_jour", "inchangee": "verifiees_inchangees"}[etat]] += 1
                ops.append((DECIDEURS, cle, nouveau, deja))
                if attente:
                    ops.append((A_VERIFIER, cle, None, attente))
                    stats["sorties_de_a_verifier"] += 1
            elif deja:
                stats["deja_verifiees_non_reverifiees"] += 1                     # une personne vérifiée plus tôt n'est pas rétrogradée parce qu'une page est illisible aujourd'hui
            else:
                for raison in raisons:
                    pourquoi[re.sub(r" \(.*\)$", "", raison)] += 1
                if attente and attente.get("refuse"):
                    stats["refusees_ignorees"] += 1
                elif attente and _valeurs(attente) == _valeurs(doc) and attente.get("raisons") == raisons:
                    stats["a_verifier_inchangees"] += 1
                else:
                    ops.append((A_VERIFIER, cle, {**doc, "statut": "a_verifier", "raisons": raisons, "refuse": False, "premier_passage": (attente or {}).get("premier_passage", aujourdhui),
                                                  "dernier_passage": aujourdhui}, attente))
                    stats["a_verifier_nouvelles" if not attente else "a_verifier_mises_a_jour"] += 1
    par_uai: dict[str, list[dict]] = defaultdict(list)
    for doc in existants[DECIDEURS].values():
        par_uai[doc["uai"]].append(doc)
    for uai, r in resultats.items():
        if r.get("pages_lues", 0) <= 0:                                            # site illisible aujourd'hui : on ne peut rien conclure sur ceux qu'on ne retrouve pas
            continue
        for doc in par_uai.get(uai, []):
            if doc["cle"] in trouvees[uai]:
                continue
            if doc.get("origine") == "recherche web" and not str(r.get("recherche", "")).startswith("faite"):    # relecture du site seul : une personne trouvée par la recherche web n'a pas à y figurer
                continue
            nouveau = dict(doc)
            nouveau["passages_sans_trouver"] = int(doc.get("passages_sans_trouver", 0)) + 1
            if nouveau["passages_sans_trouver"] >= ANCIEN_APRES and not doc.get("verrou_humain") and doc.get("statut") != "ancien":
                nouveau["statut"] = "ancien"
                nouveau["historique"] = (list(doc.get("historique") or []) + [{"date": aujourdhui, "evenement": "plus trouvée sur le site"}])[-HISTORIQUE_MAX:]
                stats["devenues_anciennes"] += 1
            ops.append((DECIDEURS, doc["cle"], nouveau, doc))
            stats["non_retrouvees"] += 1
    for uai in resultats:
        comp = comps[uai]
        if comp is None:
            continue
        ancien = existants[COMPLEMENTS].get(uai)
        if ancien and {k: v for k, v in ancien.items() if k != "derniere_lecture"} == {k: v for k, v in comp.items() if k != "derniere_lecture"}:
            stats["complements_inchanges"] += 1
            continue
        ops.append((COMPLEMENTS, uai, comp, ancien))
        stats["complements_nouveaux" if ancien is None else "complements_mis_a_jour"] += 1
    return {"ops": ops, "stats": stats, "pourquoi": pourquoi, "nb_etablissements": len(resultats)}


def _dossier(dossier: Path | None) -> Path:
    cible = Path(dossier) if dossier else Path(RACINE) / "donnees" / "sauvegardes"
    base = (Path(RACINE) / "donnees").resolve()
    if cible.resolve() != base and base not in cible.resolve().parents:
        raise ValueError(f"Écriture refusée hors de donnees/ ({cible}) : ces fichiers contiennent des noms de personnes.")
    cible.mkdir(parents=True, exist_ok=True)
    return cible


def _lire_base(base) -> dict[str, dict[str, dict]]:
    return {c: {d["cle"]: d for d in base[c].find({}, {"_id": 0})} for c in COLLECTIONS}


def appliquer(base, ops: list, dossier: Path | None = None, lot: str | None = None, sauvegarde_complete: bool = True) -> str:
    """Sauvegarde TOUTES les collections concernées (sauf `sauvegarde_complete` faux : le journal, qui garde l'ancien état de chaque enregistrement touché, suffit alors à annuler), écrit, et garde le
    journal. Ne touche à aucune autre collection."""
    cible = _dossier(dossier)
    base_lot = lot or datetime.now().strftime("%Y%m%d_%H%M%S")
    lot, n = base_lot, 1
    while (cible / f"decideurs_{lot}_journal.json").exists():                    # deux lots dans la même seconde : le journal du premier n'est jamais écrasé
        n += 1
        lot = f"{base_lot}_{n}"
    if sauvegarde_complete:
        sauvegarde = {c: list(base[c].find({}, {"_id": 0})) for c in COLLECTIONS}
        (cible / f"decideurs_{lot}_sauvegarde.json").write_text(json.dumps(sauvegarde, ensure_ascii=False, default=str), encoding="utf-8")
    (cible / f"decideurs_{lot}_journal.json").write_text(json.dumps([{"collection": c, "cle": k, "avant": avant} for c, k, _, avant in ops], ensure_ascii=False, default=str), encoding="utf-8")
    for c in COLLECTIONS:
        base[c].create_index("cle", unique=True)
        base[c].create_index("uai")
    for collection, cle, nouveau, _ in ops:
        if nouveau is None:
            base[collection].delete_one({"cle": cle})
        else:
            base[collection].replace_one({"cle": cle}, nouveau, upsert=True)
    return lot


def annuler(lot: str, base=None, dossier: Path | None = None) -> dict:
    """Remet la base comme elle était avant ce lot (ce qui avait été créé est supprimé, ce qui avait été modifié est restauré). Le journal ne touche que les 3 collections."""
    journal = _dossier(dossier) / f"decideurs_{lot}_journal.json"
    if not journal.exists():
        raise ValueError(f"Journal introuvable pour le lot {lot} : {journal.name}")
    operations = json.loads(journal.read_text(encoding="utf-8"))
    base = base if base is not None else referentiel._base()
    restaures = supprimes = 0
    for op in reversed(operations):
        if op["collection"] not in COLLECTIONS:
            raise ValueError("Journal refusé : il mentionne une collection étrangère à A1b.")
        if op["avant"] is None:
            supprimes += base[op["collection"]].delete_one({"cle": op["cle"]}).deleted_count
        else:
            base[op["collection"]].replace_one({"cle": op["cle"]}, op["avant"], upsert=True)
            restaures += 1
    return {"restaures": restaures, "supprimes": supprimes}


def charger(fichier_etat: Path | None = None, base=None, ecrire: bool = False, dossier: Path | None = None, aujourdhui: str | None = None) -> dict:
    """Lit le fichier d'état de la campagne (aucune relecture, aucune dépense) et met la base à jour. SIMULATION tant que `ecrire` est faux."""
    fichier_etat = Path(fichier_etat) if fichier_etat else decideurs.ETAT
    if not fichier_etat.exists():
        raise ValueError(f"Fichier d'état introuvable : {fichier_etat} (il est écrit par python -m outils.decideurs --tous)")
    resultats = decideurs.lire_etat(fichier_etat)
    if not resultats:
        raise ValueError(f"Le fichier d'état est vide : {fichier_etat}")
    base = base if base is not None else referentiel._base()                      # la base n'est ouverte qu'une fois les fichiers vérifiés
    aujourdhui = aujourdhui or datetime.now().strftime("%Y-%m-%d")
    date_lecture = datetime.fromtimestamp(fichier_etat.stat().st_mtime).strftime("%Y-%m-%d")
    plan = planifier(resultats, _lire_base(base), date_lecture, aujourdhui)
    plan["simulation"], plan["lot"] = not ecrire, None
    if ecrire and plan["ops"]:
        plan["lot"] = appliquer(base, plan["ops"], dossier)
    return plan


def rafraichir_contacts(col=None, base=None, ecrire: bool = False, dossier: Path | None = None) -> dict:
    """Recalcule le bloc `joignable` de chaque personne déjà en base (vérifiées et à vérifier) d'après l'email et le téléphone OFFICIELS de son établissement et les adresses de fonction déjà lues. Aucun
    réseau, aucune dépense. Ne fait que LIRE la collection des établissements."""
    col = col if col is not None else referentiel.collection()
    base = base if base is not None else referentiel._base()
    existants = _lire_base(base)
    uais = sorted({d["uai"] for c in (DECIDEURS, A_VERIFIER) for d in existants[c].values()})
    etabs = {str(x["_id"]): x for x in col.find({"_id": {"$in": uais}}, {"email": 1, "telephone": 1, "site_web": 1})} if uais else {}
    ops: list[tuple[str, str, dict | None, dict | None]] = []
    stats: Counter = Counter()
    canaux: dict[str, Counter] = {DECIDEURS: Counter(), A_VERIFIER: Counter()}
    for collection in (DECIDEURS, A_VERIFIER):
        for doc in existants[collection].values():
            etab = etabs.get(doc["uai"])
            stats["etablissement_introuvable"] += int(etab is None)
            contact = {"email": (etab or {}).get("email"), "telephone": (etab or {}).get("telephone"), "site": (etab or {}).get("site_web")}
            nouveau = joignable(doc, contact, (existants[COMPLEMENTS].get(doc["uai"]) or {}).get("emails", []))
            canaux[collection][re.sub(r" \(.*\)$", "", nouveau["canal"])] += 1
            if nouveau != doc.get("joignable"):
                ops.append((collection, doc["cle"], {**doc, "joignable": nouveau}, doc))
                stats["mises_a_jour"] += 1
            else:
                stats["inchangees"] += 1
    resultat = {"ops": ops, "stats": stats, "canaux": canaux, "simulation": not ecrire, "lot": None}
    if ecrire and ops:
        resultat["lot"] = appliquer(base, ops, dossier, sauvegarde_complete=False)
    return resultat


def texte_contacts(r: dict) -> str:
    s = r["stats"]
    lignes = ["COMMENT JOINDRE LES DÉCIDEURS" + (" – SIMULATION : rien n'a été écrit (ajoutez --ecrire)" if r["simulation"] else f" – ÉCRIT (lot {r['lot'] or 'aucun : rien à changer'})") + " · totaux seulement, aucun nom",
              f"  Fiches : {s['mises_a_jour'] + s['inchangees']} · à mettre à jour : {s['mises_a_jour']} · déjà à jour : {s['inchangees']} · établissement introuvable dans la base : {s['etablissement_introuvable']}"]
    for collection, titre in ((DECIDEURS, "VÉRIFIÉES"), (A_VERIFIER, "À VÉRIFIER")):
        c = r["canaux"][collection]
        if c:
            lignes.append(f"  {titre} ({sum(c.values())}) — meilleur moyen de joindre chaque personne :")
            lignes += [f"     {n} × {canal}" for canal, n in c.most_common()]
    if r["lot"]:
        lignes.append(f"  Pour annuler : python -m outils.decideurs_mongo --annuler {r['lot']} --confirmer")
    return "\n".join(lignes)


def texte(plan: dict) -> str:
    s = plan["stats"]
    lignes = ["A1b → MONGODB" + (" – SIMULATION : rien n'a été écrit (ajoutez --ecrire pour écrire)" if plan["simulation"] else f" – ÉCRIT (lot {plan['lot'] or 'aucun : rien à changer'})") + " · totaux seulement, aucun nom",
              f"  Établissements lus : {plan['nb_etablissements']} · personnes lues : {s['personnes_lues']}",
              f"  VÉRIFIÉES (collection decideurs) : {s['verifiees_nouvelles']} nouvelles · {s['verifiees_mises_a_jour']} mises à jour · {s['verifiees_inchangees']} inchangées",
              f"  À VÉRIFIER (collection decideurs_a_verifier) : {s['a_verifier_nouvelles']} nouvelles · {s['a_verifier_mises_a_jour']} mises à jour · {s['a_verifier_inchangees']} inchangées"]
    lignes += [f"     {n} × {raison}" for raison, n in plan["pourquoi"].most_common()]
    if s["sorties_de_a_verifier"] or s["refusees_ignorees"] or s["deja_verifiees_non_reverifiees"]:
        lignes.append(f"  Devenues vérifiées : {s['sorties_de_a_verifier']} · déjà refusées par vous (ignorées) : {s['refusees_ignorees']} · déjà vérifiées, page illisible aujourd'hui (gardées) : {s['deja_verifiees_non_reverifiees']}")
    lignes.append(f"  Non retrouvées sur un site pourtant lu : {s['non_retrouvees']} · devenues « anciennes » (jamais supprimées) : {s['devenues_anciennes']}")
    lignes.append(f"  Informations d'établissement (numéros nouveaux, réseaux officiels) : {s['complements_nouveaux']} nouvelles · {s['complements_mis_a_jour']} mises à jour · {s['complements_inchanges']} inchangées")
    if not plan["simulation"] and plan["lot"]:
        lignes.append(f"  Pour annuler : python -m outils.decideurs_mongo --annuler {plan['lot']} --confirmer (sauvegarde complète dans donnees/sauvegardes)")
    return "\n".join(lignes)


# ---------------------------------------------------------------------------
# L'Excel simple « à vérifier » et vos décisions
# ---------------------------------------------------------------------------
def exporter_a_verifier(base=None, dossier: Path | None = None) -> tuple[Path, int]:
    """Excel simple des personnes à vérifier (hors celles que vous avez déjà refusées). Contient des noms : sous donnees/ uniquement."""
    base = base if base is not None else referentiel._base()
    cible = Path(dossier) if dossier else Path(RACINE) / "donnees" / "exports"
    if cible.resolve() != (Path(RACINE) / "donnees").resolve() and (Path(RACINE) / "donnees").resolve() not in cible.resolve().parents:
        raise ValueError(f"Écriture refusée hors de donnees/ ({cible}) : ce fichier contient des noms de personnes.")
    cible.mkdir(parents=True, exist_ok=True)
    docs = sorted((d for d in base[A_VERIFIER].find({"refuse": {"$ne": True}}, {"_id": 0})), key=lambda d: (d["raisons"][0] if d.get("raisons") else "", d["uai"], d["nom"]))
    classeur = Workbook()
    f = classeur.active
    f.title = FEUILLE
    f.append(ENTETES)
    for d in docs:
        e = d["etablissement"]
        f.append([d["cle"], d["uai"], e.get("nom", ""), e.get("ville", ""), e.get("departement", ""), d["categorie"], d.get("civilite", ""), d["nom"], d.get("prenom", ""), d.get("fonction_ecrite", ""),
                  " ; ".join(x["adresse"] for x in d.get("emails") or []), " ; ".join(x["numero"] for x in d.get("telephones") or []), (d.get("linkedin") or {}).get("adresse", ""),
                  (d.get("sources") or [{}])[0].get("url", ""), (d.get("sources") or [{}])[0].get("date_lecture", ""), " ; ".join(d.get("raisons") or []), "", ""])
    for colonne, largeur in enumerate([8, 11, 34, 16, 12, 22, 9, 18, 16, 34, 38, 24, 40, 50, 14, 50, 22, 36], 1):
        f.column_dimensions[get_column_letter(colonne)].width = largeur
    f.column_dimensions["A"].hidden = True
    for cellule in f[get_column_letter(14)][1:]:
        if str(cellule.value).startswith("http"):
            cellule.hyperlink = cellule.value
    liste = DataValidation(type="list", formula1='"valider,refuser"', allow_blank=True)
    f.add_data_validation(liste)
    liste.add(f"Q2:Q{max(len(docs) + 1, 2)}")
    f.freeze_panes = "A2"
    base_nom = f"a1b_a_verifier_{datetime.now():%Y%m%d_%H%M%S}"
    chemin, n = cible / f"{base_nom}.xlsx", 1
    while chemin.exists():
        n += 1
        chemin = cible / f"{base_nom}_{n}.xlsx"
    classeur.save(chemin)
    return chemin, len(docs)


def importer_decisions(fichier: Path, base=None, ecrire: bool = False, dossier: Path | None = None, aujourdhui: str | None = None) -> dict:
    """Applique vos décisions : « valider » (avec les corrections que vous avez faites dans les cellules) ou « refuser ». Une personne validée est VERROUILLÉE : un passage automatique ne l'écrase plus."""
    fichier = Path(fichier)
    if not fichier.exists():
        raise ValueError(f"Fichier introuvable : {fichier}")
    try:
        lignes = pd.read_excel(fichier, sheet_name=FEUILLE).fillna("")
    except ValueError:
        raise ValueError(f"Ce fichier n'a pas de feuille « {FEUILLE} » : ce n'est pas l'Excel produit par --exporter-a-verifier.")
    manquantes = [c for c in ENTETES if c not in lignes.columns]
    if manquantes:
        raise ValueError("Colonnes absentes : " + ", ".join(manquantes))
    aujourdhui = aujourdhui or datetime.now().strftime("%Y-%m-%d")
    base = base if base is not None else referentiel._base()
    attente = {d["cle"]: d for d in base[A_VERIFIER].find({}, {"_id": 0})}
    verifiees = {d["cle"]: d for d in base[DECIDEURS].find({}, {"_id": 0})}
    ops: list[tuple[str, str, dict | None, dict | None]] = []
    bilan: Counter = Counter()
    refus: Counter = Counter()
    vus: set[str] = set()
    for _, ligne in lignes.iterrows():
        decision = str(ligne[DECISION]).strip().lower()
        if not decision:
            bilan["sans_decision"] += 1
            continue
        cle = str(ligne["Clé"]).strip()
        doc = attente.get(cle)
        if decision not in ("valider", "refuser"):
            refus[f"décision non reconnue (« {decision[:20]} »)"] += 1
        elif cle in vus:
            refus["ligne en double"] += 1
        elif doc is None:
            refus["personne introuvable dans la liste à vérifier"] += 1
        elif decision == "refuser":
            vus.add(cle)
            ops.append((A_VERIFIER, cle, {**doc, "refuse": True, "refuse_le": aujourdhui, "remarque": str(ligne["Remarque"]).strip()}, doc))
            bilan["refusees"] += 1
        else:
            vus.add(cle)
            try:
                nouveau = _personne_corrigee(doc, ligne, aujourdhui)
            except ValueError as erreur:
                refus[str(erreur)] += 1
                continue
            ops.append((DECIDEURS, nouveau["cle"], nouveau, verifiees.get(nouveau["cle"])))
            ops.append((A_VERIFIER, cle, None, doc))
            bilan["validees"] += 1
            bilan["dont_corrigees"] += int(bool(nouveau.get("corrigee_par_humain")))
    resultat = {"bilan": bilan, "refus": refus, "lot": None, "simulation": not ecrire, "lignes": len(lignes)}
    if ecrire and ops:
        resultat["lot"] = appliquer(base, ops, dossier)
    return resultat


def _personne_corrigee(doc: dict, ligne: pd.Series, aujourdhui: str) -> dict:
    """La personne validée, avec les corrections faites dans les cellules. Refuse (ValueError) ce qui n'est pas valide : le motif est compté."""
    nom, prenom, civilite = str(ligne["Nom"]).strip(), str(ligne["Prénom"]).strip(), str(ligne["Civilité"]).strip()
    fonction = str(ligne["Fonction (écrite)"]).strip()
    if not nom:
        raise ValueError("nom vide")
    superieur = doc["etablissement"].get("type") in decideurs.SUPERIEUR
    categorie = decideurs.classer_fonction(fonction, superieur)
    if not categorie:
        raise ValueError("fonction hors liste (ni direction, ni adjoint, ni CPE, ni vie scolaire, ni référent)")
    hote = decideurs._hote(doc["etablissement"].get("site", ""))
    source = (doc.get("sources") or [{}])[0].get("url", "")
    emails = []
    for brut in [x.strip() for x in str(ligne["Email"]).split(";") if x.strip()]:
        valide = decideurs.email_publie(brut, hote)
        if not valide:
            raise ValueError("email invalide")
        anciens = {e["adresse"]: e for e in doc.get("emails") or []}
        emails.append(anciens.get(valide[0]) or {"adresse": valide[0], "type": valide[1], "source": "saisie humaine", "date": aujourdhui})
    telephones = []
    for brut in [x.strip() for x in str(ligne["Téléphone"]).split(";") if x.strip()]:
        valide = decideurs.telephone_publie(brut)
        if not valide:
            raise ValueError("téléphone invalide")
        anciens = {t["numero"]: t for t in doc.get("telephones") or []}
        telephones.append(anciens.get(valide[0]) or {"numero": valide[0], "type": valide[1], "source": "saisie humaine", "date": aujourdhui})
    adresse = str(ligne["LinkedIn"]).strip().split("?")[0]
    if adresse and not LINKEDIN.match(adresse):
        raise ValueError("lien LinkedIn invalide (il doit être de la forme linkedin.com/in/…)")
    ancien_linkedin = doc.get("linkedin") or {}
    linkedin = ({"adresse": adresse.rstrip("/"), "source": ancien_linkedin.get("source") if ancien_linkedin.get("adresse", "").rstrip("/") == adresse.rstrip("/") else "saisie humaine",
                 "date": ancien_linkedin.get("date") if ancien_linkedin.get("adresse", "").rstrip("/") == adresse.rstrip("/") else aujourdhui} if adresse else None)
    nouveau = {k: v for k, v in doc.items() if k not in ("raisons", "refuse", "refuse_le", "remarque")}
    nouveau.update({"civilite": civilite, "nom": nom, "prenom": prenom, "categorie": categorie, "fonction_ecrite": fonction, "emails": emails, "telephones": telephones, "linkedin": linkedin,
                    "statut": "actif", "verrou_humain": True, "valide_par_humain": True, "verifie_le": aujourdhui, "dernier_passage": doc.get("dernier_passage", aujourdhui),
                    "passages_sans_trouver": 0, "historique": list(doc.get("historique") or []) + [{"date": aujourdhui, "evenement": "validée ou corrigée par une personne"}]})
    nouveau["cle"] = cle_personne(doc["uai"], {"nom": nom, "prenom": prenom, "fonction": categorie})
    nouveau["corrigee_par_humain"] = (nom, prenom, civilite, fonction) != (doc["nom"], doc.get("prenom", ""), doc.get("civilite", ""), doc.get("fonction_ecrite", "")) or _valeurs(nouveau) != _valeurs(doc)
    return nouveau


def texte_decisions(r: dict) -> str:
    b = r["bilan"]
    lignes = ["DÉCISIONS IMPORTÉES" + (" – SIMULATION : rien n'a été écrit (ajoutez --ecrire)" if r["simulation"] else f" – ÉCRIT (lot {r['lot'] or 'aucun'})") + " · totaux seulement, aucun nom",
              f"  Lignes lues : {r['lignes']} · sans décision : {b['sans_decision']} · validées : {b['validees']} (dont corrigées par vous : {b['dont_corrigees']}) · refusées : {b['refusees']}"]
    lignes += [f"  REFUS : {n} × {motif}" for motif, n in r["refus"].most_common()]
    if r["lot"]:
        lignes.append(f"  Pour annuler : python -m outils.decideurs_mongo --annuler {r['lot']} --confirmer")
    return "\n".join(lignes)


def etat_base(base=None) -> str:
    base = base if base is not None else referentiel._base()
    v = base[DECIDEURS]
    lignes = ["CONTENU DE LA BASE (totaux seulement)",
              f"  decideurs : {v.count_documents({})} (actifs {v.count_documents({'statut': 'actif'})} · anciens {v.count_documents({'statut': 'ancien'})} · validés ou corrigés par une personne {v.count_documents({'verrou_humain': True})})",
              f"  decideurs_a_verifier : {base[A_VERIFIER].count_documents({})} (dont refusés : {base[A_VERIFIER].count_documents({'refuse': True})})",
              f"  etablissements_complements : {base[COMPLEMENTS].count_documents({})}",
              f"  fiches_etablissements : {base[FICHES].count_documents({})} (à synchroniser avec Odoo : {base[FICHES].count_documents({'a_synchroniser': True})})",
              f"  messages_a4 : {base[MESSAGES].count_documents({})} brouillons (à valider {base[MESSAGES].count_documents({'statut': 'a_valider'})} · validés {base[MESSAGES].count_documents({'statut': 'valide'})} · refusés {base[MESSAGES].count_documents({'statut': 'refuse'})})",
              f"  accroches_etablissements : {base[ACCROCHES].count_documents({})} sites lus (avec une accroche {base[ACCROCHES].count_documents({'classe': {'$nin': [None, '']}})})",
              f"  a1b_suivi : {base[SUIVI].count_documents({})} (campagne initiale {base[SUIVI].count_documents({'statut': 'campagne'})} · trouvés {base[SUIVI].count_documents({'statut': 'trouve'})} · "
              f"à vérifier {base[SUIVI].count_documents({'statut': 'a_verifier'})} · rien trouvé {base[SUIVI].count_documents({'statut': 'rien'})})",
              f"  établissements avec au moins un décideur actif : {len(v.distinct('uai', {'statut': 'actif'}))}"]
    return "\n".join(lignes)


def main() -> None:
    parser = argparse.ArgumentParser(description="A1b → MongoDB : les décideurs vérifiés entrent automatiquement dans la base, les autres attendent dans une liste à vérifier.")
    parser.add_argument("--charger", action="store_true", help="met la base à jour depuis le fichier d'état de la campagne (SIMULATION sans --ecrire)")
    parser.add_argument("--ecrire", action="store_true", help="écrit vraiment (sauvegarde complète et journal d'abord)")
    parser.add_argument("--fichier-etat", default=None, help="fichier d'état à lire (défaut : donnees/a1b/etat_chauds.jsonl)")
    parser.add_argument("--annuler", metavar="LOT", help="remet la base comme avant ce lot (sauvegarde et journal dans donnees/sauvegardes)")
    parser.add_argument("--confirmer", action="store_true", help="confirme --annuler")
    parser.add_argument("--exporter-a-verifier", action="store_true", help="Excel simple des personnes à vérifier")
    parser.add_argument("--importer-decisions", metavar="FICHIER", help="applique vos décisions (valider / refuser, avec vos corrections)")
    parser.add_argument("--rafraichir-contacts", action="store_true", help="recalcule comment joindre chaque personne (SIMULATION sans --ecrire)")
    parser.add_argument("--etat-base", action="store_true", help="ce que contient la base")
    a = parser.parse_args()
    try:
        if a.annuler:
            if not a.confirmer:
                raise SystemExit(f"Pour annuler le lot {a.annuler}, relancez avec --annuler {a.annuler} --confirmer (tout est restauré depuis le journal).")
            print(f"Annulation du lot {a.annuler} : {annuler(a.annuler)}")
        elif a.charger:
            print(texte(charger(a.fichier_etat, ecrire=a.ecrire)))
        elif a.exporter_a_verifier:
            chemin, n = exporter_a_verifier()
            print(f"{n} personnes à vérifier → {chemin}\n  Ignoré par git (donnees/) : ne jamais le commiter, ni le partager.\n"
                  f"  Colonne « {DECISION} » : valider ou refuser. Vous pouvez corriger les cellules avant de valider. Puis : python -m outils.decideurs_mongo --importer-decisions <ce fichier> [--ecrire]")
        elif a.importer_decisions:
            print(texte_decisions(importer_decisions(Path(a.importer_decisions), ecrire=a.ecrire)))
        elif a.rafraichir_contacts:
            print(texte_contacts(rafraichir_contacts(ecrire=a.ecrire)))
        elif a.etat_base:
            print(etat_base())
        else:
            parser.error("choisissez --charger, --rafraichir-contacts, --annuler, --exporter-a-verifier, --importer-decisions ou --etat-base")
    except ValueError as erreur:
        raise SystemExit(f"Refusé : {erreur}")


if __name__ == "__main__":
    main()
