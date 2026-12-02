"""
Contacts publics d'un établissement, lus sur SON site officiel : adresse email professionnelle et téléphone.
Google Maps ne donne pas l'email : il se trouve sur le site de l'établissement (page d'accueil et page « contact »).

Règles du projet (RGPD) : contacts PROFESSIONNELS seulement. Retenus : adresses génériques (contact@, secretariat@, direction@...)
ou adresses du domaine de l'établissement qui ne ressemblent pas à une personne. Non retenus, seulement comptés : adresses
nominatives (prenom.nom@) et messageries personnelles (gmail...). Trois pages au plus, robots.txt respecté, aucune connexion.
"""
from __future__ import annotations

import ipaddress
import re
from urllib import robotparser
from urllib.parse import unquote, urljoin, urlparse

import httpx
import phonenumbers
from bs4 import BeautifulSoup

from config import CONFIG
from outils import numeros

C = CONFIG["google_maps"]["contacts"]
_ENTETES = {"User-Agent": "Mozilla/5.0 (NetEthic contacts professionnels)"}
_PERSO = ("gmail.", "hotmail.", "yahoo.", "outlook.", "live.", "icloud.", "protonmail.")
_GENERIQUES = ("contact", "info", "secretariat", "secretary", "admin", "admission", "direction", "director", "principal", "headmaster",
               "reception", "office", "hello", "welcome", "scolarite", "accueil", "viescolaire", "vie-scolaire", "registrar",
               "enquir", "communication", "support", "school", "college", "lycee", "president", "dean", "vie", "relation", "international",
               "stage", "emploi", "formation", "recrutement", "biblio", "scolar", "etudiant", "student", "alumni", "orientation", "inscription",
               "service", "bureau", "cellule", "pole", "courrier", "rh", "dsi", "informatique", "comptabilite")
_MOTS_CONTACT = ("contact", "nous-contacter", "contactez", "contact-us", "about", "a-propos", "qui-sommes", "اتصل", "تواصل")
_COURTS = {"rh", "dsi", "vie", "dean"}      # mots courts : adresse générique seulement si c'est le PREMIER MOT entier (rh@, vie.etudiante@) ;
                                            # sinon rhita@, viera@ ou deanna@ (des prénoms) seraient pris pour des services
_BRUIT = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")
_ROBOTS: dict[str, robotparser.RobotFileParser] = {}
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _url_sure(url: str) -> bool:
    """http(s) uniquement, jamais une adresse locale ou privée."""
    analyse = urlparse(url)
    if analyse.scheme not in ("http", "https") or not analyse.hostname:
        return False
    if analyse.hostname == "localhost":
        return False
    try:
        adresse = ipaddress.ip_address(analyse.hostname)
        return not (adresse.is_private or adresse.is_loopback or adresse.is_link_local)
    except ValueError:
        return True


def _autorise(url: str) -> bool:
    analyse = urlparse(url)
    if analyse.netloc not in _ROBOTS:
        lecteur = robotparser.RobotFileParser()
        try:
            reponse = httpx.get(f"{analyse.scheme}://{analyse.netloc}/robots.txt", timeout=10, follow_redirects=True, headers=_ENTETES)
            lecteur.parse(reponse.text.splitlines() if reponse.status_code == 200 else [])
        except httpx.HTTPError:
            lecteur.parse([])                                                      # robots.txt injoignable : traité comme absent
        _ROBOTS[analyse.netloc] = lecteur
    return _ROBOTS[analyse.netloc].can_fetch(_ENTETES["User-Agent"], url)


ECHECS: dict[str, str] = {}                                          # pourquoi une adresse n'a pas pu être lue (diagnostic : « délai dépassé », « robots.txt l'interdit »...)


def _telecharger(url: str) -> str | None:
    if not _url_sure(url):
        ECHECS[url] = "adresse introuvable ou non sûre"
        return None
    if not _autorise(url):
        ECHECS[url] = "robots.txt l'interdit"
        return None
    try:
        reponse = httpx.get(url, timeout=CONFIG["recherche_web"]["delai_site_s"], follow_redirects=True, headers=_ENTETES)
    except httpx.TimeoutException:
        ECHECS[url] = "délai dépassé"
        return None
    except httpx.TooManyRedirects:
        ECHECS[url] = "trop de redirections"
        return None
    except httpx.ConnectError:
        ECHECS[url] = "connexion refusée ou certificat invalide"
        return None
    except httpx.HTTPError as erreur:
        ECHECS[url] = f"erreur réseau ({type(erreur).__name__})"
        return None
    if reponse.status_code != 200:
        ECHECS[url] = {401: "accès refusé (401)", 403: "accès refusé (403)", 404: "page introuvable (404)"}.get(reponse.status_code, "erreur du serveur" if reponse.status_code >= 500 else f"réponse {reponse.status_code}")
        return None
    if "html" not in reponse.headers.get("content-type", "html"):
        ECHECS[url] = "contenu qui n'est pas une page web"
        return None
    ECHECS.pop(url, None)
    return reponse.text[:500_000]


def _normaliser(url: str) -> str:
    url = (url or "").strip()
    return "" if not url else url if url.startswith(("http://", "https://")) else "https://" + url


