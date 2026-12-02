"""
OpenStreetMap (API Overpass) : les établissements d'enseignement d'une ville, dans n'importe quel pays. GRATUIT, sans clé,
sans carte bancaire. Licence ODbL : les données peuvent être gardées et utilisées à condition de citer
« © les contributeurs d'OpenStreetMap » ; la mention est écrite dans chaque réponse et chaque ligne enregistrée.

Méthode : la ville est d'abord géocodée par Nominatim (il comprend « Le Caire », « Cairo » ou « القاهرة »), ce qui donne sa zone
(relation administrative, sinon rectangle) ; les établissements sont ensuite cherchés dans cette zone. Si Nominatim est indisponible,
la ville est cherchée par son nom exact dans le pays (moins fiable : le nom doit être celui d'OpenStreetMap).
Une ville peut ne couvrir que son gouvernorat ou sa commune (Le Caire n'inclut pas Gizeh) : demander aussi les villes voisines.

Limites à connaître : la couverture dépend des cartographes bénévoles (universités bien renseignées, écoles et contacts
(téléphone, site, email) beaucoup moins) ; la liste est donc souvent PARTIELLE. Politique d'usage d'Overpass : usage modéré
(quelques requêtes par ville ici), pause entre les requêtes, contact dans le User-Agent si renseigné (osm.contact).
Les écoles primaires et maternelles sont écartées (hors périmètre NetEthic).
"""
from __future__ import annotations

import re
import time
from math import cos, hypot, radians

import httpx
import pandas as pd

from config import CONFIG
from outils import contacts_site, memoire
from outils.referentiel import cle_un

O = CONFIG["osm"]
LICENCE = "ODbL © les contributeurs d'OpenStreetMap"
COLONNES = ["uai", "pays", "ville", "type", "nom", "adresse", "telephone", "email", "site_web", "statut", "fiabilite", "source",
            "osm_id", "latitude", "longitude", "source_email", "licence", "nom_local"]
_PRIMAIRE = re.compile(r"primary|elementary|maternelle|primaire|kindergarten|nursery|pre-?school|ابتدائ|حضانة|روضة", re.I)
_CATEGORIE = {"university": "universités", "college": "écoles supérieures et instituts", "school": "lycées et collèges"}
_ATTENTE = {"derniere": 0.0}


class OsmErreur(Exception):
    """Overpass injoignable ou en surcharge sur tous les serveurs listés."""


def _nom_regex(ville: str) -> str:
    """Nom de ville sûr pour une expression régulière Overpass (sans caractères spéciaux)."""
    propre = re.sub(r'[\\"^$*+?()\[\]{}|]', "", ville).strip()
    return propre.replace(".", "\\\\.")


def _entetes() -> dict:
    agent = "NetEthic-prospection/1.0" + (f" (contact: {O['contact']})" if O.get("contact") else "")
    return {"User-Agent": agent.encode("ascii", "ignore").decode()}                    # un en-tête HTTP doit être en ASCII : un accent dans le contact le ferait échouer


def _pause() -> None:
    """Une requête à la fois, pause entre deux (politique d'usage d'Overpass et de Nominatim : 1 requête par seconde au plus)."""
    attente = O["pause_s"] - (time.time() - _ATTENTE["derniere"])
    if attente > 0:
        time.sleep(attente)
    _ATTENTE["derniere"] = time.time()


def zone(ville: str, nom_pays: str, code: str | None) -> dict | None:
    """Zone de la ville selon Nominatim : {"type", "id", "bbox": [sud, ouest, nord, est], "nom"} ou None si la ville est inconnue.
    La réponse est gardée en mémoire (une seule demande par ville) ; OsmErreur si Nominatim est injoignable."""
    cle = f"nominatim|{code or nom_pays}|{cle_un(ville)}"
    garde = memoire.lire("pages", cle)
    if garde is not None:
        return garde.get("zone")
    parametres = {"q": ville if code else f"{ville}, {nom_pays}", "format": "jsonv2", "limit": 5, "accept-language": O["langue"]}
    if code:
        parametres["countrycodes"] = code.lower()
    _pause()
    try:
        reponse = httpx.get(O["nominatim"], params=parametres, headers=_entetes(), timeout=30)
        resultats = reponse.json() if reponse.status_code == 200 else None
    except (httpx.HTTPError, ValueError) as erreur:
        raise OsmErreur(f"Nominatim injoignable ({type(erreur).__name__})") from None
    if resultats is None:
        raise OsmErreur(f"Nominatim a répondu {reponse.status_code}")
    choisi = next((r for r in resultats if r.get("osm_type") == "relation" and (r.get("category") or r.get("class")) in ("boundary", "place")),
                  next((r for r in resultats if r.get("boundingbox")), None))
    resultat = None
    if choisi:
        sud, nord, ouest, est = (float(x) for x in choisi["boundingbox"])           # Nominatim : sud, nord, ouest, est
        resultat = {"type": choisi["osm_type"], "id": int(choisi["osm_id"]), "bbox": [sud, ouest, nord, est],
                    "nom": str(choisi.get("display_name", ville))[:100]}
    memoire.ecrire("pages", cle, {"zone": resultat})
    return resultat


