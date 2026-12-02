"""
Overture Maps (lieux) : les établissements d'enseignement d'une zone, avec leurs contacts. GRATUIT, sans clé ni carte bancaire.
Licences CDLA Permissive 2.0 ou Apache 2.0 selon la source : les données peuvent être utilisées et conservées (pas de données OpenStreetMap dedans).

Utilisation actuelle : TEST (tests/diag_overture.py) pour mesurer ce qu'Overture ajoute à OpenStreetMap : combien d'établissements en plus,
quelle part avec un site web, un téléphone ou un email. Rien n'est écrit dans la base.

Le schéma d'Overture change d'une version à l'autre (la propriété « categories » a été remplacée par « basic_category » et « taxonomy »
en septembre 2026) : le code lit donc toutes ces formes et ne suppose aucune structure.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path

import numpy as np
import pandas as pd
from rapidfuzz import fuzz

from outils import osm
from outils.referentiel import cle_un

MOTS_CATEGORIE = ("school", "university", "college", "education", "academy", "institute", "faculty", "lycee")
MOTS_NOM = re.compile(r"school|university|college|academy|institute|faculty|lyc[ée]e|collège|école|ecole|université|مدرس|جامع|كلي|معهد|أكاديمية", re.I)
COLONNES = ["nom", "nom_en", "nom_ar", "categorie", "site_web", "telephone", "email", "adresse", "confiance", "latitude", "longitude", "overture_id", "pays_code"]


class OvertureErreur(Exception):
    """Le téléchargement a échoué par toutes les méthodes essayées."""


# ------------------------------------------------------------------ lecture d'un schéma qui varie
def _liste(valeur) -> list:
    if valeur is None or (isinstance(valeur, float) and valeur != valeur):
        return []
    if isinstance(valeur, (list, tuple, np.ndarray)):
        return list(valeur)
    return [valeur]


def _dict(valeur) -> dict:
    """Un dictionnaire, qu'Arrow l'ait rendu en dict ou en liste de paires (type « map »)."""
    if isinstance(valeur, Mapping):
        return dict(valeur)
    paires = _liste(valeur)
    if paires and all(isinstance(p, (tuple, list, np.ndarray)) and len(p) == 2 for p in paires):
        return {p[0]: p[1] for p in paires}
    return {}


def _en_texte(valeur) -> str:
    """Tout le texte d'une valeur imbriquée (dictionnaires, listes), en minuscules."""
    if valeur is None:
        return ""
    if isinstance(valeur, Mapping):
        return " ".join(_en_texte(v) for v in valeur.values()).lower()
    if isinstance(valeur, (list, tuple, np.ndarray)):
        return " ".join(_en_texte(v) for v in valeur).lower()
    return "" if (isinstance(valeur, float) and valeur != valeur) else str(valeur).lower()


def _premier(valeur) -> str:
    for x in _liste(valeur):
        if isinstance(x, str) and x.strip():
            return x.strip()
    return ""


def _categorie(ligne: dict) -> str:
    for colonne in ("basic_category", "taxonomy", "categories"):
        valeur = ligne.get(colonne)
        if isinstance(valeur, str) and valeur.strip():
            return valeur.strip()
        d = _dict(valeur)
        if d.get("primary"):
            return str(d["primary"])
    return ""


def _coordonnees(ligne: dict) -> tuple[float | None, float | None]:
    boite = _dict(ligne.get("bbox"))
    if {"xmin", "xmax", "ymin", "ymax"} <= boite.keys():
        return (boite["ymin"] + boite["ymax"]) / 2, (boite["xmin"] + boite["xmax"]) / 2
    geometrie = ligne.get("geometry")
    if isinstance(geometrie, (bytes, bytearray)):
        try:
            from shapely import wkb
            point = wkb.loads(bytes(geometrie)).centroid
            return point.y, point.x
        except Exception:
            return None, None
    return None, None


def normaliser(brut: pd.DataFrame) -> pd.DataFrame:
    """Lignes Overture (schéma quelconque) -> tableau simple : nom, catégorie, contacts, position, confiance."""
    lignes = []
    for r in brut.to_dict("records"):
        noms = _dict(r.get("names"))
        commun = _dict(noms.get("common"))
        adresse = next((_dict(a) for a in _liste(r.get("addresses")) if _dict(a)), {})
        latitude, longitude = _coordonnees(r)
        lignes.append({"nom": str(noms.get("primary") or "").strip(), "nom_en": str(commun.get("en") or "").strip(), "nom_ar": str(commun.get("ar") or "").strip(),
                       "categorie": _categorie(r), "site_web": _premier(r.get("websites")), "telephone": _premier(r.get("phones")),
                       "email": _premier(r.get("emails")), "adresse": ", ".join(str(adresse[c]) for c in ("freeform", "locality") if adresse.get(c)),
                       "confiance": r.get("confidence"), "latitude": latitude, "longitude": longitude, "overture_id": str(r.get("id") or ""),
                       "pays_code": str(adresse.get("country") or "").upper()})
    return pd.DataFrame(lignes, columns=COLONNES)


