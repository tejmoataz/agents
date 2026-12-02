"""Fiche d'ÉTABLISSEMENT prête pour A3 et Odoo : tout ce que A1b a trouvé, rangé au même endroit, par établissement, dans la collection `fiches_etablissements` (une fiche = un établissement, clé = UAI).

UNE FICHE POUR CHAQUE ÉTABLISSEMENT CHAUD, même si A1b n'a trouvé aucune personne : il est enregistré dans Odoo avec ses coordonnées officielles, la justification et les sources d'A2 et son score
(qui est mis à jour dès qu'A2 le change). Les personnes s'ajoutent quand A1b les trouve et les vérifie. Une fiche existe aussi pour tout établissement sur lequel A1b a trouvé quelque chose.

Une fiche contient :
  etablissement       identité, site, email et téléphone officiels
  classification      statut (Chaud…), score, justification et sources d'A2 (les vraies : A3 les écrit dans l'opportunité)
  reseaux_sociaux     linkedin, facebook, instagram, youtube, x, tiktok (adresse ou vide)
  telephones          numéros de l'établissement avec leur libellé (« Scolarité », « Vie scolaire »…), source et date
  adresses_fonction   direction@, vie-scolaire@, secretariat@… avec la fonction, la page où elles ont été lues
  contacts            chaque personne : nom, prénom, civilité, fonction, emails et téléphones PUBLIÉS, LinkedIn, moyen de la joindre, vérifiée ou non, source
  resume              comptes et indicateurs (direction trouvée, CPE ou vie scolaire trouvé, réseaux…)
  fiche_a3            la fiche au format EXACT que A3 enregistre dans Odoo (contrats.FicheEtablissement), toutes les personnes trouvées (sauf les anciens) ; `fiche_a3_valide` dit si A3 l'acceptera
  odoo                état de la synchronisation, que A3 remplit (partner_id, empreinte_synchronisee, synchronise_le) ; `a_synchroniser` = le statut est enregistré par A3 (Chaud) et la fiche a changé
                      depuis la dernière synchronisation (une nouvelle personne, un nouveau cas, un score qui change…)

    python -m outils.fiches --construire             SIMULATION : totaux seulement
    python -m outils.fiches --construire --ecrire    écrit les fiches nouvelles ou changées (journal d'abord, annulable avec python -m outils.decideurs_mongo --annuler LOT --confirmer)
    python -m outils.fiches --voir UAI               affiche UNE fiche (elle contient des noms)

Gratuit, sans réseau, sans IA ; ne fait que LIRE les établissements. Une fiche n'est réécrite que si son contenu a changé (empreinte) : les simples dates de lecture ne comptent pas."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from pydantic import ValidationError

from config import CONFIG
from contrats import Contact, FicheEtablissement
from outils import affichage, google_liens, referentiel, type_etablissement
from outils import decideurs_mongo as mongo

CHAMPS = {"nom": 1, "type": 1, "adresse": 1, "code_postal": 1, "ville": 1, "departement": 1, "telephone": 1, "email": 1, "site_web": 1, "classification": 1, "cas_harcelement": 1, "secteur": 1, "contrat": 1}
RESEAUX = ("linkedin", "facebook", "instagram", "youtube", "x", "tiktok")
ORDRE = {"Direction": 0, "Adjoint(e)": 1, "CPE": 2, "Vie scolaire / vie étudiante": 3, "Référent harcèlement / égalité": 4, "RH (supérieur)": 5}
DATES = {"date", "date_source", "date_lecture", "date_page", "mis_a_jour_le", "derniere_lecture", "dernier_passage", "premier_passage", "verifie_le", "emails_lus_le"}
FORMAT_ODOO = 7                      # À augmenter quand A3 change ce qu'il écrit dans Odoo : toutes les fiches repartent alors, sans autre manipulation (2 : l'opportunité affiche l'établissement et ses personnes ; 5 : score à 3 décimales ; 6 : type et nature en tags sur l'opportunité ; 7 : secteur Privé ou Public)
SOURCES_MAX = 10
JUSTIFICATION_MAX = 4000


def _sans_dates(valeur):
    if isinstance(valeur, dict):
        return {k: _sans_dates(v) for k, v in valeur.items() if k not in DATES}
    if isinstance(valeur, list):
        return [_sans_dates(v) for v in valeur]
    return valeur


def empreinte(contenu: dict) -> str:
    """Signature du CONTENU d'une fiche : les dates de lecture, qui changent à chaque passage, n'en font pas partie."""
    return hashlib.sha256(json.dumps(_sans_dates(contenu), sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()[:16]


def reseaux_sociaux(comp: dict | None) -> dict:
    """Les réseaux officiels de l'établissement, sous des clés fixes (vide si absent) ; un réseau inattendu est gardé à part."""
    bruts = {str(k).strip().lower(): str(v).strip() for k, v in ((comp or {}).get("reseaux") or {}).items() if str(v).strip()}
    sortie = {r: bruts.pop(r, "") for r in RESEAUX}
    sortie["autres"] = bruts
    return sortie