def _requete(ville: str, code: str | None, amenities: list[str], zone_ville: dict | None = None) -> str:
    """Requête Overpass. Avec une zone (Nominatim) : par surface de la relation, sinon par rectangle. Sans zone : la ville est
    cherchée par son nom exact (relations administratives du pays)."""
    entete = f'[out:json][timeout:{O["delai_s"]}];'
    if zone_ville and zone_ville["type"] == "relation":
        union = "".join(f'nwr["amenity"="{a}"](area.ville);' for a in amenities)
        return f'{entete}area({3600000000 + zone_ville["id"]})->.ville;({union});out center tags;'
    if zone_ville:
        sud, ouest, nord, est = zone_ville["bbox"]
        union = "".join(f'nwr["amenity"="{a}"]({sud},{ouest},{nord},{est});' for a in amenities)
        return f"{entete}({union});out center tags;"
    pays = f'area["ISO3166-1"="{code}"][admin_level=2]->.pays;' if code else ""
    dans = "(area.pays)" if code else ""
    union = "".join(f'nwr["amenity"="{a}"](area.ville);' for a in amenities)
    return (f'{entete}{pays}rel{dans}[boundary=administrative][~"^name(:.*)?$"~"^{_nom_regex(ville)}$",i]->.v;'
            f'.v map_to_area->.ville;({union});out center tags;')


def _interroger(requete: str) -> list[dict]:
    """Un serveur après l'autre : le suivant prend le relais si l'un est occupé (429, 5xx, délai dépassé)."""
    derniere = "aucun serveur configuré"
    for tour in range(2):                                                            # 2e tour si tous les serveurs étaient occupés
        if tour:
            time.sleep(O.get("attente_tour_s", 5))
        for serveur in O["endpoints"]:
            _pause()
            try:
                reponse = httpx.post(serveur, data={"data": requete}, headers=_entetes(), timeout=O["delai_s"] + 15)
            except httpx.HTTPError as erreur:
                derniere = f"{serveur} injoignable ({type(erreur).__name__})"
                continue
            if reponse.status_code != 200:
                derniere = f"{serveur} a répondu {reponse.status_code}"
                continue
            try:
                donnees = reponse.json()
            except ValueError:
                derniere = f"{serveur} : réponse illisible"
                continue
            if "runtime error" in str(donnees.get("remark", "")):
                derniere = f"{serveur} : requête trop longue ou serveur surchargé"
                continue
            return donnees.get("elements", [])
    raise OsmErreur(derniere)


def _adresse(t: dict) -> str:
    rue = " ".join(x for x in (t.get("addr:housenumber"), t.get("addr:street")) if x)
    return ", ".join(x for x in (rue, t.get("addr:suburb"), t.get("addr:city"), t.get("addr:postcode")) if x)


def _est_primaire(t: dict) -> bool:
    niveaux = {x.strip() for x in str(t.get("isced:level", "")).replace(",", ";").split(";") if x.strip()}
    if niveaux:
        return niveaux <= {"0", "1"}                                                 # uniquement maternelle ou primaire
    return bool(_PRIMAIRE.search(" ".join(str(t.get(c, "")) for c in ("name", "name:en", "name:fr", "official_name", "operator:type"))))


_LATIN, _ARABE = re.compile(r"[A-Za-zÀ-ÿ]"), re.compile(r"[\u0600-\u06FF]")


def _metres(a: dict, b: dict) -> float | None:
    try:
        la1, lo1, la2, lo2 = (float(x) for x in (a["latitude"], a["longitude"], b["latitude"], b["longitude"]))
    except (TypeError, ValueError):
        return None
    return hypot((la1 - la2) * 111_000, (lo1 - lo2) * 111_000 * cos(radians((la1 + la2) / 2)))


