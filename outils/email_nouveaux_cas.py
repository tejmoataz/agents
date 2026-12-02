"""Email quotidien « nouveaux cas » : UN seul email regroupe tous les nouveaux cas Chauds du jour (un Froid devenu Chaud, ou un nouveau cas sur un Chaud déjà connu).

Pour chaque établissement : nom, UAI, ville, type, nature (catholique, privé, public), score, téléphone à appeler, responsables trouvés par A1b (nom, fonction, téléphone, email), puis chaque nouveau cas
(date, faits, journaux, description, article lisible et nombre d'autres articles). Les noms de personnes ne figurent que dans le bloc « responsables » : la description du cas n'en contient pas.
L'email est interne (réservé aux adresses de ALERT_TO) : il contient des données personnelles, le RGPD reste à traiter avant tout usage réel.

Réglages dans .env (jamais dans le code ni dans git) :
    SMTP_HOST, SMTP_PORT, SMTP_STARTTLS (True/False), SMTP_SSL (True/False), SMTP_USER, SMTP_PASSWORD, SMTP_MAIL_FROM
    ALERT_TO=adresse1@x.fr,adresse2@y.fr      les destinataires : ce fichier est relu à CHAQUE envoi, on peut donc changer ou ajouter des adresses à tout moment

    python -m outils.email_nouveaux_cas              SIMULATION : affiche l'email, n'envoie rien, n'écrit rien
    python -m outils.email_nouveaux_cas --envoyer    envoie l'email puis note les cas comme « envoyés » (un cas n'est jamais envoyé deux fois)
    python -m outils.email_nouveaux_cas --test       envoie un petit email de test à ALERT_TO (pour vérifier le serveur d'envoi)
    python -m outils.email_nouveaux_cas --exemple    envoie à ALERT_TO un email d'EXEMPLE avec un établissement Chaud réel (--exemple UAI pour choisir) : montre à quoi ressemble l'email ; n'écrit rien

Premier passage réel : les cas déjà connus ne sont PAS envoyés (ils sont seulement notés), pour ne pas recevoir un email géant. Si l'envoi échoue, les cas restent à envoyer et sont retentés au passage suivant.
Au plus 100 établissements par email (les plus hauts scores d'abord) ; les autres partent dans l'email suivant.
En DAG : dernière tâche du pipeline du matin (airflow/dags/netethic_veille_a2.py)."""
from __future__ import annotations

import argparse
import html
import os
import re
import smtplib
import ssl
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

from dotenv import dotenv_values

from config import RACINE
from contrats import _telephone_e164
from outils import decideurs_mongo as mongo
from outils import referentiel
from outils.fiches import _date_fr

META = "meta"
DOC = "email_nouveaux_cas"                                      # {"_id": ..., "cles": ["UAI|clé du cas", ...]}
MAX_ETABLISSEMENTS = 100
MAX_RESPONSABLES = 3
ADRESSE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")


# ---------------------------------------------------------------- réglages (.env relu à chaque envoi)
def reglages(fichier: Path | None = None) -> dict:
    """Les valeurs de .env, relues maintenant (le fichier gagne sur l'environnement) : un changement de ALERT_TO est pris en compte au prochain envoi, sans redémarrer quoi que ce soit."""
    fichier = fichier or RACINE / ".env"
    valeurs = dict(os.environ)
    if fichier.exists():
        valeurs.update({k: (v or "") for k, v in dotenv_values(fichier).items()})
    return {k: str(v).strip() for k, v in valeurs.items()}


def destinataires(valeurs: dict) -> list[str]:
    """Les adresses de ALERT_TO (séparées par des virgules, points-virgules ou espaces), sans doublon ; les adresses invalides sont ignorées."""
    brut = re.split(r"[,;\s]+", valeurs.get("ALERT_TO", ""))
    vues: list[str] = []
    for a in brut:
        if a and ADRESSE.match(a) and a.lower() not in [v.lower() for v in vues]:
            vues.append(a)
    return vues


def _vrai(valeur: str, defaut: bool = False) -> bool:
    return defaut if not valeur else valeur.strip().lower() in ("1", "true", "vrai", "oui", "yes")


def manque(valeurs: dict) -> list[str]:
    """Les réglages obligatoires absents (noms seulement, jamais les valeurs)."""
    return [nom for nom in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "SMTP_MAIL_FROM", "ALERT_TO") if not valeurs.get(nom)] + (["ALERT_TO (aucune adresse valide)"] if valeurs.get("ALERT_TO") and not destinataires(valeurs) else [])


