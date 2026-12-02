"""
Enregistre dans MongoDB les établissements d'enseignement OpenStreetMap du Maroc et d'Égypte (export HOT/HDX, ~6 300 lieux), comme la base française :

    python -m outils.import_osm --simulation     -> compte, écrit un Excel d'inspection, n'écrit RIEN dans la base
    python -m outils.import_osm                  -> enregistre les lieux NOUVEAUX et complète les établissements déjà connus
    python -m outils.import_osm --pays MA        -> un seul pays
    python -m outils.import_osm --bilan          -> ce que la base contient grâce à OpenStreetMap (ne lit que la base)

Un lieu est d'abord cherché dans la base par son identifiant OpenStreetMap, puis par son NOM : un établissement déjà connu (par exemple venu de la
découverte par domaines) est complété (province, commune, coordonnées), jamais doublé. Un nom qui correspond à PLUSIEURS lieux (« Lycée Al Fath » dans
deux villes) n'est jamais rapproché au hasard : les lieux restent séparés. Les écoles dont le nom ne dit aucun niveau (« École X », « مدرسة X ») sont
probablement primaires : elles sont écartées (le primaire est hors périmètre) et listées dans l'Excel. Les lieux sont marqués version 1 et gardent la
mention de licence OpenStreetMap (ODbL). Les sites et contacts trouvés par outils/collecte_osm (donnees/collecte_osm/etat.jsonl) sont repris, après
les mêmes contrôles que partout. Un lieu disparu d'OpenStreetMap n'est jamais supprimé : une absence ne prouve pas une fermeture.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter
from datetime import datetime, timezone
from math import cos, hypot, radians
from pathlib import Path

import pandas as pd
from rapidfuzz import fuzz, process

from config import CONFIG, RACINE
from outils import controles
from outils import decouverte_sites as ds
from outils import hdx_osm, referentiel
from outils.mensuel_domaines import _controler as controler_contacts
from outils.referentiel import CHAMPS, cle_un

I = CONFIG["import_osm"]
PAYS = {"MA": "Maroc", "EG": "Égypte"}
SOURCE = "OpenStreetMap (HOT/HDX)"
_ARABE = re.compile(r"[\u0600-\u06FF]")
_NIVEAU_CONNU = re.compile(r"lyc[ée]e|coll[èe]ge|college|groupe scolaire|[ée]cole sup[ée]rieure|ecole superieure|institut|universit|facult|acad[ée]m|high school|"
                           r"secondary|preparatory|international|language|private|school|ثانو|إعداد|اعداد|معهد|جامع|كلية|للغات|دولي|خاصة|أكاديم|اكاديم", re.I)
_PRIMAIRE_PROBABLE = re.compile(r"^(?:[ée]cole|ecole|المدرس[ةه]|مدرس[ةه]|مدارس)\b|\bprimaire\b|ابتدائ|\bprimary\b|\belementary\b", re.I)


# Les contributeurs étiquettent aussi les installations des campus : cafés, toilettes, blocs, résidences, bibliothèques, départements. Mots ENTIERS seulement
# (« internat » n'est pas dans « International », « سكن » n'est pas dans « الإسكندرية »).
_INSTALLATION_TOUJOURS = re.compile(
    r"cit[ée] universitaire|r[ée]sidence universitaire|r[ée]sidence [ée]tudiante|\bpr[ée]sidence\b|maison des jeunes|exams? building|\bbloc\s*[a-z0-9]+\b|\bblock\s*[a-z0-9]+\b|\bwc\b|"
    r"\btoilet\w*|\bcaf[ée]\b|\brestaurant\b|\bcantine\b|\bcanteen\b|\bbiblioth[èe]que\b|\bm[ée]diath[èe]que\b|\blibrary\b|^mosqu\w+|\bhospital\b|\bh[ôo]pital\b|"
    r"\bclinic\w*|\bclinique\b|\badmissions? office\b|\boffice\b|\blectur\w+|\bbuilding\b|\bb[âa]timent\s+[a-z0-9]\b|^b[âa]timent\b|[-–]\s*b[âa]timent\b|\bhalls?\b|\blaborato\w+|\bamphi\w*|\bgym\w*|\bstad\w*|\bparking\b|"
    r"^salles?\b|\bsalles? de\b|^d[ée]partements?\b|^department\b|^d[ée]canat\b|^scolarit[ée]\b|^extent?ion\b|^extension\b|\bcore [a-z]\b|\bauto[- ]?[ée]cole\b|\bdriving school\b|"
    r"(?<!\w)(?:الحي الجامعي|المدينة الجامعية|مدينة الطلاب|دار الطالب|دار الطالبة|دار الشباب|مطعم|كافيتريا|كافتيريا|سكنية|سكن|رئاسة الجامعة|امتحانات|استراحة|مكتبة|المكتبة|"
    r"المكتبة المركزية|مستشفى|معمل|مختبر|قاعة|ملعب|مبنى|المبني|المبنى|المباني|المبانى|صالة|صاله|تعليم السياقة)(?!\w)|^قسم(?!\w)|^مسجد(?!\w)", re.I)
# mots ambigus : un nom d'établissement peut les contenir (« Groupe Scolaire La Résidence », « Institut Supérieur d'Administration ») : ils excluent seulement s'il n'y a PAS de mot d'enseignement
_INSTALLATION_SAUF_ENSEIGNEMENT = re.compile(r"\badministration\b|\br[ée]sidence\b|\binternat\b|\bd[ée]partement\b|\bdepartment\b|(?<!\w)(?:قسم|[إا]دار[ةه])(?!\w)", re.I)
_MATERNELLE = re.compile(r"cr[èe]che|jardin d.enfants|garderie|\bnursery\b|kindergarten|maternelle|preescolar|infantil|primaria|روضة|حضانة|رياض الأطفال", re.I)
_DISCIPLINE_SEULE = re.compile(r"^(?:هندسة|الهندسة|طب|علوم|تجارة|حقوق|آداب|صيدلة|تمريض|engineering|medicine|science|sciences|commerce|law|arts|pharmacy|nursing|education|"
                               r"lyc[ée]e|coll[èe]ge|college|[ée]cole|ecole|school|university|universit[ée]|institut|institute|faculty|facult[ée]|معهد|مدرس[ةه]|جامعة|كلية|كليه|ثانوية|إعدادية|ma3hd|madrasa)$", re.I)
_PRIMAIRE_ABREGE = re.compile(r"^(?:E\.?\s?P\.?|S\.?\s?S\.?)\s", re.I)                     # « E.P Al Qods » (école primaire), « SS Bni Hlil » (école satellite)
_ETIQUETTE = re.compile(r"[A-Za-z]?\s?\d+[A-Za-z]?")                                      # « D4 », « 10 », « B5 » : un numéro de bâtiment
_SECONDAIRE = re.compile(r"lyc[ée]e|coll[èe]ge|college|ثانوي|ثانوية|إعدادي|إعدادية", re.I)
# « École X » est presque toujours primaire, SAUF une grande école (« École Mohammadia d'Ingénieurs », « École Nationale des Sciences Appliquées »…)
_ECOLE_SUPERIEURE = re.compile(r"nationale?|normale|polytechni|ing[ée]nieur|sciences|architectur|commerce|management|gestion|param[ée]dic|appliqu|technique|technolog|tourisme|h[ôo]tel|"
                               r"mines|agronom|v[ée]t[ée]rinaire|m[ée]decine|pharmacie|droit|royale|militaire|sup[ée]rieur|superieur|\bens\b|\bemi\b|\bena\b|encg|ensa|\best\b|\bisga\b|\bhem\b|\barts\b|"
                               r"am[ée]ric|british|brit|canadi|fran[cç]ais|bilingue|trilingue|priv[ée]|infirmi|douane|formation|informatique|design|musique|music|cin[ée]ma|conservatoire|\b1337\b|logisti|transport|a[ée]ronau|aviation|maritime|cuisine|couture|coiffure|beaut[ée]|centrale|فني|صناعي|تجاري|زراعي|تكوين|معدات|تمريض|المعلمين|الوطني|العليا|العالي|للفلاح|الفلاح|للهندس|للتجار|للعلوم|التكنولوج|التطبيقي|التقني|للإعلام|للتدبير", re.I)
_SUPERIEUR_PLUS = re.compile(ds._SUPERIEUR.pattern + r"|ing[ée]nieur|architectur|param[ée]dic|appliqu|sup[ée]rieur|\bens\b|normale|centrale", re.I)
_PRIMAIRE_UNITE = re.compile(r"(?<!\w)فرعية(?!\w)|\bsecteur scolaire\b", re.I)                    # école satellite, secteur scolaire rural : des unités primaires


def _s(valeur) -> str:
    return "" if valeur is None or (isinstance(valeur, float) and valeur != valeur) else str(valeur).strip()


def _km(lat1, lon1, lat2, lon2) -> float:
    return hypot((lat1 - lat2) * 111, (lon1 - lon2) * 111 * cos(radians(lat1)))


def _coordonnees(objet) -> tuple[float, float] | None:
    try:
        lat, lon = float(objet.get("latitude")), float(objet.get("longitude"))
    except (TypeError, ValueError):
        return None
    return None if lat != lat or lon != lon else (lat, lon)


def _noms(noms: list[str]) -> tuple[str, str]:
    """(nom, nom_local) : comme dans le reste d'A1a, « nom » est le nom en lettres latines s'il existe, et « nom_local » le nom arabe."""
    latins = [n for n in noms if not _ARABE.search(n)]
    arabes = [n for n in noms if _ARABE.search(n)]
    return (latins[0] if latins else (arabes[0] if arabes else "")), (arabes[0] if latins and arabes else "")


def _type(nom: str, nom_local: str, type_osm: str, code: str = "MA") -> str:
    """
    Une faculté, un institut ou une école supérieure (même étiquetés « university » par les contributeurs) ne sont pas des universités. « college » veut dire
    COLLÈGE au Maroc (secondaire) : il n'est supérieur qu'en Égypte, et seulement si le nom ne dit pas collège ou lycée.
    """
    texte = f"{nom} {nom_local}"
    if _SUPERIEUR_PLUS.search(texte):
        return "écoles supérieures et instituts"
    if type_osm == "university" or ds._UNIVERSITE.search(texte):
        return "universités"
    if type_osm == "college":
        return "lycées et collèges" if (_SECONDAIRE.search(texte) or code == "MA") else "écoles supérieures et instituts"
    return "lycées et collèges"


def _hors_perimetre(ligne: dict) -> str:
    """Pourquoi ce lieu n'est pas un établissement à enregistrer ('' s'il l'est) : numéro de bâtiment, installation de campus, école primaire abrégée ou probable."""
    nom, noms, texte = ligne["nom"].strip(), ligne["noms"], " ".join(ligne["noms"])
    if len(nom) <= 2 or _ETIQUETTE.fullmatch(nom):
        return "nom trop court ou simple numéro de bâtiment"
    if _DISCIPLINE_SEULE.fullmatch(nom):
        return "nom trop court ou générique (un département, ou juste « Collège », « معهد »)"
    if _INSTALLATION_TOUJOURS.search(texte) or (_INSTALLATION_SAUF_ENSEIGNEMENT.search(texte) and not _NIVEAU_CONNU.search(texte)):
        return "installation d'un campus ou d'un site (logement, restauration, bâtiment…)"
    if _MATERNELLE.search(texte) and not _SECONDAIRE.search(texte):
        return "maternelle, crèche ou école primaire en une autre langue"
    if any(_PRIMAIRE_ABREGE.search(n) or _PRIMAIRE_UNITE.search(n) for n in noms) and not _NIVEAU_CONNU.search(texte):
        return "école primaire (abréviation E.P ou S.S, école satellite, secteur scolaire)"
    if _primaire_probable(noms, ligne["type_osm"]):
        return "école primaire probable (le nom ne dit aucun niveau)"
    return ""