CAS_AFFICHES = 3                      # les cas montrés dans l'opportunité Odoo (les plus récents) ; tous restent dans MongoDB
RSS_GOOGLE = "news.google.com/rss/articles"


def _date_fr(texte) -> str:
    t = str(texte or "").strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", t) or None
    if m:
        return f"{m[3]}/{m[2]}/{m[1]}"
    m = re.match(r"^(\d{4})-(\d{2})$", t)
    return f"{m[2]}/{m[1]}" if m else (t or "date inconnue")


def _articles_lisibles(x: dict) -> list[str]:
    """Les articles d'un cas dont l'adresse se LIT : un lien Google News non décodé (…/rss/articles/CBMi…) ne dit rien à personne ; il reste dans MongoDB mais n'est pas montré dans Odoo."""
    vus: list[str] = []
    for s in x.get("sources") or []:
        adresse = google_liens.depuis_memoire(s) if s else ""                                   # mémoire seulement : aucun appel à Google
        if adresse and RSS_GOOGLE not in adresse and adresse not in vus:
            vus.append(adresse)
    return vus


def _resume_du_cas(x: dict) -> str:
    resume = str(x.get("resume") or "").strip()
    if not resume:
        for ligne in str(x.get("justification") or "").splitlines():
            if ligne.strip() and not ligne.lower().startswith(("classe", "pourquoi", "où", "vérification")):
                resume = re.sub(r"^quoi \(résumé automatique\) :\s*", "", ligne.strip(), flags=re.I)
                break
    return resume[:220]


def _cas_compact(x: dict) -> dict:
    """Un cas en quelques champs : sa clé stable (pour ne signaler qu'une fois un NOUVEAU cas), sa date, ses faits, ses journaux, un article lisible et le nombre d'articles."""
    sources = [s for s in x.get("sources") or [] if s]
    faits = x.get("faits")
    faits = ", ".join(str(f) for f in faits) if isinstance(faits, (list, tuple)) else str(faits or x.get("classe") or "")
    cle = hashlib.sha1(f"{x.get('date')}|{faits}|{sources[0] if sources else ''}".encode("utf-8")).hexdigest()[:12]
    lisibles = _articles_lisibles(x)
    return {"cle": cle, "date": str(x.get("date") or ""), "faits": faits, "journaux": [str(j) for j in x.get("journaux") or []][:4], "nb_articles": len(set(sources)),
            "article": lisibles[0] if lisibles else "", "resume": _resume_du_cas(x)}


NATURES = {"catholique": "Catholique", "prive_sous_contrat": "Privé sous contrat", "prive_hors_contrat": "Privé hors contrat", "prive_contrat_inconnu": "Privé", "public": "Public"}


SECTEURS = {"catholique": "Privé", "prive_sous_contrat": "Privé", "prive_hors_contrat": "Privé", "prive_contrat_inconnu": "Privé", "public": "Public"}


def _categorie(etab: dict) -> str:
    """La catégorie déjà calculée pour le score, sinon recalculée depuis le secteur, le contrat et le nom."""
    return (etab.get("classification") or {}).get("type_etablissement") or type_etablissement.categorie(etab.get("secteur"), etab.get("contrat"), etab.get("nom"))


