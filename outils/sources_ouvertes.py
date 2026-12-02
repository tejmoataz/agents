"""
Sources ouvertes complémentaires (liste public-apis), toutes GRATUITES et SANS clé :
- ROR (api.ror.org)        : universités, grandes écoles et instituts du monde entier (site officiel, ville, pays) ;
- Wikidata (wikidata.org)  : site officiel (P856) et coordonnées d'un établissement, dans n'importe quelle langue ;
- API Adresse (BAN, France): géocodage d'une adresse française (latitude, longitude, code postal, commune).
Chaque fonction renvoie une liste de dictionnaires (vide si rien ou si le service est injoignable : jamais d'exception).
"""
from __future__ import annotations

import httpx

_ENTETES = {"User-Agent": "NetEthic-prospection/1.0"}
_DELAI = 15


def _get(url: str, params: dict) -> dict | None:
    try:
        r = httpx.get(url, params=params, headers=_ENTETES, timeout=_DELAI, follow_redirects=True)
        r.raise_for_status()
        return r.json()
    except (httpx.HTTPError, ValueError):
        return None


def ror(nom: str, pays: str | None = None, limite: int = 5) -> list[dict]:
    """Organisations d'enseignement correspondant au nom : {nom, pays, ville, site_web, ror_id}."""
    filtre = "types:Education" + (f",locations.geonames_details.country_code:{pays.upper()}" if pays else "")
    d = _get("https://api.ror.org/v2/organizations", {"query": nom, "filter": filtre})
    sortie = []
    for o in ((d or {}).get("items") or [])[:limite]:
        noms = o.get("names") or []
        titre = next((n["value"] for n in noms if "ror_display" in n.get("types", [])), None) or (noms[0]["value"] if noms else "")
        lieu = ((o.get("locations") or [{}])[0]).get("geonames_details", {})
        site = next((l["value"] for l in o.get("links", []) if l.get("type") == "website"), None)
        sortie.append({"nom": titre, "pays": lieu.get("country_code"), "ville": lieu.get("name"), "site_web": site, "ror_id": o.get("id")})
    return sortie


def wikidata(nom: str, langue: str = "fr", limite: int = 5) -> list[dict]:
    """Entités Wikidata portant ce nom, avec site officiel et coordonnées : {nom, description, site_web, latitude, longitude, qid}."""
    d = _get("https://www.wikidata.org/w/api.php", {"action": "wbsearchentities", "search": nom, "language": langue,
                                                       "uselang": langue, "type": "item", "limit": limite, "format": "json"})
    trouves = (d or {}).get("search") or []
    if not trouves:
        return []
    ids = "|".join(t["id"] for t in trouves)
    e = _get("https://www.wikidata.org/w/api.php", {"action": "wbgetentities", "ids": ids, "props": "claims", "format": "json"})
    sortie = []
    for t in trouves:
        claims = ((e or {}).get("entities", {}).get(t["id"], {}) or {}).get("claims", {})

        def val(p):
            try:
                return claims[p][0]["mainsnak"]["datavalue"]["value"]
            except (KeyError, IndexError):
                return None
        coord = val("P625") or {}
        sortie.append({"nom": t.get("label"), "description": t.get("description"), "site_web": val("P856"),
                       "latitude": coord.get("latitude"), "longitude": coord.get("longitude"), "qid": t["id"]})
    return sortie


def adresse_france(adresse: str, limite: int = 3) -> list[dict]:
    """Géocode une adresse française (BAN) : {libelle, code_postal, commune, latitude, longitude, score}."""
    d = _get("https://api-adresse.data.gouv.fr/search/", {"q": adresse, "limit": limite})
    sortie = []
    for f in (d or {}).get("features", []):
        p, (lon, lat) = f["properties"], f["geometry"]["coordinates"]
        sortie.append({"libelle": p.get("label"), "code_postal": p.get("postcode"), "commune": p.get("city"),
                       "latitude": lat, "longitude": lon, "score": p.get("score")})
    return sortie
