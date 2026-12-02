"""
Google Maps (Places API « New ») : les établissements d'une ville, dans n'importe quel pays, avec nom, adresse, téléphone,
site web, coordonnées et statut (ouvert / fermé). Clé : GOOGLE_MAPS_API_KEY dans .env.

Ce que Google NE donne PAS : l'adresse email (elle est cherchée sur le site officiel de l'établissement : outils/contacts_site.py).
Coût : la demande du téléphone et du site web relève du niveau « Enterprise » (environ 35 dollars pour 1 000 requêtes, 1 000
gratuites par mois, 20 établissements par requête, 60 résultats au plus par recherche) ; plafond de requêtes par lancement.
Conditions de Google : seuls le place_id (sans limite) et les coordonnées (30 jours) sont conservables ; le reste est un contenu
de travail. Chaque ligne porte donc « a_supprimer_avant » et l'enregistrement dans la base est refusé tant que
google_maps.conserver_contenu n'est pas validé par le juridique (voir monde.enregistrer).
"""
from __future__ import annotations

import threading
import time
from datetime import date, timedelta

import httpx
import pandas as pd

from config import CONFIG, variable_env
from outils.referentiel import cle_un

G = CONFIG["google_maps"]
COLONNES = ["uai", "pays", "ville", "type", "nom", "adresse", "telephone", "email", "site_web", "statut", "fiabilite", "source",
            "place_id", "latitude", "longitude", "source_email", "a_supprimer_avant"]
CHAMPS = ",".join(["places.id", "places.displayName", "places.formattedAddress", "places.location", "places.types",
                   "places.businessStatus", "places.nationalPhoneNumber", "places.internationalPhoneNumber",
                   "places.websiteUri", "places.googleMapsUri", "nextPageToken"])
_VERROU, _COMPTE = threading.Lock(), {"requetes": 0}


class GoogleMapsErreur(Exception):
    """Clé absente, clé refusée, quota ou plafond atteint : message clair, jamais la clé."""


def disponible() -> bool:
    return bool(G.get("actif")) and bool(variable_env("GOOGLE_MAPS_API_KEY"))


def requetes_faites() -> int:
    return _COMPTE["requetes"]


def _poster(corps: dict) -> dict:
    cle = variable_env("GOOGLE_MAPS_API_KEY")
    if not cle:
        raise GoogleMapsErreur("Clé Google Maps absente : renseigner GOOGLE_MAPS_API_KEY dans le fichier .env.")
    with _VERROU:
        if _COMPTE["requetes"] >= G["plafond_requetes"]:
            raise GoogleMapsErreur(f"Plafond de {G['plafond_requetes']} requêtes Google atteint pour ce lancement "
                                   "(réglage google_maps.plafond_requetes).")
        _COMPTE["requetes"] += 1
    reponse = None
    for essai in range(2):                                                        # une seule nouvelle tentative (quota, panne brève)
        try:
            reponse = httpx.post(G["url"], json=corps, timeout=G["delai_s"],
                                 headers={"X-Goog-Api-Key": cle, "X-Goog-FieldMask": CHAMPS, "Content-Type": "application/json"})
        except httpx.HTTPError as erreur:
            raise GoogleMapsErreur(f"Google Maps injoignable ({type(erreur).__name__}).") from None
        if reponse.status_code not in (429, 500, 503) or essai:
            break
        time.sleep(2)
    if reponse.status_code != 200:
        try:
            message = reponse.json().get("error", {}).get("message", "")
        except ValueError:
            message = reponse.text[:150]
        aide = {400: "requête refusée", 401: "clé refusée", 403: "clé refusée : vérifier que « Places API (New) » est activée, la "
                "facturation ouverte et les restrictions de la clé", 429: "quota dépassé"}.get(reponse.status_code, "erreur")
        raise GoogleMapsErreur(f"Google Maps a répondu {reponse.status_code} ({aide}) : {message.replace(cle, '***')[:200]}")
    return reponse.json()


def _type_google(categorie: str) -> str | None:
    for mot, type_google in G["types"].items():
        if cle_un(mot) in cle_un(categorie):
            return type_google
    return None


def _ligne(p: dict, pays: str, ville: str, categorie: str, jusqu_au: str) -> dict:
    lieu = p.get("location") or {}
    return {"uai": "", "pays": pays, "ville": ville, "type": categorie, "nom": (p.get("displayName") or {}).get("text", ""),
            "adresse": p.get("formattedAddress", ""), "telephone": p.get("internationalPhoneNumber") or p.get("nationalPhoneNumber") or "",
            "email": "", "site_web": p.get("websiteUri", ""), "statut": "", "fiabilite": "Google Maps",
            "source": p.get("googleMapsUri", ""), "place_id": p.get("id", ""), "latitude": lieu.get("latitude", ""),
            "longitude": lieu.get("longitude", ""), "source_email": "", "a_supprimer_avant": jusqu_au}


def chercher(nom_pays: str, code_pays: str | None, ville: str, categories: list[str]) -> tuple[pd.DataFrame, dict]:
    """(tableau, compteurs) : une recherche par catégorie, jusqu'à pages_max pages de 20 établissements."""
    jusqu_au = (date.today() + timedelta(days=G["jours_conservation"])).isoformat()
    lignes, vus, c = [], set(), {"fermes": 0, "primaires": 0, "avertissements": []}
    for categorie in categories:
        corps = {"textQuery": f"{categorie} à {ville}, {nom_pays}", "pageSize": 20, "languageCode": G["langue"]}
        if code_pays:
            corps["regionCode"] = code_pays
        if _type_google(categorie):
            corps["includedType"] = _type_google(categorie)
        for _ in range(G["pages_max"]):
            try:
                donnees = _poster(corps)
            except GoogleMapsErreur as erreur:
                c["avertissements"].append(f"{ville}, {categorie} : {erreur}")
                break
            for p in donnees.get("places", []):
                identifiant = p.get("id")
                if not identifiant or identifiant in vus:
                    continue
                vus.add(identifiant)
                types = p.get("types", [])
                if p.get("businessStatus") == "CLOSED_PERMANENTLY":
                    c["fermes"] += 1
                elif "primary_school" in types and not {"secondary_school", "university"} & set(types):
                    c["primaires"] += 1                                          # hors périmètre NetEthic
                else:
                    lignes.append(_ligne(p, nom_pays, ville, categorie, jusqu_au))
            if not donnees.get("nextPageToken"):
                break
            corps = {**corps, "pageToken": donnees["nextPageToken"]}
    return pd.DataFrame(lignes, columns=COLONNES), c


def un_etablissement(nom: str, ville: str, nom_pays: str, code_pays: str | None) -> dict | None:
    """L'établissement qui correspond le mieux au nom (une seule requête), ou None."""
    corps = {"textQuery": f"{nom}, {ville}, {nom_pays}".replace(", ,", ","), "pageSize": 1, "languageCode": G["langue"]}
    if code_pays:
        corps["regionCode"] = code_pays
    lieux = _poster(corps).get("places", [])
    jusqu_au = (date.today() + timedelta(days=G["jours_conservation"])).isoformat()
    return _ligne(lieux[0], nom_pays, ville, "", jusqu_au) if lieux else None