def _nature(etab: dict) -> str | None:
    """La nature de l'établissement affichée dans Odoo (catholique, privé sous contrat…). Inconnue : None."""
    return NATURES.get(_categorie(etab))


def _secteur(etab: dict) -> str | None:
    """« Privé » (même pour un établissement catholique) ou « Public » ; inconnu : None."""
    return SECTEURS.get(_categorie(etab))


def _classification(etab: dict) -> dict:
    """Statut, score et justification COURTE, telle qu'A3 l'écrira dans l'opportunité : le nombre de cas, puis les 3 plus récents (date, faits, journaux, nombre d'articles, résumé) et UN article lisible par cas.
    Tous les cas et tous les articles restent dans MongoDB ; `cas` (compact) sert à signaler dans Odoo un cas NOUVEAU."""
    c = etab.get("classification") or {}
    tous = sorted(etab.get("cas_harcelement") or [], key=lambda x: str(x.get("date") or ""), reverse=True)
    retenus = [x for x in tous if str(x.get("categorie") or "").lower() == "chaud"] or tous
    cas = [_cas_compact(x) for x in retenus]
    lignes = []
    if cas:
        lignes.append(f"{len(cas)} cas rapporté{'s' if len(cas) > 1 else ''} par la presse." + (f" Les {CAS_AFFICHES} plus récents :" if len(cas) > CAS_AFFICHES else ""))
    for x in cas[:CAS_AFFICHES]:
        n = x["nb_articles"]
        lignes.append(f"• {_date_fr(x['date'])} – {x['faits'] or 'faits non précisés'}" + (f" – {', '.join(x['journaux'])}" if x["journaux"] else "") + (f" ({n} article{'s' if n > 1 else ''})" if n else ""))
        if x["resume"]:
            lignes.append(f"  {x['resume']}")
    sources = [x["article"] for x in cas[:CAS_AFFICHES] if x["article"]][:SOURCES_MAX]           # UN article lisible par cas montré
    return {"statut": str(c.get("statut") or "froid").lower(), "classe": c.get("classe") or "", "score": round(float(c.get("score") or 0), 4),
            "justification": "\n".join(lignes)[:JUSTIFICATION_MAX], "sources": sources, "cas": cas}


def _contact(doc: dict, statut: str) -> dict:
    j = doc.get("joignable") or {}
    source = (doc.get("sources") or [{}])[0]
    return {"cle": doc["cle"], "nom": doc["nom"], "prenom": doc.get("prenom") or "", "civilite": doc.get("civilite") or "", "categorie": doc.get("categorie", ""),
            "fonction": doc.get("fonction_ecrite") or doc.get("categorie", ""), "statut": statut, "verifie": statut == "actif",
            "emails": [{"adresse": e["adresse"], "type": e.get("type", "")} for e in doc.get("emails") or []],
            "telephones": [{"numero": t["numero"], "type": t.get("type", "")} for t in doc.get("telephones") or []],
            "linkedin": (doc.get("linkedin") or {}).get("adresse", ""), "moyen_de_joindre": j.get("canal", ""), "adresses_fonction": [a["adresse"] for a in j.get("fonction", [])],
            "origine": doc.get("origine", ""), "source": source.get("url", ""), "date_source": doc.get("date_page") or source.get("date_page") or source.get("date_lecture", "")}