def est_education(norm: pd.DataFrame, texte_categories: pd.Series | None = None) -> pd.Series:
    """Établissements d'enseignement (catégorie ou nom), hors maternelles et primaires (hors périmètre NetEthic)."""
    categorie = norm["categorie"].astype(str).str.lower() if texte_categories is None else texte_categories
    par_categorie = categorie.map(lambda t: any(m in t for m in MOTS_CATEGORIE))
    par_nom = (norm["nom"] + " " + norm["nom_en"] + " " + norm["nom_ar"]).map(lambda t: bool(MOTS_NOM.search(t)))
    primaire = (norm["nom"] + " " + norm["nom_en"] + " " + norm["nom_ar"] + " " + categorie).map(lambda t: bool(osm._PRIMAIRE.search(t)))
    return (par_categorie | par_nom) & ~primaire & norm["nom"].ne("")


# ------------------------------------------------------------------ téléchargement
def _filtrer(lot: pd.DataFrame) -> pd.DataFrame:
    norm = normaliser(lot)
    texte = lot[[c for c in ("basic_category", "taxonomy", "categories") if c in lot.columns]].map(_en_texte).agg(" ".join, axis=1) \
        if any(c in lot.columns for c in ("basic_category", "taxonomy", "categories")) else norm["categorie"].astype(str).str.lower()
    return norm[est_education(norm, texte)]


def _via_python(bbox: tuple[float, float, float, float]) -> pd.DataFrame:
    from overturemaps import core
    lecteur = core.record_batch_reader("place", bbox)
    if lecteur is None:
        return pd.DataFrame(columns=COLONNES)
    gardes = [_filtrer(lot.to_pandas()) for lot in lecteur]
    return pd.concat(gardes, ignore_index=True) if gardes else pd.DataFrame(columns=COLONNES)


def _via_ligne_de_commande(bbox: tuple[float, float, float, float]) -> pd.DataFrame:
    import pyarrow.parquet as pq
    exe = shutil.which("overturemaps")
    if not exe:
        raise OvertureErreur("commande « overturemaps » introuvable")
    with tempfile.TemporaryDirectory() as dossier:
        fichier = Path(dossier) / "lieux.parquet"
        commande = [exe, "download", f"--bbox={bbox[0]},{bbox[1]},{bbox[2]},{bbox[3]}", "-f", "geoparquet", "--type=place", "-o", str(fichier)]
        resultat = subprocess.run(commande, capture_output=True, text=True, timeout=3600)
        if resultat.returncode != 0 or not fichier.exists():
            aide = subprocess.run([exe, "download", "--help"], capture_output=True, text=True).stdout[:600]
            raise OvertureErreur(f"la commande a échoué : {(resultat.stderr or resultat.stdout)[:400]} | aide : {aide}")
        gardes = [_filtrer(lot.to_pandas()) for lot in pq.ParquetFile(fichier).iter_batches(batch_size=50_000)]
    return pd.concat(gardes, ignore_index=True) if gardes else pd.DataFrame(columns=COLONNES)


def telecharger(bbox: tuple[float, float, float, float]) -> pd.DataFrame:
    """Établissements d'enseignement Overture dans (ouest, sud, est, nord). Deux méthodes : API Python, puis ligne de commande."""
    erreurs = []
    for nom, methode in (("API Python", _via_python), ("ligne de commande", _via_ligne_de_commande)):
        try:
            return methode(bbox)
        except Exception as erreur:
            erreurs.append(f"{nom} : {type(erreur).__name__} : {str(erreur)[:500]}")
    raise OvertureErreur(" || ".join(erreurs))


# ------------------------------------------------------------------ comparaison avec OpenStreetMap
def _distances(lat1, lon1, lat2, lon2) -> np.ndarray:
    """Matrice des distances en mètres (haversine) : une ligne par point du premier jeu, une colonne par point du second."""
    p1, p2 = np.radians(lat1)[:, None], np.radians(lat2)[None, :]
    dphi, dlam = p2 - p1, np.radians(lon2)[None, :] - np.radians(lon1)[:, None]
    a = np.sin(dphi / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dlam / 2) ** 2
    return 2 * 6371000 * np.arcsin(np.sqrt(a))