def _niveau(nom: str, nom_local: str, type_: str) -> str:
    """« supérieur », « secondaire ou mixte » (le nom dit lycée, collège, groupe scolaire, privé, international…) ou « inconnu » (un nom de village seul : probablement primaire)."""
    if type_ in ("universités", "écoles supérieures et instituts"):
        return "supérieur"
    texte = f"{nom} {nom_local}"
    return "secondaire ou mixte" if (_SECONDAIRE.search(texte) or _NIVEAU_CONNU.search(texte) or _ECOLE_SUPERIEURE.search(texte)) else "inconnu"


def _primaire_probable(noms: list[str], type_osm: str) -> bool:
    """Une école dont AUCUN nom ne dit le niveau et qui s'appelle « École X » ou « مدرسة X » est presque toujours une école primaire (hors périmètre)."""
    if type_osm in ("university", "college"):
        return False
    texte = " ".join(noms)
    return not (_NIVEAU_CONNU.search(texte) or _ECOLE_SUPERIEURE.search(texte)) and bool(_PRIMAIRE_PROBABLE.search(texte))


def _ligne(r: dict, code: str) -> dict:
    noms = [n for n in r["noms"] if n]
    nom, nom_local = _noms([n for n in (r.get("noms_reels") or noms) if n])                  # jamais la translittération fabriquée (« mdrs@ l`ndlyb »)
    commune, province = _s(r.get("commune")), _s(r.get("province"))
    coord = _coordonnees(r)
    return {"osm_id": _s(r["osm_id"]), "nom": nom, "nom_local": nom_local, "noms": noms, "type_osm": _s(r.get("type_osm")), "type": _type(nom, nom_local, _s(r.get("type_osm")), code), "niveau": _niveau(nom, nom_local, _type(nom, nom_local, _s(r.get("type_osm")), code)),
            "pays": _s(r["pays"]), "code": code, "region": _s(r.get("region")), "departement": province, "province": province, "commune": commune, "ville": commune or province,
            "adresse": _s(r.get("adresse")), "latitude": coord[0] if coord else "", "longitude": coord[1] if coord else "",
            "site_web": "", "email": "", "telephone": "", "source_email": ""}