def _fiche_a3(base: dict, contacts: list[dict]) -> tuple[dict, bool, list[str], int]:
    """(fiche au format d'A3, valide ?, champs refusés, contacts écartés). TOUTES les personnes trouvées y sont (règle du 2026-11-24 : toutes les coordonnées publiques sont enregistrées, avec leur source) ;
    seules celles qui ont quitté l'établissement (« ancien ») restent à l'écart. Un email invalide est retiré plutôt que de perdre la personne."""
    a3_contacts, ecartes = [], 0
    for c in contacts:
        if c["statut"] == "ancien":
            continue
        fixe = next((t["numero"] for t in c["telephones"] if t["type"] != "mobile"), None)
        mobile = next((t["numero"] for t in c["telephones"] if t["type"] == "mobile"), None)
        personnel = next((e["adresse"] for e in c["emails"] if not mongo.est_generique(e)), None)                    # seul un email NOMINATIF devient l'email du contact dans Odoo
        brut = {"nom": c["nom"], "prenom": c["prenom"] or None, "fonction": c["fonction"] or "Non précisée", "email": personnel, "telephone_fixe": fixe,
                "mobile": mobile, "source": c["source"] or None}
        for essai in (brut, {**brut, "email": None}):
            try:
                Contact.model_validate(essai)
                a3_contacts.append(essai)
                break
            except ValidationError:
                continue
        else:
            ecartes += 1
    fiche = {"uai": base["uai"], "etablissement": base["etablissement"], "type": base["type"], "ville": base["ville"] or "(inconnue)", "code_pays": "FR", "statut": base["statut"], "score": base["score"],
             "justification": base["justification"], "sources": base["sources"], "contacts": a3_contacts, "nature": base.get("nature"), "secteur": base.get("secteur")}
    try:
        FicheEtablissement.model_validate(fiche)
        return fiche, True, [], ecartes
    except ValidationError as erreur:
        return fiche, False, sorted({str(d["loc"][0]) if d["loc"] else ("justification" if "justification" in str(d.get("msg", "")) else "fiche") for d in erreur.errors()}), ecartes


def construire_fiche(uai: str, etab: dict, verifies: list[dict], a_verifier: list[dict], comp: dict | None, aujourdhui: str) -> dict:
    cl = _classification(etab)
    contacts = [_contact(d, d.get("statut", "actif")) for d in verifies] + [_contact(d, "a_verifier") for d in a_verifier]
    contacts.sort(key=lambda c: (ORDRE.get(c["categorie"], 9), 0 if c["verifie"] else 1, c["nom"].lower(), c["prenom"].lower()))
    reseaux = reseaux_sociaux(comp)
    adresses = [{"adresse": e["adresse"], "fonction": e.get("fonction", ""), "type": e.get("type", ""), "partagee": bool(e.get("partagee")), "source": e.get("source", ""), "date": e.get("date", "")}
                for e in (comp or {}).get("emails") or []]
    telephones = [{"numero": t["numero"], "libelle": t.get("libelle", ""), "type": t.get("type", ""), "source": t.get("source", ""), "date": t.get("date", "")} for t in (comp or {}).get("telephones") or []]
    identite = {"nom": etab.get("nom", ""), "type": etab.get("type", ""), "adresse": etab.get("adresse", ""), "code_postal": etab.get("code_postal", ""), "ville": etab.get("ville", ""),
                "departement": str(etab.get("departement", "")), "code_pays": "FR", "site_web": etab.get("site_web", "") or "", "email_officiel": etab.get("email", "") or "",
                "telephone_officiel": etab.get("telephone", "") or ""}
    fiche_a3, valide, refuses, ecartes = _fiche_a3({"uai": uai, "etablissement": identite["nom"], "type": identite["type"], "ville": identite["ville"], "nature": _nature(etab), "secteur": _secteur(etab), **{k: cl[k] for k in ("statut", "score", "justification", "sources")}}, contacts)
    categories = {c["categorie"] for c in contacts if c["verifie"]}
    contenu = {"etablissement": identite, "classification": cl, "reseaux_sociaux": reseaux, "telephones": telephones, "adresses_fonction": adresses, "contacts": contacts,
               "resume": {"contacts_verifies": sum(1 for c in contacts if c["verifie"]), "contacts_a_verifier": sum(1 for c in contacts if c["statut"] == "a_verifier"),
                          "contacts_anciens": sum(1 for c in contacts if c["statut"] == "ancien"), "direction": bool(categories & {"Direction", "Adjoint(e)"}),
                          "vie_scolaire": bool(categories & {"CPE", "Vie scolaire / vie étudiante"}), "reseaux": [r for r in RESEAUX if reseaux[r]],
                          "adresses_fonction": len(adresses), "telephones": len(telephones)},
               "fiche_a3": fiche_a3, "fiche_a3_valide": valide, "fiche_a3_erreurs": refuses, "fiche_a3_contacts_ecartes": ecartes}
    return {"cle": uai, "uai": uai, "version": 1, **contenu, "empreinte": empreinte({**contenu, "format_odoo": FORMAT_ODOO}), "mis_a_jour_le": aujourdhui}