def _meme_domaine(domaine_mail: str, hote: str) -> bool:
    return domaine_mail == hote or domaine_mail.endswith("." + hote) or hote.endswith("." + domaine_mail)


def _nature(email: str, hote: str) -> str:
    """retenu | nominatif | personnel | ignore."""
    local, _, domaine = email.partition("@")
    if email.endswith(_BRUIT) or domaine in ("example.com", "domain.com", "sentry.io") or "wixpress" in domaine:
        return "ignore"
    if any(p in domaine for p in _PERSO):
        return "personnel"
    premier_mot = re.split(r"[._\-]", local)[0]
    if (premier_mot in _COURTS or any(local.startswith(g) for g in _GENERIQUES if g not in _COURTS)
            or re.fullmatch(r"ce\.[a-z0-9]+", local)):
        return "retenu"
    if re.fullmatch(r"[a-z]{2,}[._-][a-z]{2,}", local) or re.fullmatch(r"[a-z][._-][a-z]{3,}", local):
        return "nominatif"                                                         # prenom.nom@ : jamais retenu
    return "retenu" if _meme_domaine(domaine, hote) else "ignore"


def _liens_contact(base: str, html: str) -> list[str]:
    hote, trouves = urlparse(base).netloc, []
    for a in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        cible = urljoin(base, href)
        if urlparse(cible).netloc == hote and any(m in (href + " " + a.get_text(" ")).lower() for m in _MOTS_CONTACT) and cible not in trouves and cible != base:
            trouves.append(cible)
    return trouves


def _telephones(texte: str, region: str | None, etrangers: list | None = None) -> list[str]:
    """Numéros valides du texte. Avec une liste « etrangers » et une région, les numéros d'un AUTRE pays (+962 sur un site égyptien) y sont mis de côté."""
    retenus: list[str] = []
    for trouve in phonenumbers.PhoneNumberMatcher(texte, region or None):
        if numeros.motif_suspect(str(trouve.number.national_number)):
            continue                                                                  # 000000000, 123456789... : pas un vrai numéro
        joli = phonenumbers.format_number(trouve.number, phonenumbers.PhoneNumberFormat.INTERNATIONAL)
        if etrangers is not None and region and phonenumbers.region_code_for_number(trouve.number) != region:
            if joli not in etrangers:
                etrangers.append(joli)
            continue
        if joli not in retenus:
            retenus.append(joli)
    return retenus


def extraire_des_pages(pages: list[tuple[str, str]], hote: str, region: str | None = None, strict_region: bool = False) -> dict:
    """
    Emails professionnels et téléphones de pages DÉJÀ lues : [(adresse, html), ...]. Mêmes règles que contacts() (adresses génériques retenues,
    nominatives et personnelles comptées sans être gardées, téléphones valides seulement). Avec strict_region, seuls les numéros du pays « region »
    sont gardés : les autres sont comptés dans « telephones_etrangers » (le site d'une école égyptienne peut citer un numéro de Jordanie).
    """
    resultat = {"emails": [], "telephones": [], "nominatives": 0, "personnels": 0, "pages": [], "source_email": "", "telephones_etrangers": 0}
    vus, etrangers = set(), []
    for adresse, html in pages:
        resultat["pages"].append(adresse)
        soupe = BeautifulSoup(html, "html.parser")
        texte = soupe.get_text(" ")
        mails = [unquote(a["href"][7:]).split("?")[0] for a in soupe.find_all("a", href=True) if a["href"].lower().startswith("mailto:")] + _EMAIL.findall(texte)
        for mail in mails:
            mail = mail.strip().lower()
            if not mail or mail in vus:
                continue
            vus.add(mail)
            nature = _nature(mail, hote)
            if nature == "retenu":
                resultat["emails"].append(mail)
                resultat["source_email"] = resultat["source_email"] or adresse
            elif nature in ("nominatif", "personnel"):
                resultat["nominatives" if nature == "nominatif" else "personnels"] += 1
        tels = [a["href"][4:].strip() for a in soupe.find_all("a", href=True) if a["href"].lower().startswith("tel:")]
        for numero in _telephones(" ".join(tels) + " " + texte, region, etrangers if strict_region else None):
            if numero not in resultat["telephones"] and len(resultat["telephones"]) < 3:
                resultat["telephones"].append(numero)
    resultat["telephones_etrangers"] = len(etrangers)
    return resultat


def pages_du_site(url: str) -> list[tuple[str, str]]:
    """Page d'accueil et pages « contact » d'un site, lues une à une avec _telecharger (robots.txt respecté). [] si l'accueil est illisible."""
    url = _normaliser(url)
    accueil = _telecharger(url) if url else None
    if accueil is None:
        return []
    return [(url, accueil)] + [(lien, html) for lien in _liens_contact(url, accueil)[:max(0, C["pages_max"] - 1)] if (html := _telecharger(lien))]


def contacts(url: str, region: str | None = None) -> dict:
    """{"emails": [...], "telephones": [...], "nominatives": n, "personnels": n, "pages": [...], "source_email": url}."""
    pages = pages_du_site(url)
    if not pages:
        return {"emails": [], "telephones": [], "nominatives": 0, "personnels": 0, "pages": [], "source_email": ""}
    return extraire_des_pages(pages, urlparse(pages[0][0]).netloc.lower().removeprefix("www."), region)