def _dedoublonner(lignes: list[dict], metres: float) -> tuple[list[dict], list[dict]]:
    """
    Le même établissement cartographié deux fois (un point et le contour du bâtiment, ou deux bâtiments d'un même campus) : le premier est gardé. Même nom à moins
    de `metres` mètres, ou même nom dans la MÊME commune à moins de 3 km. Deux communes différentes : deux établissements.
    """
    gardes, doublons, vus = [], [], {}
    for ligne in lignes:
        cle, coord = cle_un(ligne["nom"]), _coordonnees(ligne)
        if coord and any(_km(*coord, *autre) * 1000 <= metres or (commune and commune == ligne["commune"] and _km(*coord, *autre) <= 3) for autre, commune in vus.get(cle, [])):
            doublons.append(ligne)
            continue
        if coord:
            vus.setdefault(cle, []).append((coord, ligne["commune"]))
        gardes.append(ligne)
    return gardes, doublons


def _proche(doc: dict, ligne: dict, dmax_km: float) -> bool:
    a, b = _coordonnees(doc), _coordonnees(ligne)
    return True if not (a and b) else _km(*a, *b) <= dmax_km


def _apparier(existants: list[dict], lignes: list[dict]) -> dict[int, tuple[dict, str]]:
    """{indice de la ligne : (établissement déjà en base, méthode)}. Par identifiant OpenStreetMap, puis par nom UNIQUE (jamais au hasard)."""
    resultats: dict[int, tuple[dict, str]] = {}
    par_osm = {l["osm_id"]: i for i, l in enumerate(lignes)}
    sans_id = []
    for doc in existants:
        i = par_osm.get(_s(doc.get("osm_id")))
        if doc.get("osm_id") and i is not None:
            resultats[i] = (doc, "identifiant OpenStreetMap")
        elif not doc.get("osm_id"):
            sans_id.append(doc)
    cles, positions = [], []
    for i, l in enumerate(lignes):
        if i in resultats:
            continue
        for nom in l["noms"]:
            cle = cle_un(nom)
            if len(cle.split()) >= 2:
                cles.append(cle)
                positions.append(i)
    candidats = {}
    for doc in sans_id:
        trouves = set()
        for cle in {cle_un(doc.get("nom", "")), cle_un(doc.get("nom_local", ""))} - {""}:
            if len(cle.split()) < 2:
                continue
            for _, _, pos in process.extract(cle, cles, scorer=fuzz.token_sort_ratio, score_cutoff=I["seuil_nom"], limit=5):
                if _proche(doc, lignes[positions[pos]], I["distance_max_km"]):
                    trouves.add(positions[pos])
        if len(trouves) == 1:
            candidats[doc["_id"]] = (doc, next(iter(trouves)))
    revendications = Counter(i for _, i in candidats.values())
    for doc, i in candidats.values():
        if revendications[i] == 1:                                   # un lieu revendiqué par deux établissements = ambigu
            resultats[i] = (doc, "nom")
    return resultats