def envoyer_smtp(message: EmailMessage, valeurs: dict) -> None:
    """Envoie le message avec le serveur de .env (STARTTLS ou SSL). Lève une erreur si le serveur refuse : l'appelant ne note alors rien comme envoyé."""
    hote, port = valeurs["SMTP_HOST"], int(valeurs["SMTP_PORT"])
    contexte = ssl.create_default_context()
    if _vrai(valeurs.get("SMTP_SSL", "")):
        serveur = smtplib.SMTP_SSL(hote, port, timeout=30, context=contexte)
    else:
        serveur = smtplib.SMTP(hote, port, timeout=30)
    with serveur:
        if not _vrai(valeurs.get("SMTP_SSL", "")) and _vrai(valeurs.get("SMTP_STARTTLS", ""), True):
            serveur.starttls(context=contexte)
        serveur.login(valeurs["SMTP_USER"], valeurs["SMTP_PASSWORD"])
        serveur.send_message(message)


# ---------------------------------------------------------------- ce qui est nouveau
def _cles_connues(base) -> set[str] | None:
    doc = base[META].find_one({"_id": DOC})
    return set(doc.get("cles", [])) if doc else None


def _noter(base, cles: set[str]) -> None:
    base[META].replace_one({"_id": DOC}, {"_id": DOC, "cles": sorted(cles), "mis_a_jour_le": datetime.now().strftime("%Y-%m-%d %H:%M")}, upsert=True)


def _telephones_du_contact(c: dict) -> list[str]:
    return [t["numero"] for t in c.get("telephones") or [] if t.get("numero")]


def _responsables(fiche: dict) -> list[dict]:
    """Les personnes trouvées par A1b (pas les anciens), la direction d'abord : nom, fonction, téléphone, email."""
    sortie = []
    for c in fiche.get("contacts", []):
        if c.get("statut") == "ancien":
            continue
        nom = f"{c.get('prenom') or ''} {c['nom']}".strip()
        tels = _telephones_du_contact(c)
        emails = [e["adresse"] for e in c.get("emails") or [] if e.get("adresse")]
        sortie.append({"nom": nom, "fonction": c.get("fonction") or c.get("categorie") or "", "telephone": tels[0] if tels else "", "email": emails[0] if emails else "", "numeros": tels})
    return sortie


def _telephone_a_appeler(fiche: dict, responsables: list[dict]) -> tuple[str, str]:
    """(numéro, à qui il est) : le numéro officiel de l'établissement ; s'il est aussi celui d'une personne trouvée, son nom est donné. Sans numéro officiel : le premier numéro d'une personne trouvée."""
    officiel = (fiche.get("etablissement") or {}).get("telephone_officiel") or ""
    e164 = _telephone_e164(officiel)
    if e164:
        for r in responsables:
            if any(_telephone_e164(n) == e164 for n in r["numeros"]):
                return e164, f"numéro de {r['nom']}, {r['fonction']}".rstrip(", ")
        return e164, "standard de l'établissement"
    for r in responsables:
        if r["telephone"]:
            return r["telephone"], f"numéro de {r['nom']}, {r['fonction']}".rstrip(", ")
    return "", ""


def nouveaux(base, cles_connues: set[str]) -> list[dict]:
    """Les établissements Chauds qui ont au moins un cas absent de `cles_connues`, du score le plus haut au plus bas."""
    trouves = []
    for fiche in base[mongo.FICHES].find({"classification.statut": "chaud"}, {"_id": 0}):
        cas = (fiche.get("classification") or {}).get("cas") or []
        neufs = [c for c in cas if f"{fiche['uai']}|{c['cle']}" not in cles_connues]
        if not neufs:
            continue
        e, responsables = fiche.get("etablissement") or {}, _responsables(fiche)
        telephone, de_qui = _telephone_a_appeler(fiche, responsables)
        trouves.append({"uai": fiche["uai"], "nom": e.get("nom", ""), "ville": e.get("ville", ""), "type": e.get("type", ""), "nature": (fiche.get("fiche_a3") or {}).get("nature") or "", "secteur": (fiche.get("fiche_a3") or {}).get("secteur") or "",
                        "score": float((fiche.get("classification") or {}).get("score") or 0), "telephone": telephone, "telephone_de": de_qui,
                        "responsables": responsables[:MAX_RESPONSABLES], "autres_responsables": max(len(responsables) - MAX_RESPONSABLES, 0), "cas": neufs})
    return sorted(trouves, key=lambda x: (-x["score"], x["nom"]))