def _fusionner(lignes: list[dict]) -> tuple[list[dict], int]:
    """Un même établissement cartographié plusieurs fois (un point au nom arabe, un autre au nom anglais, ou deux points voisins
    de même nom) = une seule ligne : on garde le nom en lettres latines et on complète les champs vides."""
    gardees, fusionnes = [], 0
    for ligne in lignes:
        for g in gardees:
            distance = _metres(g, ligne)
            meme_nom = cle_un(g["nom"]) == cle_un(ligne["nom"])
            if distance is None or g["type"] != ligne["type"] or not (distance < 40 or (meme_nom and distance < 1000)):
                continue
            for champ in ("adresse", "telephone", "email", "site_web", "source_email"):
                g[champ] = g[champ] or ligne[champ]
            noms = list(dict.fromkeys([g["nom"], ligne["nom"]] + [x for x in (g["nom_local"], ligne["nom_local"]) if x]))
            latin = next((n for n in noms if _LATIN.search(n) and not _ARABE.search(n)), g["nom"])
            g["nom"], g["nom_local"] = latin, " / ".join(n for n in noms if n != latin)
            fusionnes += 1
            break
        else:
            gardees.append(dict(ligne))
    return gardees, fusionnes


def _amenities(categories: list[str]) -> list[str]:
    """Étiquettes OpenStreetMap des catégories demandées : reconnaissance par radical (université, universités, universities...)."""
    trouves: set[str] = set()
    for categorie in categories:
        for radical, liste in O["types"].items():
            if cle_un(radical) in cle_un(categorie):
                trouves.update(liste)
                break                                                                # le premier radical reconnu l'emporte
    return sorted(trouves)


def chercher(nom_pays: str, code_pays: str | None, ville: str, categories: list[str]) -> tuple[pd.DataFrame, dict]:
    """(tableau, compteurs). Une seule requête Overpass par ville, toutes catégories demandées confondues."""
    amenities = _amenities(categories)
    c = {"primaires": 0, "sans_nom": 0, "avertissements": [], "zone": "", "fusionnes": 0}
    if not O.get("actif") or not amenities:
        c["avertissements"].append("OpenStreetMap désactivé (réglage osm.actif)" if not O.get("actif")
                                   else f"aucune catégorie reconnue parmi {categories} (attendu : université, lycée, collège, école supérieure...)")
        return pd.DataFrame(columns=COLONNES), c
    z = None
    try:
        z = zone(ville, nom_pays, code_pays)
    except OsmErreur as erreur:
        c["avertissements"].append(f"{ville} : géocodage indisponible ({erreur}), recherche par le nom exact")
    c["zone"] = z["nom"] if z else ""
    try:
        elements = _interroger(_requete(ville, code_pays, amenities, z))
        if not elements and z and z["type"] == "relation":                           # surface absente chez Overpass : rectangle de la zone
            elements = _interroger(_requete(ville, code_pays, amenities, {**z, "type": "rectangle"}))
            c["zone"] += " (rectangle)"
    except OsmErreur as erreur:
        c["avertissements"].append(f"{ville} : OpenStreetMap indisponible ({erreur})")
        return pd.DataFrame(columns=COLONNES), c
    if not elements and not z:
        c["avertissements"].append(f"{ville} : ville non reconnue par OpenStreetMap (essayer le nom anglais ou local)")
    lignes, vus = [], set()
    for e in elements:
        t = e.get("tags", {})
        nom_local = t.get("name") or ""
        nom = t.get("name:fr") or t.get("name:en") or nom_local or t.get("official_name")      # nom français ou anglais d'abord
        identifiant = f"{e.get('type')}/{e.get('id')}"
        if identifiant in vus:
            continue
        vus.add(identifiant)
        if not nom:
            c["sans_nom"] += 1
            continue
        amenity = t.get("amenity", "")
        if amenity == "school" and _est_primaire(t):
            c["primaires"] += 1
            continue
        centre = e if "lat" in e else e.get("center", {})
        site = t.get("website") or t.get("contact:website") or ""
        brut_email = (t.get("email") or t.get("contact:email") or "").split(";")[0].strip().lower()
        hote = re.sub(r"^https?://(www\.)?", "", site).split("/")[0].lower()
        email = brut_email if brut_email and contacts_site._nature(brut_email, hote) == "retenu" else ""     # règle RGPD du projet
        tels = contacts_site._telephones(t.get("phone") or t.get("contact:phone") or "", code_pays)
        lignes.append({"uai": "", "pays": nom_pays, "ville": ville, "type": _CATEGORIE.get(amenity, amenity), "nom": nom,
                       "adresse": _adresse(t), "telephone": tels[0] if tels else (t.get("phone") or t.get("contact:phone") or "").split(";")[0].strip(),
                       "email": email, "site_web": site, "statut": "", "fiabilite": "OpenStreetMap",
                       "source": f"https://www.openstreetmap.org/{identifiant}", "osm_id": identifiant,
                       "latitude": centre.get("lat", ""), "longitude": centre.get("lon", ""),
                       "source_email": f"https://www.openstreetmap.org/{identifiant}" if email else "", "licence": LICENCE,
                       "nom_local": nom_local if nom_local != nom else ""})
    lignes, c["fusionnes"] = _fusionner(lignes)
    return pd.DataFrame(lignes, columns=COLONNES), c
