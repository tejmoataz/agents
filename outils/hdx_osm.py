"""
Export OpenStreetMap « Education facilities » par pays (HOT / HDX), en téléchargement unique : Maroc (~7 700 lieux) et Égypte.
GRATUIT, sans clé. Licence ODbL : citer « © les contributeurs d'OpenStreetMap ». Chaque lieu a un nom (jusqu'à 5 langues), sa position et
ses unités administratives (région, province, commune), donc la ville/le gouvernorat même quand OpenStreetMap n'a pas d'adresse.
Le fichier est gardé dans donnees/cache/hdx. Il est RAFRAÎCHI quand la copie a plus de 25 jours (un export par mois) ; si le téléchargement
échoue, l'ancienne copie est gardée : un service en panne ne bloque jamais le travail. Ne modifie jamais la base.
"""
from __future__ import annotations

import io
import json
import re
import time
import unicodedata
import zipfile
from pathlib import Path

import httpx
import pandas as pd

RACINE = Path(__file__).resolve().parent.parent
CACHE = RACINE / "donnees" / "cache" / "hdx"
PAYS = {"MA": ("MAR", "mar", "Maroc"), "EG": ("EGY", "egy", "Égypte")}
URL = "https://production-raw-data-api.s3.amazonaws.com/ISO3/{iso}/education_facilities/hotosm_{low}_education_facilities_osm_geojson.zip"
LICENCE = "ODbL © les contributeurs d'OpenStreetMap (via HOT/HDX)"
RAFRAICHIR_APRES_JOURS = 25
_PRIMAIRE = re.compile(r"primary|elementary|maternelle|primaire|kindergarten|nursery|ابتدائ|حضانة|روضة", re.I)


def norm(texte: str | None) -> str:
    """Minuscules, sans accents ni ponctuation (l'arabe est gardé)."""
    t = unicodedata.normalize("NFKD", str(texte or "")).encode("ascii", "ignore").decode() if re.search(r"[A-Za-z]", str(texte or "")) else str(texte or "")
    return re.sub(r"[^\w ]+", " ", t.lower()).strip()


def _centre(g: dict) -> tuple[float | None, float | None]:
    try:
        if g["type"] == "Point":
            return g["coordinates"][1], g["coordinates"][0]
        c = g["coordinates"]
        while isinstance(c[0][0], list):
            c = c[0]
        return sum(p[1] for p in c) / len(c), sum(p[0] for p in c) / len(c)
    except (KeyError, IndexError, TypeError, ZeroDivisionError):
        return None, None


def _a_rafraichir(fichier: Path, ancien_jours: float) -> bool:
    return not fichier.exists() or (time.time() - fichier.stat().st_mtime) > ancien_jours * 86400


def _telecharger(code: str, fichier: Path) -> None:
    iso, low, _ = PAYS[code]
    r = httpx.get(URL.format(iso=iso, low=low), timeout=180, follow_redirects=True, headers={"User-Agent": "NetEthic-prospection/1.0"})
    r.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        contenu = z.read("education_facilities.geojson")
    fichier.write_bytes(contenu)                                   # écrit seulement si tout a réussi : une copie valable n'est jamais abîmée


def charger(code: str, ancien_jours: float = RAFRAICHIR_APRES_JOURS) -> pd.DataFrame:
    """Lieux d'enseignement du pays (« MA » ou « EG ») : nom, noms, type, latitude, longitude, region, province, commune, adresse."""
    _, low, nom_pays = PAYS[code]
    CACHE.mkdir(parents=True, exist_ok=True)
    fichier = CACHE / f"{low}.geojson"
    if _a_rafraichir(fichier, ancien_jours):
        try:
            _telecharger(code, fichier)
        except (httpx.HTTPError, zipfile.BadZipFile, KeyError, OSError):
            if not fichier.exists():                               # première fois et aucun téléchargement possible : rien à lire
                raise
    lignes = []
    for f in json.loads(fichier.read_text(encoding="utf-8"))["features"]:
        p = f["properties"]
        noms = [n for n in (p.get("name"), p.get("name_ar"), p.get("name_fr"), p.get("name_en"), p.get("name_latin")) if n]
        noms_reels = [n for n in (p.get("name"), p.get("name_ar"), p.get("name_fr"), p.get("name_en")) if n]        # sans « name_latin », translittération fabriquée
        if not noms or _PRIMAIRE.search(" ".join(noms)):
            continue
        lat, lon = _centre(f["geometry"])
        lignes.append({"osm_id": p.get("id"), "nom": noms[0], "noms": noms, "noms_reels": noms_reels or noms, "type_osm": p.get("amenity") or p.get("building"),
                       "pays": nom_pays, "latitude": lat, "longitude": lon, "region": p.get("adm1_name"), "province": p.get("adm2_name"),
                       "commune": p.get("adm3_name") or p.get("adm4_name"), "adresse": p.get("addr_full"), "ville_osm": p.get("addr_city"),
                       "licence": LICENCE})
    return pd.DataFrame(lignes)
