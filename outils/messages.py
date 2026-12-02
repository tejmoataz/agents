"""A4 – messages personnalisés : des BROUILLONS que vous relisez, modifiez et validez. Rien n'est jamais envoyé.

QUI écrit-on : la direction de l'établissement (une personne vérifiée de la catégorie « Direction »), à l'adresse la plus directe PUBLIÉE : son email nominatif, sinon l'adresse de sa fonction, sinon la boîte du chef
d'établissement (ce.UAI@), sinon l'email officiel, sinon une autre adresse publiée de l'établissement (secrétariat, accueil). Sans nom, le message s'adresse à « Madame, Monsieur », à l'attention de la direction. Sans aucune adresse : pas de message.

L'INCIDENT n'est mentionné QUE si un cas (1) est classé « chaud », (2) date de moins de 12 mois (une date approximative compte comme la plus ancienne possible) et (3) n'a AUCUN doute dans sa vérification.
Sinon le message est neutre. Quand il est mentionné : seulement la NATURE générale (« harcèlement » ou « violence ») et le MOIS et l'ANNÉE du cas, par la phrase de votre modèle (« Des faits de {faits} ont été
rapportés par la presse locale {quand} »). Jamais de nom, de lieu, de date précise, de détail ni de lien.

LE TEXTE vient de prompts/a4_modeles.md : vous le relisez et le complétez une fois pour toutes ; A4 n'invente rien. Un texte qui contient « [À COMPLÉTER » ne peut pas être validé.

L'ACCROCHE PERSONNALISÉE : si le site de l'établissement dit quelque chose de son engagement contre le harcèlement (élèves ambassadeurs, programme pHARe, page de prévention), le message commence par
« J'ai découvert sur votre site… » : seulement ce que le code a VU sur une page lue (outils/accroches.py), avec la page et la phrase gardées comme preuve (visibles avec --voir). Rien n'est déduit ni inventé.

LES VERSIONS : chaque brouillon garde toutes ses versions (A4, vous, A4 sur demande). Ce que vous avez modifié ou validé n'est JAMAIS réécrit par un passage automatique : si les informations changent (nouvelle adresse,
nouveau cas), le brouillon est marqué « à revoir » avec la raison, et il redevient « à valider ».

    python -m agents.a4                  discuter avec A4 : lui demander de préparer ou de modifier un message
    python -m agents.a4 --bilan          totaux : destinataires, canaux, incidents mentionnables
    python -m agents.a4 --preparer       (simulation) puis --ecrire : crée les brouillons manquants
    python -m agents.a4 --voir UAI       lit un brouillon       --liste : liste des brouillons
    python -m agents.a4 --exporter UAI   écrit donnees/messages/UAI.txt, à modifier dans le Bloc-notes ; --importer UAI le relit
    python -m agents.a4 --valider UAI    --refuser UAI          --deposer-odoo : dépose le brouillon dans l'opportunité CRM"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

from config import RACINE
from outils import decideurs_mongo as mongo
from outils import odoo_crm

MESSAGES = mongo.MESSAGES
FICHIER_MODELES = "prompts/a4_modeles.md"
SECTIONS = ("OBJET", "ACCROCHE_INCIDENT", "ACCROCHE_NEUTRE", "PROGRAMME", "PROPOSITION", "FORMULE", "SIGNATURE")
MARQUE_A_COMPLETER = "[À COMPLÉTER"
LIBELLES = {"a_valider": "à valider", "valide": "validé", "refuse": "refusé"}
AGE_MAX_JOURS = 365
REGLES_REDACTION = 2                  # à augmenter quand une règle de rédaction change (appel, accroche...) : les brouillons que personne n'a touchés sont alors refaits
VALIDITE_ACCROCHE_JOURS = 180
DOUTES = re.compile(r"\bmais\b|ne pr[ée]cise|ne mentionne|ne cite pas|n'appara[iî]t pas|ne permet|incertain|pas certain|ambigu|semble|peut-[êe]tre|probablement|non confirm[ée]|aucune mention|sans pr[ée]cision|"
                    r"impr[ée]cis|n'est pas identifi|n'est pas nomm|pas explicitement|pas clairement|pas de certitude|difficile de", re.I)
DETAILS_INCIDENT = re.compile(r"agress|frapp|victime|\bcoups?\b|marteau|couteau|poignard|suicid|bless|viol(?:ence|ent)|tabass|racket|menace|harcel[ée]\b", re.I)
MENTION_INCIDENT = re.compile(r"incident|presse|rapport[ée]|article|journal|[ée]v[èe]nement", re.I)
LIEN = re.compile(r"https?://\S+|www\.\S+", re.I)
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PROBLEMES_DE_CONTENU = {"liens", "details", "mention"}          # ceux qu'A4 ne se permet jamais ; vous pouvez les valider en connaissance de cause (forcer)


def lire_date(texte) -> date | None:
    """Une date complète, un mois (AAAA-MM) ou une année : le début de la période, donc la date la plus ANCIENNE possible (prudence)."""
    t = str(texte or "").strip()
    for motif, modele in ((r"^\d{4}-\d{2}-\d{2}", "%Y-%m-%d"), (r"^\d{4}-\d{2}$", "%Y-%m"), (r"^\d{4}$", "%Y"), (r"^\d{2}/\d{2}/\d{4}$", "%d/%m/%Y")):
        trouve = re.match(motif, t)
        if trouve:
            try:
                return datetime.strptime(trouve.group(0), modele).date()
            except ValueError:
                return None
    return None


def evaluer_incident(cas: list[dict] | None, aujourdhui: date | None = None) -> tuple[dict | None, str]:
    """(le cas à mentionner ou None, la raison). On prend le cas le plus récent qui remplit les trois conditions."""
    aujourdhui = aujourdhui or date.today()
    if not cas:
        return None, "aucun cas"
    chauds = [c for c in cas if str(c.get("categorie", "")).strip().lower() == "chaud"]
    if not chauds:
        return None, "aucun cas classé chaud (prévention ou fait extérieur)"
    recents = [c for c in chauds if (d := lire_date(c.get("date"))) and (aujourdhui - d) <= timedelta(days=AGE_MAX_JOURS)]
    if not recents:
        return None, "cas trop ancien (plus de 12 mois) ou sans date"
    sans_doute = [c for c in recents if not DOUTES.search(f"{c.get('verification') or ''} {c.get('raison') or ''}")]
    if not sans_doute:
        return None, "doute dans la vérification (l'établissement ou les faits ne sont pas sûrs)"
    return sorted(sans_doute, key=lambda c: lire_date(c.get("date")), reverse=True)[0], "incident vérifié et récent"


def choisir_destinataire(fiche: dict) -> dict:
    """{personne (ou None), email (ou None), canal} : la direction vérifiée et l'adresse publiée la plus directe."""
    directions = [c for c in fiche.get("contacts", []) if c.get("verifie") and c.get("categorie") == "Direction"]
    personne = directions[0] if directions else None
    etab = fiche.get("etablissement", {})
    if personne:
        nominatifs = [e["adresse"] for e in personne.get("emails", []) if not mongo.est_generique(e)]
        if nominatifs:
            return {"personne": personne, "email": nominatifs[0], "canal": "email nominatif de la direction"}
        if personne.get("adresses_fonction"):
            return {"personne": personne, "email": personne["adresses_fonction"][0], "canal": "adresse de la fonction de la personne"}
    direction = next((a["adresse"] for a in fiche.get("adresses_fonction", []) if a.get("fonction") == "Direction"), None)
    if direction:
        return {"personne": personne, "email": direction, "canal": "adresse de la direction de l'établissement"}
    officiel = str(etab.get("email_officiel") or "").strip().lower()
    if officiel and mongo._CHEF.match(officiel):
        return {"personne": personne, "email": officiel, "canal": "boîte du chef d'établissement"}
    if officiel:
        return {"personne": personne, "email": officiel, "canal": "email officiel de l'établissement"}
    autre = next((str(a["adresse"]).strip().lower() for a in fiche.get("adresses_fonction", []) if str(a.get("adresse") or "").strip()), None)
    if autre:                                                                    # pas d'email officiel : une autre adresse publiée de l'établissement (secrétariat, accueil, trouvée sur son site ou par la recherche web)
        return {"personne": personne, "email": autre, "canal": "autre adresse publiée de l'établissement"}
    return {"personne": personne, "email": None, "canal": "aucune adresse"}