def _contacts_etat(dossier: Path) -> dict[str, dict]:
    """Sites et contacts déjà trouvés pour des lieux OpenStreetMap par outils/collecte_osm : {identifiant OSM : {...}}. L'adresse choisie passe les contrôles du projet."""
    fichier = Path(dossier) / "etat.jsonl"
    trouves = {}
    if not fichier.exists():
        return trouves
    for ligne in fichier.read_text(encoding="utf-8").splitlines():
        try:
            e = json.loads(ligne)
        except ValueError:
            continue                                                 # ligne coupée par un arrêt brutal
        site = e.get("site_web") or ""
        if not site:
            continue
        domaine = re.sub(r"^www\.", "", re.sub(r"^https?://", "", site).split("/")[0].lower())
        emails = [m for m in e.get("emails") or [] if ds.meme_famille(m.partition("@")[2], domaine) and not controles.controler_email(m, site)[1]]
        trouves[e["osm_id"]] = {"site_web": site, "email": emails[0] if emails else "", "telephone": (e.get("telephones") or [""])[0],
                                "source_email": e.get("source_email") or "" if emails else ""}
    return trouves


def _identifiant(osm_id: str) -> str:
    return CONFIG["decouverte"]["prefixe_identifiant"] + hashlib.sha1(f"osm|{osm_id}".encode()).hexdigest()[:8].upper()