def planifier(col, existants: dict[str, dict[str, dict]], aujourdhui: str, uais: list[str] | None = None) -> dict:
    """Les fiches à écrire (nouvelles ou dont le contenu a changé) : celle de TOUT établissement Chaud, et celle de tout établissement sur lequel A1b a trouvé quelque chose.
    ops = [(collection, cle, fiche, ancienne fiche)]. Ne fait que LIRE les établissements."""
    par_uai: dict[str, dict] = defaultdict(lambda: {"verifies": [], "a_verifier": [], "comp": None})
    for d in existants[mongo.DECIDEURS].values():
        par_uai[d["uai"]]["verifies"].append(d)
    for d in existants[mongo.A_VERIFIER].values():
        if not d.get("refuse"):
            par_uai[d["uai"]]["a_verifier"].append(d)
    for u, c in existants[mongo.COMPLEMENTS].items():
        par_uai[u]["comp"] = c
    if uais:
        etabs = {str(x["_id"]): x for x in col.find({"_id": {"$in": sorted(set(uais))}}, CHAMPS)}
        cibles = [u for u in sorted(set(uais)) if u in etabs and (u in par_uai or str((etabs[u].get("classification") or {}).get("statut", "")).lower() == "chaud")]
    else:
        etabs = {str(x["_id"]): x for x in col.find({"classification.statut": "chaud"}, CHAMPS)}
        hors_chauds = sorted(set(par_uai) - set(etabs))
        if hors_chauds:
            etabs |= {str(x["_id"]): x for x in col.find({"_id": {"$in": hors_chauds}}, CHAMPS)}
        cibles = sorted(set(etabs) & (set(par_uai) | {u for u, x in etabs.items() if str((x.get("classification") or {}).get("statut", "")).lower() == "chaud"}))
    ops, stats = [], Counter()
    stats["etablissement_introuvable"] = sum(1 for u in (set(uais) if uais else set(par_uai)) if u in par_uai and u not in etabs)
    statuts_a3 = set(CONFIG["a3"]["statuts_a_enregistrer"])
    for u in cibles:
        g = par_uai[u]
        fiche = construire_fiche(u, etabs[u], g["verifies"], g["a_verifier"], g["comp"], aujourdhui)
        ancienne = existants[mongo.FICHES].get(u)
        odoo = dict((ancienne or {}).get("odoo") or {"synchronise": False, "synchronise_le": None, "empreinte_synchronisee": None, "partner_id": None})
        fiche["odoo"] = odoo
        fiche["a_synchroniser"] = fiche["classification"]["statut"] in statuts_a3 and odoo.get("empreinte_synchronisee") != fiche["empreinte"]
        r = fiche["resume"]
        stats["fiches"] += 1
        stats["chauds"] += int(fiche["classification"]["statut"] == "chaud")
        stats["chauds_sans_personne"] += int(fiche["classification"]["statut"] == "chaud" and r["contacts_verifies"] == 0)
        stats["avec_contact_verifie"] += int(r["contacts_verifies"] > 0)
        stats["avec_direction"] += int(r["direction"])
        stats["avec_vie_scolaire"] += int(r["vie_scolaire"])
        stats["avec_adresse_fonction"] += int(r["adresses_fonction"] > 0)
        stats["a3_valides"] += int(fiche["fiche_a3_valide"])
        stats["a3_invalides"] += int(not fiche["fiche_a3_valide"])
        stats["a_synchroniser"] += int(fiche["a_synchroniser"])
        for reseau in r["reseaux"]:
            stats[f"reseau_{reseau}"] += 1
        if ancienne is None:
            stats["nouvelles"] += 1
        elif ancienne.get("empreinte") != fiche["empreinte"] or ancienne.get("a_synchroniser") != fiche["a_synchroniser"]:
            stats["mises_a_jour"] += 1
        else:
            stats["inchangees"] += 1
            continue
        ops.append((mongo.FICHES, u, fiche, ancienne))
    return {"ops": ops, "stats": stats}