# ---------------------------------------------------------------------------
# Les textes
# ---------------------------------------------------------------------------
def charger_modeles(chemin: Path | None = None) -> dict[str, str]:
    """Les textes de prompts/a4_modeles.md, par section (## NOM)."""
    texte = Path(chemin or RACINE / FICHIER_MODELES).read_text(encoding="utf-8")
    sections = {}
    for bloc in re.split(r"^## +", texte, flags=re.M)[1:]:
        nom, _, corps = bloc.partition("\n")
        sections[nom.strip().upper()] = corps.strip()
    manquantes = [s for s in SECTIONS if not sections.get(s)]
    if manquantes:
        raise ValueError(f"Modèles incomplets : section(s) absente(s) ou vide(s) dans {FICHIER_MODELES} : {', '.join(manquantes)}")
    return sections


def _hash(donnees) -> str:
    return hashlib.sha1(json.dumps(donnees, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()


PARTICULES = {"de", "du", "des", "la", "le", "les", "van", "von", "der", "den", "di", "da", "d", "l", "el", "al", "ben", "bin"}


def nom_propre(texte) -> str:
    """« DUPONT-MARTIN » -> « Dupont-Martin » ; « DE LA FONTAINE » -> « De la Fontaine » ; « d'Artagnan » -> « D'Artagnan »."""
    mots = []
    for i, mot in enumerate(" ".join(str(texte or "").split()).split(" ")):
        morceaux = re.split(r"([-'’])", mot.lower())
        sortie = []
        for j, p in enumerate(morceaux):
            sortie.append(p if p in ("-", "'", "’") or not p or (p in PARTICULES and not (i == 0 and j == 0)) else p[:1].upper() + p[1:])
        mots.append("".join(sortie))
    return " ".join(m for m in mots if m)


def salutation(personne: dict | None, type_etab: str | None = None) -> tuple[str, str]:
    """(l'appel, le même) : la personne est appelée par son NOM. Titre connu : « Monsieur Duran » ou « Madame Duran » (jamais « Monsieur » à une femme : le genre n'est JAMAIS deviné d'après le prénom) ;
    titre inconnu : « Bonjour Marc Duran ». Sans nom, ou pour un adjoint : « Madame, Monsieur le chef d'établissement » pour un collège ou un lycée, « Madame, Monsieur » pour le reste."""
    generique = ("Madame, Monsieur le chef d'établissement",) * 2 if str(type_etab or "").strip().lower() in ("collège", "lycée", "college", "lycee") else ("Madame, Monsieur", "Madame, Monsieur")
    if not personne:
        return generique
    nom, prenom = nom_propre(personne.get("nom")), nom_propre(personne.get("prenom"))
    if not nom or "adjoint" in str(personne.get("fonction") or "").lower():
        return generique
    civilite = str(personne.get("civilite") or "").strip().lower().rstrip(".")
    if civilite.startswith(("mme", "mlle", "madame")):
        titre = f"Madame {nom}"
    elif civilite in ("m", "mr") or civilite.startswith("monsieur"):
        titre = f"Monsieur {nom}"
    elif len(re.sub(r"[^A-Za-zÀ-ÿ]", "", prenom)) >= 2:                 # une simple initiale (« B. ») ne fait pas un prénom : on ne la met pas dans l'appel
        titre = f"Bonjour {prenom} {nom}"
    else:
        return generique
    return titre, titre


MOIS = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre")
ARTICLES = {"lycee": "au", "college": "au", "groupe": "au", "centre": "au", "campus": "au", "pole": "au", "cite": "à la", "faculte": "à la", "maison": "à la",
            "universite": "à l'", "ecole": "à l'", "institut": "à l'", "institution": "à l'", "ensemble": "à l'", "etablissement": "à l'", "academie": "à l'"}


def _sans_accents(texte: str) -> str:
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", str(texte or "")) if unicodedata.category(c) != "Mn").lower()


def avec_article(nom: str) -> str:
    """« Lycée Condorcet » -> « au Lycée Condorcet » ; « Université de Lyon » -> « à l'Université de Lyon » ; « Cité scolaire X » -> « à la Cité scolaire X » ; « Sciences Po » -> « à Sciences Po » ;
    un sigle qui commence par une voyelle (IUT, INSA, ENS) -> « à l'IUT »."""
    nom = str(nom or "").strip()
    if not nom:
        return "à votre établissement"
    premier = nom.split()[0]
    article = ARTICLES.get(_sans_accents(premier))
    if article is None:
        sigle = premier.isupper() and 2 <= len(premier) <= 6 and _sans_accents(premier)[0] in "aeiouh"
        article = "à l'" if sigle else "à"
    return article + ("" if article.endswith("'") else " ") + nom


def de_etablissement(nom: str) -> str:
    """« de l'Université de Lyon », « du Lycée Condorcet », « de la Cité scolaire X », « de Sciences Po » (pour « À l'attention de la direction … »)."""
    a = avec_article(nom)
    for avant, apres in (("au ", "du "), ("à l'", "de l'"), ("à la ", "de la "), ("à ", "de ")):
        if a.startswith(avant):
            return apres + a[len(avant):]
    return a


def type_lieu(type_etab: str) -> str:
    t = _sans_accents(type_etab).strip()
    return "lycée" if t == "lycee" else "collège" if t == "college" else "établissement"


def quand_incident(date_cas) -> str:
    """« en septembre 2026 » (mois et année seulement) ; « en 2026 » si seule l'année est connue ; « ces derniers mois » sinon. Jamais le jour."""
    t = str(date_cas or "").strip()
    iso, fr = re.match(r"^(\d{4})-(\d{2})", t), re.match(r"^\d{2}/(\d{2})/(\d{4})$", t)
    annee, mois = (iso.group(1), iso.group(2)) if iso else (fr.group(2), fr.group(1)) if fr else (None, None)
    if annee and 1 <= int(mois) <= 12:
        return f"en {MOIS[int(mois) - 1]} {annee}"
    if re.match(r"^\d{4}$", t):
        return f"en {t}"
    return "ces derniers mois"


def nature_faits(cas: dict | None) -> str:
    """Seulement deux mots possibles dans le message : « harcèlement » (même cyber) ou « violence » ; sans information : « harcèlement ou de violence ». Jamais le détail du fait."""
    faits = (cas or {}).get("faits")
    texte = _sans_accents(" ".join(faits) if isinstance(faits, (list, tuple, set)) else str(faits or ""))
    if not texte.strip():
        return "harcèlement ou de violence"
    return "harcèlement" if "harcel" in texte else "violence"


MOTS_AUTORISES_INCIDENT = "harcèlement violence"          # les seuls mots de la nature des faits que le code met lui-même dans une accroche d'incident


def _public(type_etab: str) -> str:
    return "élèves" if str(type_etab or "").strip().lower() in ("collège", "lycée", "college", "lycee") else "étudiants"


def _remplir(texte: str, valeurs: dict) -> str:
    for cle, valeur in valeurs.items():
        texte = texte.replace("{" + cle + "}", str(valeur))
    return texte


def _accroche_utilisable(doc: dict | None, public: str, aujourdhui: date, modeles: dict[str, str]) -> dict | None:
    """L'accroche lue sur le site, si elle est récente, si elle convient à ce public (les ambassadeurs et pHARe concernent les élèves) et si vos modèles ont la phrase correspondante."""
    if not doc or not doc.get("classe") or not doc.get("lu_le"):
        return None
    lu = lire_date(doc["lu_le"])
    if lu is None or (aujourdhui - lu) > timedelta(days=VALIDITE_ACCROCHE_JOURS):
        return None
    if doc["classe"] in ("ambassadeurs", "phare") and public != "élèves":
        return None
    if not modeles.get("ACCROCHE_SITE_" + doc["classe"].upper()):
        return None
    return {"classe": doc["classe"], "page": doc.get("page", ""), "preuve": doc.get("preuve", ""), "lu_le": doc["lu_le"]}


def rediger(fiche: dict, destinataire: dict, incident_ok: bool, modeles: dict[str, str], accroche: dict | None = None, cas_incident: dict | None = None) -> tuple[str, str]:
    """(objet, corps) : les textes validés par vous + les vraies informations de l'établissement + l'accroche lue sur son site (si elle existe). De l'incident n'entrent que la nature générale
    (harcèlement ou violence) et le mois et l'année du cas, dans la phrase de votre modèle."""
    etab = fiche.get("etablissement", {})
    personne = destinataire.get("personne")
    public = _public(etab.get("type"))
    appel, formule = salutation(personne, etab.get("type"))
    valeurs = {"etablissement": etab.get("nom", ""), "au_etablissement": avec_article(etab.get("nom", "")), "type_lieu": type_lieu(etab.get("type")), "ville": etab.get("ville", ""), "public": public,
               "fonction": (personne or {}).get("fonction", ""), "formule": formule, "faits": nature_faits(cas_incident), "quand": quand_incident((cas_incident or {}).get("date"))}
    accroches = []
    if accroche and modeles.get("ACCROCHE_SITE_" + str(accroche.get("classe", "")).upper()):
        accroches.append(modeles["ACCROCHE_SITE_" + accroche["classe"].upper()])
    if incident_ok:
        accroches.append(modeles["ACCROCHE_INCIDENT"])
    if not accroches:
        accroches.append(modeles["ACCROCHE_NEUTRE"])
    programme = modeles["PROGRAMME"] if public == "élèves" else (modeles.get("PROGRAMME_SUPERIEUR") or modeles["PROGRAMME"])
    blocs = [f"{appel},", *accroches, programme, modeles["PROPOSITION"], modeles["FORMULE"], modeles["SIGNATURE"]]
    if personne is None and appel != "Madame, Monsieur le chef d'établissement":          # « Madame, Monsieur le chef d'établissement » s'adresse déjà à la direction
        blocs.insert(0, f"À l'attention de la direction {de_etablissement(etab.get('nom', ''))}")
    return _remplir(modeles["OBJET"], valeurs), "\n\n".join(_remplir(b, valeurs) for b in blocs)


def controler(objet: str, corps: str, incident_ok: bool, modeles: dict[str, str], email: str | None) -> dict:
    """{a_completer, problemes [{code, texte}], avertissements}. Ce qui figure déjà dans vos modèles n'est jamais un problème : on repère seulement ce qui a été AJOUTÉ."""
    texte = f"{objet}\n{corps}"
    chez_vous = "\n".join(modeles.values()) + " " + MOTS_AUTORISES_INCIDENT
    problemes, avertissements = [], []
    if not email or not EMAIL.match(email):
        problemes.append({"code": "adresse", "texte": "aucune adresse de destinataire valide"})
    liens = sorted(set(LIEN.findall(texte)) - set(LIEN.findall(chez_vous)))
    if liens:
        problemes.append({"code": "liens", "texte": f"lien ou adresse web ajouté : {', '.join(liens)}"})
    appel = ("Bonjour ", "Monsieur ", "Madame ", "À l'attention de la direction")          # l'appel contient le NOM de la personne : un nom de famille (« Marteau ») n'est pas un détail d'incident
    lignes, saute = [], False
    for ligne in corps.split("\n"):
        if not saute and ligne.startswith(appel):
            saute = True
            continue
        lignes.append(ligne)
    texte = f"{objet}\n" + "\n".join(lignes)
    texte, chez_vous = LIEN.sub(" ", texte), LIEN.sub(" ", chez_vous)           # un mot dans une adresse web (…/article) n'est pas une mention : le lien est déjà signalé
    details = sorted({m.group(0).lower() for m in DETAILS_INCIDENT.finditer(texte)} - {m.group(0).lower() for m in DETAILS_INCIDENT.finditer(chez_vous)})
    if details:
        problemes.append({"code": "details", "texte": f"détail d'incident ou jugement ajouté : {', '.join(details)}"})
    if not incident_ok:
        mentions = sorted({m.group(0).lower() for m in MENTION_INCIDENT.finditer(texte)} - {m.group(0).lower() for m in MENTION_INCIDENT.finditer(chez_vous)})
        if mentions:
            problemes.append({"code": "mention", "texte": f"mention d'un incident non autorisée pour cet établissement (cas absent, ancien ou douteux) : {', '.join(mentions)}"})
    if len(corps) < 200:
        avertissements.append("texte très court")
    if len(corps) > 3500:
        avertissements.append("texte très long")
    return {"a_completer": MARQUE_A_COMPLETER in texte, "problemes": problemes, "avertissements": avertissements}


# ---------------------------------------------------------------------------
# Les brouillons
# ---------------------------------------------------------------------------
def _info_destinataire(d: dict) -> dict:
    p = d.get("personne") or {}
    return {"nom": " ".join(x for x in (p.get("prenom"), p.get("nom")) if x), "fonction": p.get("fonction", ""), "civilite": p.get("civilite", ""), "email": d["email"] or "", "canal": d["canal"], "modifie": False}


def _nouveau_doc(uai, fiche, d, incident, motif, objet, corps, auteur, jour, modeles, entrees, ancien=None, instruction="", accroche=None) -> dict:
    version = (ancien or {}).get("version", 0) + 1
    ctrl = controler(objet, corps, incident is not None, modeles, d["email"])
    historique = list((ancien or {}).get("historique", [])) + [{"version": version, "date": jour, "auteur": auteur, "instruction": instruction, "objet": objet, "corps": corps}]
    return {"cle": uai, "uai": uai, "etablissement": fiche["etablissement"].get("nom", ""), "ville": fiche["etablissement"].get("ville", ""), "destinataire": _info_destinataire(d),
            "mention_incident": incident is not None, "motif_incident": motif, "accroche": accroche, "statut": "a_valider", "version": version, "objet": objet, "corps": corps, "controle": ctrl,
            "verrou_humain": auteur != "A4", "a_revoir": False, "motif_revision": "", "entrees": entrees, "entrees_hash": _hash(entrees), "historique": historique,
            "cree_le": (ancien or {}).get("cree_le", jour), "modifie_le": jour, "valide_le": None, "odoo": dict((ancien or {}).get("odoo") or {"version_deposee": 0, "statut_depose": None})}


def _noms_changements(avant: dict, apres: dict) -> str:
    libelles = {"email": "l'adresse du destinataire", "nom": "le destinataire", "fonction": "la fonction du destinataire", "civilite": "la civilité du destinataire", "incident": "la mention possible de l'incident", "accroche": "l'accroche personnalisée (vue sur le site)", "faits": "la nature des faits rapportés", "quand": "la période de l'incident", "redaction": "les règles de rédaction",
                "etablissement": "le nom de l'établissement", "ville": "la ville", "type": "le type d'établissement", "modeles": "les textes modèles"}
    return ", ".join(libelles[k] for k in libelles if avant.get(k) != apres.get(k)) or "des informations"


def preparer(col, base, uais: list[str] | None = None, limite: int | None = None, ecrire: bool = False, aujourdhui: date | None = None, modeles: dict | None = None, dossier: Path | None = None,
             lire_accroches=None) -> dict:
    """Crée les brouillons des Chauds qui n'en ont pas ; met à jour ceux que personne n'a touchés ; marque « à revoir » ceux que vous avez modifiés ou validés quand les informations changent.
    `lire_accroches(uais)` (facultatif, seulement avec ecrire) lit d'abord le site des établissements concernés pour en tirer une accroche vraie ; une panne de lecture n'empêche jamais le brouillon."""
    aujourdhui = aujourdhui or date.today()
    jour = aujourdhui.isoformat()
    modeles = modeles or charger_modeles()
    hash_modeles = _hash(modeles)
    filtre = {"classification.statut": "chaud"}
    if uais:
        filtre["uai"] = {"$in": sorted({u.strip().upper() for u in uais})}
    fiches = sorted(base[mongo.FICHES].find(filtre, {"_id": 0, "uai": 1, "contacts": 1, "etablissement": 1, "adresses_fonction": 1, "classification": 1}),
                    key=lambda f: (-float((f.get("classification") or {}).get("score") or 0), f["uai"]))
    existants = {d["uai"]: d for d in base[MESSAGES].find({}, {"_id": 0})}
    cas = {str(x["_id"]): x.get("cas_harcelement") or [] for x in col.find({"_id": {"$in": [f["uai"] for f in fiches]}}, {"cas_harcelement": 1})} if fiches else {}
    if lire_accroches is not None and ecrire:
        a_traiter = [f["uai"] for f in fiches if (f["uai"] not in existants or (not existants[f["uai"]]["verrou_humain"] and existants[f["uai"]]["statut"] == "a_valider"))]
        try:
            lire_accroches(a_traiter[:limite] if limite else a_traiter)
        except Exception:
            pass
    sites = {d["uai"]: d for d in base[mongo.ACCROCHES].find({}, {"_id": 0})}
    stats, ops = Counter(), []
    for f in fiches:
        uai = f["uai"]
        d = choisir_destinataire(f)
        stats["sans_adresse"] += int(d["email"] is None)                                        # le brouillon est créé quand même : l'adresse est à trouver (sans elle, il ne peut pas être validé)
        incident, motif = evaluer_incident(cas.get(uai), aujourdhui)
        info = _info_destinataire(d)
        etab = f["etablissement"]
        accroche = _accroche_utilisable(sites.get(uai), _public(etab.get("type")), aujourdhui, modeles)
        entrees = {"email": info["email"], "nom": info["nom"], "fonction": info["fonction"], "civilite": info["civilite"], "incident": incident is not None, "etablissement": etab.get("nom", ""),
                   "ville": etab.get("ville", ""), "type": etab.get("type", ""), "accroche": (accroche or {}).get("classe", ""), "modeles": hash_modeles,
                   "faits": nature_faits(incident) if incident else "", "quand": quand_incident(incident.get("date")) if incident else "", "redaction": REGLES_REDACTION}
        ancien = existants.get(uai)
        if ancien is None:
            if limite and stats["crees"] + stats["regeneres"] >= limite:
                stats["reste_a_faire"] += 1
                continue
            objet, corps = rediger(f, d, incident is not None, modeles, accroche, incident)
            doc = _nouveau_doc(uai, f, d, incident, motif, objet, corps, "A4", jour, modeles, entrees, accroche=accroche)
            stats["crees"] += 1
        elif ancien["entrees_hash"] == _hash(entrees):
            stats["inchanges"] += 1
            doc = None
        elif ancien["statut"] == "refuse":
            stats["refuses_ignores"] += 1
            doc = None
        elif not ancien["verrou_humain"] and ancien["statut"] == "a_valider":
            if limite and stats["crees"] + stats["regeneres"] >= limite:
                stats["reste_a_faire"] += 1
                continue
            objet, corps = rediger(f, d, incident is not None, modeles, accroche, incident)
            if (objet, corps) == (ancien["objet"], ancien["corps"]):        # seul un détail (l'adresse...) change : le texte, lui, est identique : pas de nouvelle version
                doc = {**ancien, "destinataire": info, "mention_incident": incident is not None, "motif_incident": motif, "accroche": accroche, "entrees": entrees, "entrees_hash": _hash(entrees), "modifie_le": jour,
                       "controle": controler(objet, corps, incident is not None, modeles, info["email"])}
            else:
                doc = _nouveau_doc(uai, f, d, incident, motif, objet, corps, "A4", jour, modeles, entrees, ancien, accroche=accroche)
            stats["regeneres"] += 1
        else:                                                           # modifié ou validé par vous : le texte n'est JAMAIS réécrit, le brouillon est marqué « à revoir »
            doc = {**ancien, "statut": "a_valider", "a_revoir": True, "motif_revision": f"Ont changé depuis votre version : {_noms_changements(ancien['entrees'], entrees)}.", "valide_le": None,
                   "destinataire": info, "mention_incident": incident is not None, "motif_incident": motif, "accroche": accroche, "entrees": entrees, "entrees_hash": _hash(entrees), "modifie_le": jour,
                   "controle": controler(ancien["objet"], ancien["corps"], incident is not None, modeles, info["email"])}
            stats["a_revoir"] += 1
        if doc is not None:
            stats["avec_incident"] += int(doc["mention_incident"] and ancien is None)
            stats["avec_accroche"] += int(bool(doc.get("accroche")) and ancien is None)
            stats["a_completer"] += int(doc["controle"]["a_completer"])
            ops.append((MESSAGES, uai, doc, ancien))
    lot = None
    if ecrire and ops:
        lot = mongo.appliquer(base, ops, dossier, sauvegarde_complete=False)
    return {"stats": stats, "lot": lot, "simulation": not ecrire, "ops": len(ops), "uais": [op[1] for op in ops]}


def texte_preparation(r: dict) -> str:
    s = r["stats"]
    tete = "A4 – BROUILLONS " + ("– SIMULATION : rien n'a été écrit (ajoutez --ecrire)" if r["simulation"] else f"– ÉCRIT (lot {r['lot'] or 'aucun : rien à changer'})") + " · totaux seulement, aucun nom"
    lignes = [tete, f"  Créés : {s['crees']} · mis à jour (personne n'y avait touché) : {s['regeneres']} · inchangés : {s['inchanges']} · à revoir (vos modifications ou validations conservées) : {s['a_revoir']}",
              f"  Sans adresse (brouillon créé, adresse à trouver : il ne peut pas être validé sans) : {s['sans_adresse']} · refusés (laissés tels quels) : {s['refuses_ignores']} · dont l'incident est mentionné : {s['avec_incident']} · avec une accroche vue sur leur site : {s['avec_accroche']}"]
    if s["reste_a_faire"]:
        lignes.append(f"  Il en reste {s['reste_a_faire']} pour un prochain passage (limite atteinte).")
    if s["a_completer"]:
        lignes.append(f"  ⚠ {s['a_completer']} brouillon(s) contiennent « {MARQUE_A_COMPLETER} » : complétez prompts/a4_modeles.md (présentation, proposition, signature) puis relancez ; ils ne peuvent pas être validés tels quels.")
    if not r["simulation"] and r["lot"]:
        lignes.append(f"  Pour annuler : python -m outils.decideurs_mongo --annuler {r['lot']} --confirmer")
    return "\n".join(lignes)


def _doc_ou_erreur(base, uai: str) -> dict:
    uai = uai.strip().upper()
    doc = base[MESSAGES].find_one({"uai": uai}, {"_id": 0})
    if doc is None:
        raise ValueError(f"Pas de brouillon pour {uai} : préparez-le d'abord (python -m agents.a4 --preparer --uai {uai} --ecrire).")
    return doc


def _ecrire_doc(base, doc: dict, ancien: dict, dossier=None):
    return mongo.appliquer(base, [(MESSAGES, doc["uai"], doc, ancien)], dossier, sauvegarde_complete=False)


def enregistrer_version(base, uai: str, objet: str, corps: str, auteur: str = "vous", instruction: str = "", aujourdhui: date | None = None, modeles: dict | None = None, dossier=None, email: str | None = None) -> dict:
    """Une nouvelle version du brouillon. `auteur` : « vous » (votre texte, gardé tel quel) ou « A4 sur demande » (refusé si le code y voit un lien, un détail d'incident ou une mention non autorisée)."""
    modeles = modeles or charger_modeles()
    ancien = _doc_ou_erreur(base, uai)
    objet, corps = str(objet or "").strip(), str(corps or "").strip()
    if len(corps) < 20 or not objet or len(objet) > 200:
        raise ValueError("Objet vide ou trop long (200 caractères au plus), ou texte trop court (20 caractères au moins).")
    nouvel_email = str(email).strip().lower() if email else ancien["destinataire"]["email"]
    if email and not EMAIL.match(nouvel_email):
        raise ValueError(f"Adresse invalide : {email}")
    ctrl = controler(objet, corps, ancien["mention_incident"], modeles, nouvel_email)
    refus = [p["texte"] for p in ctrl["problemes"] if p["code"] in PROBLEMES_DE_CONTENU]
    if auteur != "vous" and refus:
        raise ValueError("Texte refusé : " + " ; ".join(refus))
    jour = (aujourdhui or date.today()).isoformat()
    version = ancien["version"] + 1
    destinataire = {**ancien["destinataire"], "email": nouvel_email, "modifie": ancien["destinataire"].get("modifie", False) or nouvel_email != ancien["destinataire"]["email"]}
    doc = {**ancien, "statut": "a_valider", "version": version, "objet": objet, "corps": corps, "controle": ctrl, "destinataire": destinataire, "verrou_humain": True, "a_revoir": False, "motif_revision": "",
           "valide_le": None, "modifie_le": jour, "historique": ancien["historique"] + [{"version": version, "date": jour, "auteur": auteur, "instruction": instruction, "objet": objet, "corps": corps}]}
    _ecrire_doc(base, doc, ancien, dossier)
    return doc


def valider(base, uai: str, forcer: bool = False, aujourdhui: date | None = None, modeles: dict | None = None, dossier=None) -> dict:
    """Valide le brouillon (contrôlé de nouveau avec les règles du jour). Un texte « à compléter » ou sans adresse ne se valide jamais ; le reste peut l'être avec `forcer`, en connaissance de cause."""
    modeles = modeles or charger_modeles()
    ancien = _doc_ou_erreur(base, uai)
    ctrl = controler(ancien["objet"], ancien["corps"], ancien["mention_incident"], modeles, ancien["destinataire"]["email"])
    if ctrl["a_completer"]:
        raise ValueError(f"Le texte contient encore « {MARQUE_A_COMPLETER} » : complétez-le (prompts/a4_modeles.md, ou modifiez le brouillon).")
    if any(p["code"] == "adresse" for p in ctrl["problemes"]):
        raise ValueError("Aucune adresse de destinataire valide : indiquez-en une (--exporter puis --importer, ligne « À : »).")
    if ctrl["problemes"] and not forcer:
        raise ValueError("À vérifier avant de valider : " + " ; ".join(p["texte"] for p in ctrl["problemes"]) + " (pour valider quand même : forcer).")
    doc = {**ancien, "statut": "valide", "valide_le": (aujourdhui or date.today()).isoformat(), "a_revoir": False, "motif_revision": "", "controle": ctrl}
    _ecrire_doc(base, doc, ancien, dossier)
    return doc


def refuser(base, uai: str, motif: str = "", aujourdhui: date | None = None, dossier=None) -> dict:
    ancien = _doc_ou_erreur(base, uai)
    doc = {**ancien, "statut": "refuse", "a_revoir": False, "motif_revision": str(motif or "").strip(), "valide_le": None, "modifie_le": (aujourdhui or date.today()).isoformat()}
    _ecrire_doc(base, doc, ancien, dossier)
    return doc


def voir(base, uai: str) -> str:
    """Le brouillon en clair (il contient le nom de l'établissement : c'est le but)."""
    d = _doc_ou_erreur(base, uai)
    de = d["destinataire"]
    lignes = [f"{d['etablissement']} ({d['uai']}), {d['ville']} · statut : {LIBELLES[d['statut']]} · version {d['version']}" + (" · À REVOIR" if d["a_revoir"] else ""),
              f"À : {de['nom'] + ', ' if de['nom'] else ''}{de['fonction'] + ' ' if de['fonction'] else ''}<{de['email'] or 'adresse à trouver'}> ({de['canal']}{', adresse modifiée par vous' if de.get('modifie') else ''})",
              "Mention de l'incident : " + ("autorisée (cas vérifié et récent), sobre, sans détail" if d["mention_incident"] else f"NON autorisée ({d['motif_incident']})"),
              "Accroche personnalisée : " + (f"{d['accroche']['classe']}, vue le {d['accroche']['lu_le']} sur {d['accroche']['page']} : « {d['accroche']['preuve']} »" if d.get("accroche")
                                             else "aucune (site non lu, rien trouvé, ou lecture trop ancienne) : message sans « j'ai découvert sur votre site »"),
              f"Objet : {d['objet']}", "", d["corps"]]
    if d["a_revoir"]:
        lignes += ["", f"À REVOIR : {d['motif_revision']}"]
    c = d["controle"]
    if c["a_completer"]:
        lignes += ["", f"⚠ Ne peut pas être validé : le texte contient encore « {MARQUE_A_COMPLETER} »."]
    lignes += [f"⚠ {p['texte']}" for p in c["problemes"]] + [f"ⓘ {a}" for a in c["avertissements"]]
    return "\n".join(lignes)


def lister(base, statut: str | None = None, limite: int = 15) -> dict:
    docs = list(base[MESSAGES].find({"statut": statut} if statut else {}, {"_id": 0, "uai": 1, "etablissement": 1, "statut": 1, "version": 1, "a_revoir": 1, "controle": 1, "mention_incident": 1}))
    docs.sort(key=lambda d: (not d["a_revoir"], d["uai"]))
    return {"total": len(docs), "par_statut": Counter(d["statut"] for d in docs), "a_revoir": sum(d["a_revoir"] for d in docs), "a_completer": sum(d["controle"]["a_completer"] for d in docs),
            "avec_incident": sum(d["mention_incident"] for d in docs), "lignes": docs[:limite]}


def texte_liste(r: dict) -> str:
    p = r["par_statut"]
    lignes = [f"BROUILLONS D'A4 : {r['total']} · à valider {p['a_valider']} · validés {p['valide']} · refusés {p['refuse']} · à revoir {r['a_revoir']} · à compléter {r['a_completer']} · incident mentionné {r['avec_incident']}"]
    lignes += [f"  {d['uai']} · {d['etablissement']} · {LIBELLES[d['statut']]} · v{d['version']}" + (" · À REVOIR" if d["a_revoir"] else "") + (" · à compléter" if d["controle"]["a_completer"] else "") for d in r["lignes"]]
    if r["total"] > len(r["lignes"]):
        lignes.append(f"  … et {r['total'] - len(r['lignes'])} autres")
    return "\n".join(lignes)


# ---------------------------------------------------------------------------
# Modifier dans le Bloc-notes
# ---------------------------------------------------------------------------
def _dossier_messages(dossier: Path | None = None) -> Path:
    """donnees/messages/ (ces fichiers contiennent des adresses d'établissements) : jamais d'écriture ailleurs que dans donnees/."""
    return mongo._dossier(Path(dossier) if dossier else Path(mongo.RACINE) / "donnees" / "messages")


def exporter_fichier(base, uai: str, dossier: Path | None = None) -> Path:
    """Écrit le brouillon dans donnees/messages/UAI.txt : modifiez-le dans le Bloc-notes, puis --importer."""
    d = _doc_ou_erreur(base, uai)
    chemin = _dossier_messages(dossier) / f"{d['uai']}.txt"
    chemin.write_text(f"À : {d['destinataire']['email'] or ''}\nObjet : {d['objet']}\n---\n{d['corps']}\n", encoding="utf-8")
    return chemin


def importer_fichier(base, uai: str, chemin: Path | None = None, aujourdhui: date | None = None, modeles: dict | None = None, dossier=None) -> dict | None:
    """Relit le fichier modifié : une nouvelle version « vous » (votre texte, tel quel). Rien n'est changé si le fichier est identique."""
    d = _doc_ou_erreur(base, uai)
    chemin = Path(chemin) if chemin else _dossier_messages() / f"{d['uai']}.txt"
    if not chemin.exists():
        raise ValueError(f"Fichier absent : {chemin} (python -m agents.a4 --exporter {d['uai']}).")
    m = re.match(r"\s*[ÀA]\s*:\s*(.+?)\s*\n\s*Objet\s*:\s*(.+?)\s*\n-{3,}\s*\n(.*)\Z", chemin.read_text(encoding="utf-8-sig").replace("\r\n", "\n"), re.S)
    if not m:
        raise ValueError("Format du fichier non reconnu : il doit contenir « À : … », « Objet : … », une ligne « --- », puis le texte.")
    email, objet, corps = m.group(1).strip().lower(), m.group(2).strip(), m.group(3).strip()
    if email == d["destinataire"]["email"] and objet == d["objet"] and corps == d["corps"].strip():
        return None
    return enregistrer_version(base, d["uai"], objet, corps, "vous", "modifié dans le Bloc-notes", aujourdhui, modeles, dossier, email=email)


# ---------------------------------------------------------------------------
# Dans l'opportunité Odoo
# ---------------------------------------------------------------------------
VERROU_DEPOT = "verrou_depot_odoo.lock"
VERROU_PERIME_S = 7200                 # un verrou de plus de 2 heures est celui d'un dépôt qui a planté : on l'ignore
FLUSH_DEPOT = 25                       # les dépôts réussis sont notés dans MongoDB tous les 25 : une interruption ne laisse jamais plus de 25 notes non notées


def _prendre_verrou(dossier=None) -> Path:
    """Un seul dépôt à la fois : deux dépôts en même temps posent la même note deux fois dans Odoo (une note ne s'annule pas par script)."""
    chemin = mongo._dossier(dossier) / VERROU_DEPOT
    if chemin.exists() and time.time() - chemin.stat().st_mtime < VERROU_PERIME_S:
        raise ValueError(f"Un autre dépôt dans Odoo est en cours (verrou : {chemin}). Deux dépôts en même temps posent des notes en double : attendez la fin du premier. "
                         "(Si aucun dépôt ne tourne, supprimez ce fichier.)")
    chemin.write_text(f"{os.getpid()} {datetime.now().isoformat(timespec='seconds')}", encoding="utf-8")
    return chemin


def deposer_dans_odoo(base, uais: list[str] | None = None, deposer=None, aujourdhui: date | None = None, dossier=None, redeposer: bool = False, limite: int | None = None, ecrire_champs=None) -> dict:
    """Dépose dans l'opportunité CRM une note par version ou changement de statut (l'historique reste visible). Un établissement absent d'Odoo est signalé, jamais créé ici.
    `redeposer` : dépose aussi les versions déjà déposées (une nouvelle note, par exemple après un changement de présentation). `limite` : au plus N notes par passage (par lots).
    `ecrire_champs(uai, brouillon)` : écrit aussi le brouillon dans les champs modifiables de l'opportunité (outils/odoo_message.py) ; sans lui, seule la note est déposée.
    Un seul dépôt à la fois (verrou) ; l'avancement est noté dans MongoDB tous les FLUSH_DEPOT dépôts."""
    verrou = _prendre_verrou(dossier)
    try:
        return _deposer(base, uais, deposer, aujourdhui, dossier, redeposer, limite, ecrire_champs)
    finally:
        verrou.unlink(missing_ok=True)


def _deposer(base, uais, deposer, aujourdhui, dossier, redeposer, limite, ecrire_champs) -> dict:
    deposer = deposer or odoo_crm.deposer_note_opportunite
    filtre = {"uai": {"$in": sorted({u.strip().upper() for u in uais})}} if uais else {}
    ops, stats, erreurs, avertissements, lot = [], Counter(), {}, {}, None
    for d in base[MESSAGES].find(filtre, {"_id": 0}):
        if not redeposer and d["odoo"].get("version_deposee") == d["version"] and d["odoo"].get("statut_depose") == d["statut"]:
            stats["deja_a_jour"] += 1
            continue
        if limite and stats["deposes"] + stats["erreurs"] >= limite:
            stats["reste_a_deposer"] += 1
            continue
        de = d["destinataire"]
        personne = ", ".join(x for x in (de["nom"], de["fonction"]) if x) or "la direction de l'établissement"
        lignes = [f"Statut : {LIBELLES[d['statut']]} (version {d['version']})" + (" – À REVOIR : " + d["motif_revision"] if d["a_revoir"] else ""), f"Objet : {d['objet']}", f"Destinataire : {personne}",
                  f"Email : {de['email'] or 'à trouver'}", "", "---", ""] + d["corps"].split("\n")
        try:
            deposer(d["uai"], "Brouillon de message (A4)", lignes)
        except Exception as e:
            erreurs[d["uai"]] = str(e)[:200]
            stats["erreurs"] += 1
            continue
        stats["deposes"] += 1
        champs = (d["odoo"] or {}).get("champs")
        if ecrire_champs is not None:                                                           # la note est posée : une panne sur les champs ne la fait jamais reposer
            try:
                champs = ecrire_champs(d["uai"], d)
            except Exception as e:
                avertissements[d["uai"]] = "champs du message non écrits : " + str(e)[:160]
                stats["champs_non_ecrits"] += 1
        nouveau = {"version_deposee": d["version"], "statut_depose": d["statut"], "date": (aujourdhui or date.today()).isoformat()}
        if champs is not None:
            nouveau["champs"] = champs
        ops.append((MESSAGES, d["uai"], {**d, "odoo": nouveau}, d))
        if len(ops) >= FLUSH_DEPOT:
            lot, ops = mongo.appliquer(base, ops, dossier, sauvegarde_complete=False), []
    if ops:
        lot = mongo.appliquer(base, ops, dossier, sauvegarde_complete=False)
    return {"stats": stats, "erreurs": erreurs, "avertissements": avertissements, "lot": lot}