def _document(ligne: dict, maintenant: str) -> dict:
    v1 = cle_un(ligne["pays"]) in {cle_un(p) for p in CONFIG["monde"]["pays_version_1"]}
    return {"_id": _identifiant(ligne["osm_id"]), "uai": _identifiant(ligne["osm_id"]), **{c: "" for c in CHAMPS},
            "nom": ligne["nom"], "nom_local": ligne["nom_local"], "type": ligne["type"], "niveau": ligne["niveau"], "type_osm": ligne["type_osm"], "type_source": "OpenStreetMap", "ville": ligne["ville"], "departement": ligne["departement"],
            "region": ligne["region"], "province": ligne["province"], "commune": ligne["commune"], "adresse": ligne["adresse"], "pays": ligne["pays"],
            "telephone": ligne["telephone"], "email": ligne["email"], "source_email": ligne["source_email"], "site_web": ligne["site_web"],
            "latitude": ligne["latitude"], "longitude": ligne["longitude"], "osm_id": ligne["osm_id"], "noms_osm": ligne["noms"], "licence": hdx_osm.LICENCE,
            "sources": SOURCE, "origine": f"{SOURCE} (monde)", "dans_perimetre": False, "perimetre_v1": v1, "present_dans_sources": True,
            "cle_nom": cle_un(ligne["nom"]), "cle_ville": cle_un(ligne["ville"]),
            "verification": {"par": [SOURCE], "date": maintenant, "origine": f"{SOURCE} (monde)"},
            "date_premiere_vue": maintenant, "date_creation": maintenant, "date_mise_a_jour": maintenant}


