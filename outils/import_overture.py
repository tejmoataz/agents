"""
Overture Maps (lieux) pour le Maroc et l'Égypte : téléphones, sites web et emails d'établissements d'enseignement. GRATUIT, sans clé ni carte bancaire
(licence CDLA Permissive 2.0 ou Apache 2.0 selon la source : les données peuvent être gardées). Rang 3 comme OpenStreetMap : jamais au-dessus d'une liste
officielle ni du site de l'établissement (outils/fusion_officielle.py : rang_source).

    python -m outils.import_overture --simulation       -> télécharge (par tuiles gardées sur disque), compare à la base, écrit un Excel, n'écrit RIEN dans la base
    python -m outils.import_overture                    -> complète les établissements connus et crée ceux qui manquent
    python -m outils.import_overture --pays MA          -> un seul pays
    python -m outils.import_overture --limite-tuiles 3  -> premier essai (3 tuiles par pays)

Le pays est lu par tuiles de 2 degrés, gardées dans donnees/cache/overture : un arrêt (Ctrl+C) ou une coupure ne perd rien, la relance reprend aux tuiles
manquantes. Un lieu d'Overture est le MÊME établissement qu'une fiche en base s'il a le même site web, ou s'il est tout près (40 m) avec un nom compatible,
ou à moins de 150 m avec un nom assez proche ; un nom qui correspond à plusieurs fiches n'est jamais rapproché au hasard. Seuls les établissements
d'enseignement sont gardés : catégorie sûre (lycée, collège, université…) ou catégorie vague avec un nom d'établissement ; écartés : écoles de langues,
soutien scolaire, auto-écoles, bibliothèques, hôpitaux, clubs, maternelles, écoles primaires. Confiance d'Overture minimale : config import_overture.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import time
from collections import Counter
from datetime import datetime, timezone
from math import ceil
from pathlib import Path

import numpy as np
import pandas as pd
from rapidfuzz import fuzz

from config import CONFIG, RACINE
from outils import import_osm, overture, referentiel
from outils.fusion_officielle import _appliquer
from outils.mensuel_domaines import _controler as controler_contacts
from outils.referentiel import CHAMPS, cle_un

O = CONFIG["import_overture"]
PAYS = {"MA": "Maroc", "EG": "Égypte"}
SOURCE = "Overture Maps"
_EXCLURE = re.compile(O["exclure_nom"], re.I)
_NOM_ETAB = re.compile(r"[ée]cole|ecole|lyc[ée]e|coll[èe]ge|college|school|universit|facult|institut|معهد|مدرس|مدارس|جامع|كلي[ةه]|ثانو|إعداد|اعداد|groupe scolaire|complexe scolaire|\bens\b|encg|ensa|\best\b|\bemi\b|\bisga\b|\bhem\b", re.I)
# Pays voisins : les rectangles de recherche débordent (Canaries, Algérie, Israël, Gaza, Jordanie, Arabie…). Le téléphone d'un autre pays ou le pays de l'adresse
# écartent un lieu ; sans téléphone, des zones approximatives (la position seule ne suffit pas toujours : à la frontière, quelques lieux peuvent rester).
INDICATIF = {"MA": "212", "EG": "20"}
_CONTACTS = ("telephone", "email", "site_web", "adresse", "nom_local")             # ce qu'Overture peut ajouter à une fiche déjà connue


def _s(v) -> str:
    return "" if v is None or (isinstance(v, float) and v != v) else str(v).strip()


# ---------------------------------------------------------------------------
# Téléchargement par tuiles, reprenable
# ---------------------------------------------------------------------------
def tuiles(bbox: list[float], pas: float) -> list[tuple[float, float, float, float]]:
    ouest, sud, est, nord = bbox
    return [(round(x, 4), round(y, 4), round(min(x + pas, est), 4), round(min(y + pas, nord), 4))
            for x in np.arange(ouest, est, pas) for y in np.arange(sud, nord, pas)]


def telecharger_pays(code: str, limite_tuiles: int | None = None, dossier: Path | None = None, lire=None, afficher=print) -> tuple[pd.DataFrame, list]:
    """(lieux d'enseignement du pays, tuiles en échec). Chaque tuile réussie est gardée sur disque et n'est jamais retéléchargée."""
    lire = lire or overture.telecharger
    dossier = dossier or RACINE / O["dossier_cache"]
    dossier.mkdir(parents=True, exist_ok=True)
    liste = tuiles(O["zones"][code], O["tuile_deg"])
    morceaux, echecs = [], []
    for i, t in enumerate(liste[:limite_tuiles] if limite_tuiles else liste, 1):
        fichier = dossier / f"{code}_{t[0]}_{t[1]}_{t[2]}_{t[3]}.csv"
        if fichier.exists():
            morceaux.append(pd.read_csv(fichier, dtype=str, keep_default_na=False))
            continue
        try:
            debut = time.time()
            lot = lire(t)
        except Exception as e:                                       # une tuile en échec n'arrête pas les autres
            echecs.append((t, f"{type(e).__name__}: {str(e)[:120]}"))
            continue
        lot.to_csv(fichier, index=False, encoding="utf-8")           # écrit seulement si la tuile a été lue en entier
        morceaux.append(lot.astype(str).replace({"nan": "", "None": ""}))
        afficher(f"  {code} tuile {i}/{len(liste)} : {len(lot)} lieux en {round(time.time() - debut)} s", flush=True)
    d = pd.concat(morceaux, ignore_index=True) if morceaux else pd.DataFrame(columns=overture.COLONNES)
    return d.drop_duplicates(subset=["overture_id"]).reset_index(drop=True), echecs


# ---------------------------------------------------------------------------
# Filtrage et préparation
# ---------------------------------------------------------------------------
def hors_pays(r: dict, code: str) -> str:
    """Raison pour laquelle le lieu n'est pas dans le pays ('' s'il l'est ou si rien ne dit le contraire)."""
    pays = _s(r.get("pays_code")).upper()
    if pays and pays != code:
        return f"adresse d'un autre pays ({pays})"
    tel = re.sub(r"\D", "", _s(r.get("telephone")).split(".")[0])
    if _s(r.get("telephone")).startswith("+") and not tel.startswith(INDICATIF[code]):
        return "téléphone d'un autre pays"
    try:
        lat, lon = float(r["latitude"]), float(r["longitude"])
    except (TypeError, ValueError):
        return ""
    if code == "MA":
        if 27.0 <= lat <= 29.6 and lon < -13.2:
            return "îles Canaries (Espagne)"
        if lon > -1.1 and lat > 30 or (lat < 27.7 and lon > -8.7):
            return "Algérie"
    else:
        est = 34.95 if lat < 29.5 else (34.95 - (lat - 29.5) * (34.95 - 34.23) / 1.8 if lat < 31.3 else 34.23)
        if lat >= 29.0 and lon > est:
            return "Israël, Gaza, Jordanie ou Arabie saoudite"
        if lat >= 22.5 and lon > 35.0:
            return "Arabie saoudite"
        if lon < 24.9:
            return "Libye"
    return ""


def _raison_ecart(r: dict, code: str = "MA") -> str:
    """'' si le lieu est un établissement d'enseignement à garder ; sinon la raison."""
    etranger = hors_pays(r, code)
    if etranger:
        return etranger
    noms = [n for n in (r["nom"], r["nom_en"], r["nom_ar"]) if n]
    texte = " ".join(noms)
    cat = _s(r["categorie"]).lower()
    try:
        if float(r["confiance"] or 0) < O["confiance_min"]:
            return "confiance trop basse"
    except ValueError:
        return "confiance illisible"
    if _EXCLURE.search(texte) or _EXCLURE.search(cat):
        return "pas un établissement scolaire (langues, soutien, auto-école, bibliothèque, santé, sport, maternelle…)"
    # Overture se trompe de catégorie (« Show Room furniture » étiqueté lycée) : le NOM doit toujours dire école, lycée, université, institut…
    if not _NOM_ETAB.search(texte) or (cat not in O["categories_sures"] and cat not in O["categories_a_confirmer"]):
        return "catégorie ou nom qui n'est pas celui d'un établissement"
    type_osm = "university" if "university" in cat or "college" in cat else cat
    raison = import_osm._hors_perimetre({"nom": noms[0] if noms else "", "noms": noms, "type_osm": type_osm})
    return raison


def preparer(brut: pd.DataFrame, code: str) -> tuple[list[dict], Counter]:
    lignes, ecarts = [], Counter()
    for r in brut.to_dict("records"):
        raison = _raison_ecart(r, code)
        if raison:
            ecarts[raison.split(" (")[0]] += 1
            continue
        nom, nom_local = import_osm._noms([n for n in (r["nom"], r["nom_en"], r["nom_ar"]) if n])
        type_ = import_osm._type(nom, nom_local, "university" if "university" in _s(r["categorie"]).lower() else "", code)
        try:
            lat, lon = float(r["latitude"]), float(r["longitude"])
        except ValueError:
            lat = lon = float("nan")
        lignes.append({"overture_id": r["overture_id"], "nom": nom, "nom_local": nom_local, "type": type_, "niveau": import_osm._niveau(nom, nom_local, type_),
                       "categorie": r["categorie"], "adresse": r["adresse"], "telephone": r["telephone"], "email": r["email"], "site_web": r["site_web"],
                       "latitude": lat, "longitude": lon, "pays": PAYS[code], "code": code, "confiance": float(r["confiance"] or 0), "ville": "", "source_email": ""})
    return lignes, ecarts


def dedoublonner(lignes: list[dict]) -> tuple[list[dict], int]:
    """Le même établissement listé plusieurs fois par Overture : même nom + même téléphone, ou même nom à moins de 3 km. Le mieux noté (confiance, contacts) est gardé."""
    def poids(l):
        return (l["confiance"], sum(1 for c in ("telephone", "email", "site_web") if l[c]))
    gardes, vus = [], {}
    for l in sorted(lignes, key=poids, reverse=True):
        cle = cle_un(l["nom"]) or cle_un(l["nom_local"])
        doublon = False
        for autre in vus.get(cle, []):
            proche = (l["latitude"] == l["latitude"] and autre["latitude"] == autre["latitude"]
                      and np.hypot((l["latitude"] - autre["latitude"]) * 111.32, (l["longitude"] - autre["longitude"]) * 111.32 * np.cos(np.radians(l["latitude"]))) <= 3)
            if proche or (l["telephone"] and l["telephone"] == autre["telephone"]):
                doublon = True
                break
        if not doublon:
            vus.setdefault(cle, []).append(l)
            gardes.append(l)
    return gardes, len(lignes) - len(gardes)


# ---------------------------------------------------------------------------
# Rapprochement avec la base
# ---------------------------------------------------------------------------
def _domaine(url: str) -> str:
    return re.sub(r"^www\.", "", re.sub(r"^https?://", "", _s(url).lower()).split("/")[0])


def _ressemblance(ligne: dict, doc: dict) -> int:
    a = {cle_un(x) for x in (ligne["nom"], ligne["nom_local"]) if x} - {""}
    b = {cle_un(x) for x in (doc.get("nom"), doc.get("nom_local")) if x} | {cle_un(x) for x in doc.get("noms_osm") or []}
    return max((fuzz.token_sort_ratio(x, y) for x in a for y in b if y), default=0)


def apparier(existants: list[dict], lignes: list[dict]) -> dict[int, tuple[dict, str]]:
    """{indice de la ligne : (fiche en base, méthode)}. Site identique, puis position + nom, puis nom seul pour les fiches sans coordonnées (jamais au hasard)."""
    resultat: dict[int, tuple[dict, str]] = {}
    par_domaine = {}
    for d in existants:
        dom = _domaine(d.get("site_web", ""))
        if dom:
            par_domaine.setdefault(dom, []).append(d)
    avec_position = [d for d in existants if _valide(d)]
    lat_ex = np.array([float(d["latitude"]) for d in avec_position])          # numpy seul : pas de scikit-learn (certains postes Windows bloquent ses bibliothèques)
    lon_ex = np.array([float(d["longitude"]) for d in avec_position])
    sans_position = [d for d in existants if not _valide(d)]
    for i, l in enumerate(lignes):
        dom = _domaine(l["site_web"])
        if dom and len(par_domaine.get(dom, [])) == 1:
            resultat[i] = (par_domaine[dom][0], "site web")
            continue
        if len(avec_position) and l["latitude"] == l["latitude"]:
            dist_m = np.hypot((lat_ex - l["latitude"]) * 111_320, (lon_ex - l["longitude"]) * 111_320 * np.cos(np.radians(l["latitude"])))
            meilleur = None
            for j in np.where(dist_m <= O["rayon_m"])[0]:
                dist = dist_m[j]
                d, ress = avec_position[j], _ressemblance(l, avec_position[j])
                if (dist <= O["proche_m"] and ress >= 40) or ress >= O["seuil_nom"]:
                    if meilleur is None or dist < meilleur[0]:
                        meilleur = (dist, d)
            if meilleur:
                resultat[i] = (meilleur[1], "position et nom")
                continue
        proches = [d for d in sans_position if _ressemblance(l, d) >= O["seuil_nom_sans_position"]]
        if len(proches) == 1 and len(cle_un(l["nom"]).split()) >= 2:
            resultat[i] = (proches[0], "nom")
    return resultat


def _valide(d: dict) -> bool:
    try:
        return float(d.get("latitude")) == float(d.get("latitude")) and float(d.get("longitude")) == float(d.get("longitude"))
    except (TypeError, ValueError):
        return False


def _identifiant(overture_id: str) -> str:
    return CONFIG["decouverte"]["prefixe_identifiant"] + hashlib.sha1(f"overture|{overture_id}".encode()).hexdigest()[:8].upper()


def _document(l: dict, maintenant: str) -> dict:
    v1 = cle_un(l["pays"]) in {cle_un(p) for p in CONFIG["monde"]["pays_version_1"]}
    ident = _identifiant(l["overture_id"])
    champs = {c: l[c] for c in ("nom", "nom_local", "type", "adresse", "telephone", "email", "site_web") if _s(l[c])}
    return {"_id": ident, "uai": ident, **{c: "" for c in CHAMPS}, **champs, "niveau": l["niveau"], "type_source": f"Overture Maps ({l['categorie'] or 'lieu'})",
            "ville": "", "pays": l["pays"], "latitude": l["latitude"] if l["latitude"] == l["latitude"] else "", "longitude": l["longitude"] if l["longitude"] == l["longitude"] else "",
            "overture_id": l["overture_id"], "confiance_overture": l["confiance"], "licence": O["licence"], "sources": SOURCE, "origine": f"{SOURCE} (monde)",
            "dans_perimetre": False, "perimetre_v1": v1, "present_dans_sources": True, "cle_nom": cle_un(l["nom"]), "cle_ville": "",
            "champs_source": {c: SOURCE for c in champs}, "verification": {"par": [SOURCE], "date": maintenant, "origine": f"{SOURCE} (monde)"},
            "date_premiere_vue": maintenant, "date_creation": maintenant, "date_mise_a_jour": maintenant}


def lancer(simulation: bool = True, pays: list[str] | None = None, limite_tuiles: int | None = None, col=None, charger=None, dossier_export: Path | None = None,
           excel: bool = True, afficher=print) -> dict:
    col = col if col is not None else referentiel.collection()
    charger = charger or telecharger_pays
    maintenant = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rapport = {"date": maintenant, "simulation": simulation, "pays": {}, "ecarts": Counter(), "nouveaux": [], "completes": [], "identiques": 0, "echecs": [], "fichier": "",
               "retires": Counter()}
    for code in pays or list(PAYS):
        brut, echecs = charger(code, limite_tuiles)
        rapport["echecs"] += [(code, t, e) for t, e in echecs]
        lignes, ecarts = preparer(brut, code)
        lignes, nb_doublons = dedoublonner(lignes)
        ecarts["même établissement listé plusieurs fois"] += nb_doublons
        rapport["ecarts"].update(ecarts)
        rapport["retires"].update(controler_contacts(lignes))              # numéros, emails et sites faux, personnels ou partagés : retirés
        existants = list(col.find({"pays": PAYS[code]}))
        trouves = apparier(existants, lignes)
        nouveaux = []
        for i, l in enumerate(lignes):
            if i in trouves:
                doc, methode = trouves[i]
                changes = _appliquer(col, doc, {c: l[c] for c in _CONTACTS if _s(l[c])}, SOURCE, maintenant, simulation)
                if changes:
                    rapport["completes"].append({"etablissement": doc.get("nom") or doc.get("nom_local"), "pays": PAYS[code], "methode": methode,
                                                 "champs": ", ".join(f"{c}: {_s(a) or '∅'} → {_s(b)}" for c, (a, b) in changes.items())})
                else:
                    rapport["identiques"] += 1
            else:
                nouveaux.append(l)
        if nouveaux and not simulation:
            deja = {d["_id"] for d in col.find({"_id": {"$in": [_identifiant(l["overture_id"]) for l in nouveaux]}}, {"_id": 1})}      # relance : rien n'est recréé
            docs = [_document(l, maintenant) for l in nouveaux if _identifiant(l["overture_id"]) not in deja]
            for debut in range(0, len(docs), 500):
                col.insert_many(docs[debut:debut + 500])
        rapport["nouveaux"] += nouveaux
        rapport["pays"][PAYS[code]] = {"lus": len(brut), "retenus": len(lignes), "rapproches": len(trouves), "nouveaux": len(nouveaux)}
    if excel:
        dossier = dossier_export or RACINE / "donnees" / "exports"
        dossier.mkdir(parents=True, exist_ok=True)
        chemin = dossier / f"import_overture_{datetime.now():%Y%m%d_%H%M}.xlsx"
        colonnes = ["nom", "nom_local", "type", "niveau", "pays", "categorie", "adresse", "telephone", "email", "site_web", "latitude", "longitude", "confiance", "overture_id"]
        with pd.ExcelWriter(chemin) as w:
            pd.DataFrame(rapport["nouveaux"], columns=colonnes).to_excel(w, sheet_name="Nouveaux", index=False)
            pd.DataFrame(rapport["completes"], columns=["etablissement", "pays", "methode", "champs"]).to_excel(w, sheet_name="Complétés", index=False)
            pd.DataFrame([{"raison": r, "nombre": n} for r, n in rapport["ecarts"].most_common()]).to_excel(w, sheet_name="Écartés", index=False)
        try:
            rapport["fichier"] = chemin.relative_to(RACINE).as_posix()
        except ValueError:
            rapport["fichier"] = str(chemin)
    return rapport


def annuler(col=None, dossier: Path | None = None) -> dict:
    """
    ANNULE l'import Overture : supprime les établissements créés par lui seul, et retire des fiches complétées les champs qu'il avait remplis (l'ancienne
    valeur est remise si elle existait). Tout est sauvegardé en JSON dans donnees/sauvegardes AVANT. Ne touche à aucune autre source.
    """
    import json
    col = col if col is not None else referentiel.collection()
    crees = list(col.find({"origine": f"{SOURCE} (monde)", "sources": SOURCE}))
    completes = list(col.find({f"champs_source.{c}": SOURCE for c in ("telephone",)} | {"origine": {"$ne": f"{SOURCE} (monde)"}}))
    completes += [d for d in col.find({"origine": {"$ne": f"{SOURCE} (monde)"}, "sources": {"$regex": SOURCE}}) if d not in completes]
    if crees or completes:
        dossier = dossier or RACINE / "donnees" / "sauvegardes"
        dossier.mkdir(parents=True, exist_ok=True)
        (dossier / f"annulation_overture_{datetime.now():%Y%m%d_%H%M}.json").write_text(json.dumps({"crees": crees, "completes": completes}, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    restaures = 0
    for d in completes:
        source = d.get("champs_source") or {}
        anciennes = d.get("anciennes_valeurs") or {}
        mis = {c: anciennes.get(c, "") for c, src in source.items() if src == SOURCE}
        if not mis and SOURCE not in str(d.get("sources")):
            continue
        sources = " + ".join(x for x in str(d.get("sources") or "").split(" + ") if x != SOURCE)
        col.update_one({"_id": d["_id"]}, {"$set": {**mis, "sources": sources},
                                           "$unset": {**{f"champs_source.{c}": "" for c in mis}, **{f"anciennes_valeurs.{c}": "" for c in mis}}})
        restaures += 1
    if crees:
        col.delete_many({"_id": {"$in": [d["_id"] for d in crees]}})
    return {"crees_retires": len(crees), "fiches_restaurees": restaures}


def texte(r: dict) -> str:
    n = r["nouveaux"]
    lignes = [f"RAPPORT – Overture Maps (Maroc, Égypte) – {r['date'][:10]}" + (" (SIMULATION : rien n'a été enregistré)" if r["simulation"] else "")]
    for p, s in r["pays"].items():
        lignes.append(f"  {p} : {s['lus']} lieux lus · {s['retenus']} retenus comme établissements · {s['rapproches']} déjà en base · {s['nouveaux']} nouveaux")
    lignes.append(f"  Fiches COMPLÉTÉES (téléphone, email, site, adresse manquants) : {len(r['completes'])} · déjà à jour : {r['identiques']}")
    lignes.append(f"  Nouveaux établissements : {len(n)} (dont {sum(1 for l in n if l['site_web'])} avec un site, {sum(1 for l in n if l['email'])} avec un email, "
                  f"{sum(1 for l in n if l['telephone'])} avec un téléphone)")
    if r["ecarts"]:
        lignes.append("  Écartés : " + " · ".join(f"{k} {v}" for k, v in r["ecarts"].most_common(5)))
    if r["retires"]:
        lignes.append("  Contacts retirés par les contrôles : " + " · ".join(f"{k} {v}" for k, v in r["retires"].most_common(5)))
    if r["echecs"]:
        lignes.append(f"  TUILES EN ÉCHEC : {len(r['echecs'])} (relancez : seules les tuiles manquantes seront relues) ; première erreur : {r['echecs'][0][2]}")
    if r["fichier"]:
        lignes.append(f"  Fichier Excel (dans le dossier du projet) : {r['fichier']}")
    lignes.append("  © Overture Maps Foundation (CDLA Permissive 2.0 ou Apache 2.0)")
    return "\n".join(lignes)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Complète et crée des établissements du Maroc et d'Égypte avec Overture Maps (gratuit).")
    parser.add_argument("--simulation", action="store_true", help="ne rien écrire dans la base")
    parser.add_argument("--pays", nargs="+", choices=list(PAYS))
    parser.add_argument("--limite-tuiles", type=int, help="nombre de tuiles par pays (premier essai)")
    parser.add_argument("--annuler", action="store_true", help="ANNULER l'import Overture (sauvegarde JSON d'abord). Demande --confirmer")
    parser.add_argument("--confirmer", action="store_true", help="confirme --annuler")
    a = parser.parse_args()
    if a.annuler:
        raise SystemExit(print(f"Annulation : {annuler()} (sauvegarde dans donnees/sauvegardes)." if a.confirmer
                               else "Pour annuler l'import Overture, relancez avec --annuler --confirmer (tout est sauvegardé d'abord)."))
    from outils import affichage
    print(affichage.pour_terminal(texte(lancer(a.simulation, a.pays, a.limite_tuiles))))