# ---------------------------------------------------------------- le texte de l'email
def _cas_texte(c: dict) -> list[str]:
    n = int(c.get("nb_articles") or 0)
    autres = f" (+ {n - 1} autre{'s' if n > 2 else ''} article{'s' if n > 2 else ''})" if n > 1 else ""
    lignes = [f"{_date_fr(c.get('date'))} – {c.get('faits') or 'faits non précisés'}" + (f" – {', '.join(c['journaux'])}" if c.get("journaux") else "")]
    if c.get("resume"):
        lignes.append(f"Description : {c['resume']}")
    lignes.append(f"Source : {c['article']}{autres}" if c.get("article") else (f"Sources : {n} article{'s' if n > 1 else ''} (lien non lisible)" if n else "Source : non disponible"))
    return lignes


def _phrase_telephone(e: dict) -> str:
    return f"{e['telephone']} ({e['telephone_de']})" if e["telephone"] else "non trouvé"


def texte_email(etabs: list[dict], date: str, reste: int = 0) -> tuple[str, str, str]:
    """(sujet, texte, html)."""
    n_cas = sum(len(e["cas"]) for e in etabs)
    sujet = f"NetEthic · {n_cas} nouveau{'x' if n_cas > 1 else ''} cas Chaud{'s' if n_cas > 1 else ''} ({len(etabs)} établissement{'s' if len(etabs) > 1 else ''}) · {_date_fr(date)}"
    t, h = [f"{sujet}", "", "Du score le plus haut au plus bas. Rien n'est envoyé aux établissements : c'est à l'équipe de décider."], [f"<h2>{html.escape(sujet)}</h2>", "<p>Du score le plus haut au plus bas. Rien n'est envoyé aux établissements : c'est à l'équipe de décider.</p>"]
    esc = html.escape
    for i, e in enumerate(etabs, 1):
        entete = f"{i}. {e['nom']} – {e['ville']} (UAI {e['uai']})"
        identite = f"Score : {e['score']:.3f} · Type : {e['type'] or 'non précisé'}" + (f" · Secteur : {e['secteur']}" if e["secteur"] else "") + (f" · Nature : {e['nature']}" if e["nature"] and e["nature"] != e["secteur"] else "")
        t += ["", entete, f"   {identite}", f"   Téléphone : {_phrase_telephone(e)}"]
        h += [f"<hr><h3>{esc(entete)}</h3>", f"<p>{esc(identite)}<br><b>Téléphone :</b> {esc(_phrase_telephone(e))}</p>"]
        if e["responsables"]:
            t.append("   Responsables trouvés :")
            h.append("<p><b>Responsables trouvés :</b></p><ul>")
            for r in e["responsables"]:
                ligne = ", ".join(x for x in (r["nom"], r["fonction"], r["telephone"], r["email"]) if x)
                t.append(f"     - {ligne}")
                h.append(f"<li>{esc(ligne)}</li>")
            if e["autres_responsables"]:
                t.append(f"     (+ {e['autres_responsables']} autre{'s' if e['autres_responsables'] > 1 else ''} dans Odoo)")
                h.append(f"<li><i>+ {e['autres_responsables']} autre{'s' if e['autres_responsables'] > 1 else ''} dans Odoo</i></li>")
            h.append("</ul>")
        else:
            t.append("   Responsables : aucun trouvé pour le moment")
            h.append("<p><b>Responsables :</b> aucun trouvé pour le moment</p>")
        t.append(f"   {'Nouveau cas' if len(e['cas']) == 1 else 'Nouveaux cas'} :")
        h.append(f"<p><b>{'Nouveau cas' if len(e['cas']) == 1 else 'Nouveaux cas'} :</b></p><ul>")
        for c in e["cas"]:
            lignes = _cas_texte(c)
            t += [f"     - {lignes[0]}"] + [f"       {x}" for x in lignes[1:]]
            h.append("<li>" + esc(lignes[0]) + "".join(f"<br>{esc(x)}" for x in lignes[1:]) + "</li>")
        h.append("</ul>")
    if reste:
        t += ["", f"{reste} autre{'s' if reste > 1 else ''} établissement{'s' if reste > 1 else ''} dans l'email suivant."]
        h.append(f"<hr><p><i>{reste} autre{'s' if reste > 1 else ''} établissement{'s' if reste > 1 else ''} dans l'email suivant.</i></p>")
    return sujet, "\n".join(t), "".join(h)