def construire(col=None, base=None, ecrire: bool = False, uais: list[str] | None = None, dossier: Path | None = None, aujourdhui: str | None = None) -> dict:
    col = col if col is not None else referentiel.collection()
    base = base if base is not None else referentiel._base()
    aujourdhui = aujourdhui or datetime.now().strftime("%Y-%m-%d")
    plan = planifier(col, mongo._lire_base(base), aujourdhui, uais)
    plan["simulation"], plan["lot"] = not ecrire, None
    if ecrire and plan["ops"]:
        plan["lot"] = mongo.appliquer(base, plan["ops"], dossier, sauvegarde_complete=False)
    return plan


def texte(plan: dict) -> str:
    s = plan["stats"]
    lignes = ["FICHES D'ÉTABLISSEMENTS" + (" – SIMULATION : rien n'a été écrit (ajoutez --ecrire)" if plan["simulation"] else f" – ÉCRIT (lot {plan['lot'] or 'aucun : rien à changer'})") + " · totaux seulement, aucun nom",
              f"  Fiches : {s['fiches']} · nouvelles {s['nouvelles']} · mises à jour {s['mises_a_jour']} · inchangées {s['inchangees']} · établissement introuvable dans la base : {s['etablissement_introuvable']}",
              f"  Établissements Chauds : {s['chauds']} · dont SANS personne vérifiée : {s['chauds_sans_personne']} (ils partent quand même dans Odoo : coordonnées officielles, justification et sources d'A2, score)",
              f"  Avec au moins une personne vérifiée : {s['avec_contact_verifie']} · avec une direction : {s['avec_direction']} · avec un CPE ou une vie scolaire : {s['avec_vie_scolaire']} · avec une adresse de fonction : {s['avec_adresse_fonction']}",
              "  Réseaux sociaux de l'établissement : " + " · ".join(f"{r} {s[f'reseau_{r}']}" for r in RESEAUX),
              f"  Prêtes pour A3 (format accepté par Odoo) : {s['a3_valides']} · refusées par le format : {s['a3_invalides']} · à synchroniser avec Odoo : {s['a_synchroniser']}"]
    if plan["lot"]:
        lignes.append(f"  Pour annuler : python -m outils.decideurs_mongo --annuler {plan['lot']} --confirmer")
    return "\n".join(lignes)


def voir(uai: str, col=None, base=None) -> str:
    """Une fiche en clair (elle contient des noms de personnes : c'est le but)."""
    base = base if base is not None else referentiel._base()
    fiche = base[mongo.FICHES].find_one({"cle": uai.strip().upper()}, {"_id": 0})
    if fiche is None:
        col = col if col is not None else referentiel.collection()
        plan = planifier(col, mongo._lire_base(base), datetime.now().strftime("%Y-%m-%d"), [uai.strip().upper()])
        if not plan["ops"]:
            raise ValueError(f"Aucune fiche possible pour {uai} : ce n'est pas un établissement Chaud et A1b n'a rien trouvé sur lui.")
        fiche = plan["ops"][0][2]
    return json.dumps(fiche, ensure_ascii=False, indent=2, default=str)


def main() -> None:
    parser = argparse.ArgumentParser(description="Fiche d'établissement prête pour A3 et Odoo (collection fiches_etablissements).")
    parser.add_argument("--construire", action="store_true", help="construit ou met à jour les fiches (SIMULATION sans --ecrire)")
    parser.add_argument("--ecrire", action="store_true", help="écrit dans la base")
    parser.add_argument("--uai", nargs="+", metavar="UAI", help="seulement ces établissements")
    parser.add_argument("--voir", metavar="UAI", help="affiche une fiche")
    a = parser.parse_args()
    try:
        if a.voir:
            print(voir(a.voir))
        elif a.construire:
            print(affichage.pour_terminal(texte(construire(ecrire=a.ecrire, uais=[u.strip().upper() for u in a.uai] if a.uai else None))))
        else:
            parser.error("choisissez --construire ou --voir UAI")
    except ValueError as erreur:
        raise SystemExit(f"Refusé : {erreur}")


if __name__ == "__main__":
    main()