def _completer(col, doc: dict, ligne: dict, maintenant: str, simulation: bool) -> bool:
    """Complète les champs VIDES de l'établissement déjà connu. Ne remplace jamais une valeur existante."""
    ajouts = {c: ligne[c] for c in ("osm_id", "latitude", "longitude", "ville", "departement", "region", "province", "commune", "nom_local", "adresse",
                                    "site_web", "email", "telephone", "source_email") if ligne[c] != "" and not doc.get(c)}
    if not doc.get("noms_osm"):                                                                    # les fiches créées avant cette version n'ont pas gardé tous les noms
        ajouts["noms_osm"] = ligne["noms"]
    if not doc.get("licence"):
        ajouts["licence"] = hdx_osm.LICENCE
    if "OpenStreetMap" not in _s(doc.get("sources")):
        ajouts["sources"] = (_s(doc.get("sources")) + " + " if doc.get("sources") else "") + SOURCE
    if ajouts and not simulation:
        col.update_one({"_id": doc["_id"]}, {"$set": {**ajouts, "date_mise_a_jour": maintenant}})
    return bool(ajouts)


def _retirer_hors_perimetre(col, simulation: bool, dossier: Path | None = None) -> int:
    """
    Reprend les établissements créés par CET import (aucune autre source) que les règles d'aujourd'hui écartent : une règle améliorée nettoie ainsi ce qui a
    été enregistré avant elle. Les valeurs sont sauvegardées en JSON avant tout retrait. Un établissement complété par une autre source n'est jamais touché.
    """
    a_retirer = []
    for d in col.find({"origine": f"{SOURCE} (monde)", "sources": SOURCE}):
        noms = d.get("noms_osm") or [n for n in (d.get("nom"), d.get("nom_local")) if n]          # tous les noms d'origine : le même jugement que l'import
        if _hors_perimetre({"nom": _s(d.get("nom")), "noms": noms, "type_osm": _s(d.get("type_osm"))}):
            a_retirer.append(d)
    if a_retirer and not simulation:
        dossier = dossier or RACINE / "donnees" / "sauvegardes"
        dossier.mkdir(parents=True, exist_ok=True)
        (dossier / f"retrait_osm_{datetime.now():%Y%m%d_%H%M}.json").write_text(json.dumps(a_retirer, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        for d in a_retirer:
            col.delete_one({"_id": d["_id"]})
    return len(a_retirer)


def annuler(col, dossier: Path | None = None) -> int:
    """
    ANNULE l'import : retire de la base les établissements créés par cet import et par lui seul (aucune autre source), après les avoir sauvegardés en JSON.
    Les établissements déjà connus que l'import avait seulement complétés restent, avec leurs champs complétés.
    """
    docs = list(col.find({"origine": f"{SOURCE} (monde)", "sources": SOURCE}))
    if docs:
        dossier = dossier or RACINE / "donnees" / "sauvegardes"
        dossier.mkdir(parents=True, exist_ok=True)
        (dossier / f"annulation_osm_{datetime.now():%Y%m%d_%H%M}.json").write_text(json.dumps(docs, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        col.delete_many({"_id": {"$in": [d["_id"] for d in docs]}})
    return len(docs)


def lancer(simulation: bool = False, pays: list[str] | None = None, dossier_export: Path | None = None, excel: bool = True,
           dossier_etat: Path | None = None, charger=None, dossier_sauvegarde: Path | None = None) -> dict:
    charger = charger or hdx_osm.charger
    col = referentiel.collection()
    maintenant = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rapport = {"date": maintenant, "simulation": simulation, "pays": {}, "ecartes": [], "rapproches": [], "nouveaux": [], "completes": 0, "reconnus": 0, "fichier": "", "retires": 0}
    contacts = _contacts_etat(dossier_etat or RACINE / I["dossier_etat"])
    for code in pays or I["pays"]:
        nom_pays = PAYS[code]
        brut = charger(code)
        lignes = [_ligne(r, code) for r in brut.to_dict("records")]
        retenues = []
        for ligne in lignes:
            raison = _hors_perimetre(ligne)
            if raison:
                rapport["ecartes"].append({"nom": ligne["nom"], "pays": nom_pays, "osm_id": ligne["osm_id"], "raison": raison})
            else:
                retenues.append(ligne)
        retenues, doublons = _dedoublonner(retenues, I["doublon_interne_m"])
        rapport["ecartes"] += [{"nom": d["nom"], "pays": nom_pays, "osm_id": d["osm_id"], "raison": "déjà cartographié (même nom, même lieu)"} for d in doublons]
        for ligne in retenues:
            ligne.update(contacts.get(ligne["osm_id"], {}))
        controler_contacts([l for l in retenues if l["site_web"] or l["email"] or l["telephone"]])
        existants = list(col.find({"pays": nom_pays}, {"nom": 1, "nom_local": 1, "osm_id": 1, "latitude": 1, "longitude": 1, "sources": 1, "ville": 1, "departement": 1,
                                                       "region": 1, "province": 1, "commune": 1, "adresse": 1, "licence": 1, "site_web": 1, "email": 1, "telephone": 1,
                                                       "source_email": 1, "noms_osm": 1}))
        appariees = _apparier(existants, retenues)
        nouveaux = []
        for i, ligne in enumerate(retenues):
            if i in appariees:
                doc, methode = appariees[i]
                rapport["rapproches"].append({"etablissement_en_base": doc.get("nom", ""), "lieu_osm": ligne["nom"], "pays": nom_pays, "methode": methode})
                if _completer(col, doc, ligne, maintenant, simulation):
                    rapport["completes"] += 1
                else:
                    rapport["reconnus"] += 1
            else:
                nouveaux.append(ligne)
        if nouveaux and not simulation:
            for debut in range(0, len(nouveaux), 500):
                col.insert_many([_document(l, maintenant) for l in nouveaux[debut:debut + 500]])
        rapport["nouveaux"] += nouveaux
        rapport["pays"][nom_pays] = {"lus": len(brut), "retenus": len(retenues), "nouveaux": len(nouveaux), "rapproches": len(appariees)}
    rapport["retires"] = _retirer_hors_perimetre(col, simulation, dossier_sauvegarde)
    if excel:
        dossier = dossier_export or RACINE / "donnees" / "exports"
        dossier.mkdir(parents=True, exist_ok=True)
        chemin = dossier / f"import_osm_{datetime.now():%Y%m%d_%H%M}.xlsx"
        colonnes = ["nom", "nom_local", "type", "niveau", "pays", "region", "province", "commune", "latitude", "longitude", "osm_id", "site_web", "email", "telephone"]
        with pd.ExcelWriter(chemin) as ecrivain:
            pd.DataFrame(rapport["nouveaux"], columns=colonnes).to_excel(ecrivain, sheet_name="Nouveaux", index=False)
            pd.DataFrame(rapport["rapproches"], columns=["etablissement_en_base", "lieu_osm", "pays", "methode"]).to_excel(ecrivain, sheet_name="Rapprochés", index=False)
            pd.DataFrame(rapport["ecartes"], columns=["nom", "pays", "osm_id", "raison"]).to_excel(ecrivain, sheet_name="Écartés", index=False)
        try:
            rapport["fichier"] = chemin.relative_to(RACINE).as_posix()
        except ValueError:
            rapport["fichier"] = str(chemin)
    return rapport


def texte(rapport: dict) -> str:
    lignes = [f"RAPPORT – établissements OpenStreetMap du Maroc et d'Égypte – {rapport['date'][:10]}" + (" (SIMULATION : rien n'a été enregistré)" if rapport["simulation"] else "")]
    for pays, s in rapport["pays"].items():
        lignes.append(f"  {pays} : {s['lus']} lieux lus · {s['retenus']} retenus · {s['rapproches']} déjà en base · {s['nouveaux']} nouveaux")
    raisons = Counter(e["raison"].split(" (")[0] for e in rapport["ecartes"])
    lignes.append("  Écartés : " + (" · ".join(f"{r} {n}" for r, n in raisons.items()) if raisons else "aucun"))
    for debut, libelle in (("école primaire", "écoles primaires"), ("installation", "installations de campus"), ("nom trop court", "noms trop courts"), ("maternelle", "maternelles et crèches")):
        exemples = [e["nom"] for e in rapport["ecartes"] if e["raison"].startswith(debut)][:6]
        if exemples:
            lignes.append(f"    exemples de {libelle} écartés : " + " · ".join(exemples))
    methodes = Counter(r["methode"] for r in rapport["rapproches"])
    lignes.append(f"  Rapprochés d'établissements déjà en base : {sum(methodes.values())} ({' · '.join(f'{m} {n}' for m, n in methodes.items()) or 'aucun'}) dont {rapport['completes']} complétés")
    nouveaux = rapport["nouveaux"]
    lignes.append(f"  Nouveaux établissements : {len(nouveaux)} (dont {sum(1 for l in nouveaux if l['site_web'])} avec un site, {sum(1 for l in nouveaux if l['email'])} avec un email, "
                  f"{sum(1 for l in nouveaux if l['telephone'])} avec un téléphone)")
    types = Counter(l["type"] for l in nouveaux)
    lignes.append("    par type : " + (" · ".join(f"{t} {n}" for t, n in types.items()) if types else "aucun"))
    niveaux = Counter(l["niveau"] for l in nouveaux)
    lignes.append("    par niveau : " + (" · ".join(f"{k} {n}" for k, n in niveaux.items()) if niveaux else "aucun") + "  (« inconnu » : un nom de village seul, probablement primaire)")
    if rapport["retires"]:
        lignes.append(f"  Établissements OpenStreetMap déjà en base que les règles d'aujourd'hui écartent : {rapport['retires']} {'à retirer' if rapport['simulation'] else 'retirés (sauvegarde dans donnees/sauvegardes)'}")
    if rapport["fichier"]:
        lignes.append(f"  Fichier Excel (dans le dossier du projet) : {rapport['fichier']}")
    return "\n".join(lignes)


def bilan() -> str:
    """Ce que la base contient grâce à OpenStreetMap. Ne lit que la base."""
    col = referentiel.collection()
    filtre = {"sources": {"$regex": "OpenStreetMap"}}
    total = col.count_documents(filtre)
    lignes = [f"BILAN – établissements issus d'OpenStreetMap (HDX ou listes de villes) : {total}"]
    if total:
        lignes.append("  par pays : " + " · ".join(f"{p} {col.count_documents({**filtre, 'pays': p})}" for p in PAYS.values()))
        lignes.append("  par type : " + " · ".join(f"{t} {col.count_documents({**filtre, 'type': t})}" for t in ("universités", "écoles supérieures et instituts", "lycées et collèges")))
        rempli = {"$nin": ["", None]}                                                    # un champ absent ou vide n'est pas rempli
        lignes.append(f"  avec des coordonnées : {col.count_documents({**filtre, 'latitude': rempli})} · avec une province : {col.count_documents({**filtre, 'departement': rempli})} · "
                      f"avec un site : {col.count_documents({**filtre, 'site_web': rempli})} · avec un email : {col.count_documents({**filtre, 'email': rempli})} · "
                      f"avec un téléphone : {col.count_documents({**filtre, 'telephone': rempli})}")
    tous = col.count_documents({"perimetre_v1": True, "dans_perimetre": False})
    lignes.append(f"  TOUTE la base Égypte et Maroc (version 1) : {tous} établissements")
    return "\n".join(lignes)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Enregistre dans MongoDB les établissements OpenStreetMap du Maroc et d'Égypte (export HOT/HDX).")
    parser.add_argument("--simulation", action="store_true", help="ne rien enregistrer")
    parser.add_argument("--pays", nargs="+", choices=list(PAYS), help="un seul pays (par défaut : les deux)")
    parser.add_argument("--bilan", action="store_true", help="afficher ce que la base contient grâce à OpenStreetMap, sans rien lire ni écrire")
    parser.add_argument("--annuler", action="store_true", help="ANNULER l'import : retirer les établissements créés par lui (sauvegarde JSON d'abord). Demande --confirmer")
    parser.add_argument("--confirmer", action="store_true", help="confirme --annuler")
    args = parser.parse_args()
    if args.bilan:
        raise SystemExit(print(bilan()))
    if args.annuler:
        raise SystemExit(print(f"{annuler(referentiel.collection())} établissements retirés (sauvegarde dans donnees/sauvegardes)." if args.confirmer
                               else "Pour annuler l'import, relancez avec --annuler --confirmer (les valeurs retirées sont sauvegardées d'abord)."))
    from outils import affichage                                    # l'arabe s'affiche à l'endroit dans le terminal
    print(affichage.pour_terminal(texte(lancer(simulation=args.simulation, pays=args.pays))))