def _message(sujet: str, texte: str, corps_html: str, valeurs: dict) -> EmailMessage:
    m = EmailMessage()
    m["Subject"], m["From"], m["To"] = sujet, valeurs["SMTP_MAIL_FROM"], ", ".join(destinataires(valeurs))
    m.set_content(texte)
    m.add_alternative(f"<html><body style='font-family:Arial,sans-serif;font-size:14px'>{corps_html}</body></html>", subtype="html")
    return m


# ---------------------------------------------------------------- le passage
def passer(base=None, envoyer: bool = False, valeurs: dict | None = None, expediteur=envoyer_smtp, aujourdhui: str | None = None) -> dict:
    """Prépare l'email des nouveaux cas. Sans `envoyer` : simulation (rien n'est envoyé ni écrit). Renvoie un bilan, avec le texte de l'email."""
    base = base if base is not None else referentiel._base()
    valeurs = valeurs if valeurs is not None else reglages()
    aujourdhui = aujourdhui or datetime.now().strftime("%Y-%m-%d")
    bilan = {"simulation": not envoyer, "premier_passage": False, "etablissements": 0, "cas": 0, "envoye": False, "destinataires": destinataires(valeurs), "reglages_manquants": manque(valeurs), "sujet": "", "texte": "", "erreur": ""}
    connues = _cles_connues(base)
    if connues is None:                                         # premier passage : tout ce qui existe est « déjà connu », aucun email géant
        bilan["premier_passage"] = True
        if envoyer:
            _noter(base, {f"{f['uai']}|{c['cle']}" for f in base[mongo.FICHES].find({"classification.statut": "chaud"}, {"_id": 0, "uai": 1, "classification.cas": 1}) for c in (f.get("classification") or {}).get("cas") or []})
        return bilan
    etabs = nouveaux(base, connues)
    retenus, reste = etabs[:MAX_ETABLISSEMENTS], max(len(etabs) - MAX_ETABLISSEMENTS, 0)
    bilan["etablissements"], bilan["cas"] = len(retenus), sum(len(e["cas"]) for e in retenus)
    if not retenus:
        return bilan
    sujet, texte, corps = texte_email(retenus, aujourdhui, reste)
    bilan["sujet"], bilan["texte"] = sujet, texte
    if not envoyer:
        return bilan
    if bilan["reglages_manquants"]:
        bilan["erreur"] = "réglages manquants dans .env : " + ", ".join(bilan["reglages_manquants"])
        return bilan
    try:
        expediteur(_message(sujet, texte, corps, valeurs), valeurs)
    except Exception as erreur:                                 # les cas restent à envoyer ; jamais de mot de passe dans le message d'erreur
        bilan["erreur"] = f"{type(erreur).__name__} : {str(erreur).replace(valeurs.get('SMTP_PASSWORD', '§§'), '***')}"
        return bilan
    _noter(base, connues | {f"{e['uai']}|{c['cle']}" for e in retenus for c in e["cas"]})
    bilan["envoye"] = True
    return bilan


def tester(valeurs: dict | None = None, expediteur=envoyer_smtp) -> str:
    """Envoie un petit email de test aux destinataires de ALERT_TO. Renvoie « ok » ou la cause."""
    valeurs = valeurs if valeurs is not None else reglages()
    if manque(valeurs):
        return "réglages manquants dans .env : " + ", ".join(manque(valeurs))
    try:
        expediteur(_message("NetEthic · email de test", "Si vous lisez ceci, l'envoi des emails « nouveaux cas » fonctionne.", "<p>Si vous lisez ceci, l'envoi des emails « nouveaux cas » fonctionne.</p>", valeurs), valeurs)
    except Exception as erreur:
        return f"{type(erreur).__name__} : {str(erreur).replace(valeurs.get('SMTP_PASSWORD', '§§'), '***')}"
    return "ok"


AVIS_EXEMPLE = "EXEMPLE : cet email montre à quoi ressemble l'email du matin. Il utilise un établissement Chaud réel. Aucun cas n'est noté comme envoyé : le vrai email du matin n'est pas affecté."