def _contact(ligne) -> bool:
    return any(str(ligne.get(c, "")).strip() for c in ("site_web", "telephone", "email"))


def comparer(osm_df: pd.DataFrame, ov: pd.DataFrame, rayon_m: float = 150, proche_m: float = 40, seuil_nom: int = 70) -> tuple[dict, pd.DataFrame]:
    """
    Même établissement = à moins de `proche_m` mètres, ou à moins de `rayon_m` mètres avec un nom assez proche (`seuil_nom` sur 100).
    Retourne (chiffres, tableau Overture avec la colonne « dans_osm »).
    """
    o = osm_df.fillna("").copy()
    o["latitude"], o["longitude"] = pd.to_numeric(o["latitude"], errors="coerce"), pd.to_numeric(o["longitude"], errors="coerce")
    o = o.dropna(subset=["latitude", "longitude"]).reset_index(drop=True)
    v = ov.copy().reset_index(drop=True)
    v["dans_osm"] = False
    trouves, gain = 0, 0
    if len(o) and len(v):
        dist = _distances(o["latitude"].to_numpy(float), o["longitude"].to_numpy(float), v["latitude"].to_numpy(float), v["longitude"].to_numpy(float))
        for i, ligne in o.iterrows():
            cles_osm = {cle_un(x) for x in (ligne.get("nom"), ligne.get("nom_local")) if x}
            meilleur = None
            for j in np.where(dist[i] <= rayon_m)[0]:
                cles_ov = {cle_un(x) for x in (v.at[j, "nom"], v.at[j, "nom_en"], v.at[j, "nom_ar"]) if x}
                ressemblance = max((fuzz.token_set_ratio(a, b) for a in cles_osm for b in cles_ov if a and b), default=0)
                if dist[i, j] <= proche_m or ressemblance >= seuil_nom:
                    if meilleur is None or dist[i, j] < dist[i, meilleur]:
                        meilleur = j
            if meilleur is not None:
                trouves += 1
                v.at[meilleur, "dans_osm"] = True
                if not _contact(ligne) and _contact(v.loc[meilleur]):
                    gain += 1
    sans_contact = int(sum(not _contact(r) for _, r in o.iterrows()))
    nouveaux = v[~v["dans_osm"]]
    chiffres = {"osm_total": len(o), "osm_trouves_dans_overture": trouves, "osm_sans_contact": sans_contact, "osm_sans_contact_complete_par_overture": gain,
                "overture_total": len(v), "overture_nouveaux": len(nouveaux), "overture_nouveaux_avec_contact": int(sum(_contact(r) for _, r in nouveaux.iterrows())),
                "overture_avec_site": int(v["site_web"].str.strip().ne("").sum()) if len(v) else 0,
                "overture_avec_telephone": int(v["telephone"].str.strip().ne("").sum()) if len(v) else 0,
                "overture_avec_email": int(v["email"].str.strip().ne("").sum()) if len(v) else 0}
    return chiffres, v


def rapport(c: dict, ov: pd.DataFrame) -> str:
    part = lambda n, t: f"{n} ({n / t:.0%})" if t else "0"
    lignes = [f"Overture : {c['overture_total']} établissements d'enseignement dans la zone. OpenStreetMap : {c['osm_total']}.", "",
              "Recoupement :",
              f"  établissements d'OpenStreetMap retrouvés dans Overture : {part(c['osm_trouves_dans_overture'], c['osm_total'])}",
              f"  établissements d'Overture ABSENTS d'OpenStreetMap (nouveaux) : {c['overture_nouveaux']}, dont {c['overture_nouveaux_avec_contact']} avec au moins un contact", "",
              "Contacts d'Overture :",
              f"  site web : {part(c['overture_avec_site'], c['overture_total'])} · téléphone : {part(c['overture_avec_telephone'], c['overture_total'])} · "
              f"email : {part(c['overture_avec_email'], c['overture_total'])}",
              f"  sur {c['osm_sans_contact']} établissements d'OpenStreetMap sans contact, {c['osm_sans_contact_complete_par_overture']} reçoivent un contact d'Overture"]
    if len(ov) and ov["categorie"].ne("").any():
        lignes += ["", "Catégories d'Overture les plus fréquentes : " + " · ".join(f"{k} {n}" for k, n in ov["categorie"].replace("", "(vide)").value_counts().head(10).items())]
    return "\n".join(lignes)