def exemple(base=None, uai: str | None = None, valeurs: dict | None = None, expediteur=envoyer_smtp, aujourdhui: str | None = None) -> dict:
    """Envoie à ALERT_TO un email d'EXEMPLE construit avec un établissement Chaud réel (celui de `uai`, sinon le mieux noté qui a un téléphone et des responsables) et ses 3 cas les plus récents.
    N'écrit RIEN : aucun cas n'est noté comme envoyé, le suivi des vrais emails n'est pas touché."""
    base = base if base is not None else referentiel._base()
    valeurs = valeurs if valeurs is not None else reglages()
    aujourdhui = aujourdhui or datetime.now().strftime("%Y-%m-%d")
    bilan = {"envoye": False, "etablissement": "", "uai": "", "sujet": "", "erreur": ""}
    if manque(valeurs):
        bilan["erreur"] = "réglages manquants dans .env : " + ", ".join(manque(valeurs))
        return bilan
    candidats = nouveaux(base, set())
    if uai:
        candidats = [e for e in candidats if e["uai"] == uai.strip().upper()]
    else:
        candidats = [e for e in candidats if e["telephone"] and e["responsables"]] or candidats
    if not candidats:
        bilan["erreur"] = f"aucun établissement Chaud trouvé pour {uai}" if uai else "aucun établissement Chaud"
        return bilan
    choisi = candidats[0]
    choisi = {**choisi, "cas": sorted(choisi["cas"], key=lambda c: str(c.get("date") or ""), reverse=True)[:3]}
    sujet, corps_texte, corps_html = texte_email([choisi], aujourdhui)
    sujet = f"[EXEMPLE] {sujet}"
    corps_texte = f"{AVIS_EXEMPLE}\n\n{corps_texte}"
    corps_html = f"<p style='background:#FEF3C7;padding:8px'><b>{html.escape(AVIS_EXEMPLE)}</b></p>{corps_html}"
    bilan.update({"etablissement": choisi["nom"], "uai": choisi["uai"], "sujet": sujet})
    try:
        expediteur(_message(sujet, corps_texte, corps_html, valeurs), valeurs)
    except Exception as erreur:
        bilan["erreur"] = f"{type(erreur).__name__} : {str(erreur).replace(valeurs.get('SMTP_PASSWORD', '§§'), '***')}"
        return bilan
    bilan["envoye"] = True
    return bilan


def texte(b: dict) -> str:
    entete = "EMAIL NOUVEAUX CAS" + (" – SIMULATION : rien n'est envoyé (ajoutez --envoyer)" if b["simulation"] else " – RÉEL")
    if b["premier_passage"]:
        return f"{entete}\n  Premier passage : les cas déjà connus ne seront pas envoyés, seulement notés" + (" (notés maintenant)." if not b["simulation"] else " (rien n'est noté en simulation).")
    lignes = [entete, f"  Destinataires : {', '.join(b['destinataires']) or 'aucun (ALERT_TO)'} · établissements : {b['etablissements']} · nouveaux cas : {b['cas']}"]
    if b["reglages_manquants"]:
        lignes.append("  Réglages manquants dans .env : " + ", ".join(b["reglages_manquants"]))
    if not b["etablissements"]:
        lignes.append("  Aucun nouveau cas : aucun email.")
    elif b["simulation"]:
        lignes += ["", b["texte"]]
    else:
        lignes.append("  Email envoyé et cas notés comme envoyés." if b["envoye"] else f"  ÉCHEC de l'envoi, les cas restent à envoyer : {b['erreur']}")
    return "\n".join(lignes)


def main() -> None:
    parser = argparse.ArgumentParser(description="Email quotidien des nouveaux cas Chauds (SIMULATION sans --envoyer).")
    parser.add_argument("--envoyer", action="store_true", help="envoie l'email (SIMULATION sans cette option)")
    parser.add_argument("--test", action="store_true", help="envoie un petit email de test à ALERT_TO")
    parser.add_argument("--exemple", nargs="?", const="", metavar="UAI", help="envoie à ALERT_TO un email d'EXEMPLE avec un établissement Chaud réel (celui de l'UAI donné, sinon le mieux noté) ; n'écrit rien")
    a = parser.parse_args()
    if a.exemple is not None:
        b = exemple(uai=a.exemple or None)
        print(f"Email d'exemple envoyé pour {b['etablissement']} (UAI {b['uai']}). Rien n'a été noté comme envoyé." if b["envoye"] else f"ÉCHEC : {b['erreur']}")
        raise SystemExit(0 if b["envoye"] else 1)
    if a.test:
        resultat = tester()
        print("Email de test envoyé." if resultat == "ok" else f"ÉCHEC : {resultat}")
        raise SystemExit(0 if resultat == "ok" else 1)
    bilan = passer(envoyer=a.envoyer)
    print(texte(bilan))
    if a.envoyer and bilan["erreur"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
