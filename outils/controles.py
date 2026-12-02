"""
Contrôle des EMAILS et des SITES WEB des listes d'établissements du monde (Google Maps, OpenStreetMap, recherche web, sites officiels).
Même principe que pour les téléphones (outils/numeros.py) : une donnée refusée est RETIRÉE (case vide), jamais marquée « à vérifier ».

EMAIL retiré quand il est : mal écrit ; sur un domaine ou une extension factice (example.com, .test, .local) ; factice (test@, noreply@,
  aaaa@, 0000@) ; une messagerie personnelle (gmail...) ; nominatif (prenom.nom@) ; ou partagé par plus de
  controle_contacts.etablissements_par_email établissements de noms différents ; avec controle_contacts.verifier_dns : sur un domaine inexistant.
SITE WEB normalisé (https:// ajouté, minuscules, suivi publicitaire retiré) puis retiré quand il est : invalide (sans point, adresse IP,
  localhost) ; factice ; un réseau social, un annuaire ou comparateur d'écoles, un raccourci (bit.ly) ou une page de carte (ce n'est pas le
  site de l'établissement) ; avec controle_contacts.verifier_dns : sur un domaine inexistant.
"""
from __future__ import annotations

import ipaddress
import re
import socket
from collections import Counter
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import pandas as pd

from config import CONFIG
from outils import contacts_site

C = CONFIG["controle_contacts"]
_EMAIL = re.compile(r"^[a-z0-9._%+\-]{1,64}@(?:[a-z0-9\-]+\.)+[a-z]{2,24}$")
_LOCAUX_FACTICES = {"test", "tests", "exemple", "example", "noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "postmaster",
                    "nom", "prenom", "votrenom", "votre.nom", "name", "yourname", "your.name", "user", "username", "email", "mail", "xxx",
                    "xxxx", "abc", "azerty", "john.doe", "jane.doe",
                    "portal", "webmaster", "hostmaster", "abuse", "root"}                                      # boîtes techniques d'un site : pas un contact
_DOMAINES_FACTICES = ("example.com", "example.org", "example.net", "test.com", "domain.com", "domaine.com", "email.com", "monsite.com",
                      "monsite.fr", "votresite.com", "votresite.fr", "yoursite.com", "company.com", "sitename.com", "localhost")
_EXTENSIONS_FACTICES = (".local", ".test", ".invalid", ".example", ".localhost", ".internal")


def _domaine_existe(domaine: str) -> bool:
    """Le nom de domaine existe-t-il ? (messagerie ou site ; nécessite Internet ; une panne du réseau ne fait jamais rejeter)."""
    try:
        import dns.exception
        import dns.resolver
        for type_ in ("MX", "A"):
            try:
                dns.resolver.resolve(domaine, type_, lifetime=4)
                return True
            except dns.resolver.NXDOMAIN:
                return False
            except (dns.resolver.NoAnswer, dns.exception.Timeout, dns.resolver.NoNameservers):
                continue
        return True                                                              # réponse vide ou réseau lent : on ne rejette pas
    except ImportError:
        try:
            socket.getaddrinfo(domaine, None)
            return True
        except socket.gaierror:
            return False


def _factice(domaine: str) -> bool:
    return domaine.endswith(_EXTENSIONS_FACTICES) or any(domaine == d or domaine.endswith("." + d) for d in _DOMAINES_FACTICES)


def controler_email(email: str, site: str = "") -> tuple[str, str]:
    """(email en minuscules, motif du refus). Motif vide = accepté ; email vide = rien à contrôler."""
    texte = email.strip().lower() if isinstance(email, str) else ""
    if not texte:
        return "", ""
    if not _EMAIL.match(texte):
        return "", "adresse mal écrite"
    local, _, domaine = texte.partition("@")
    if _factice(domaine):
        return "", "domaine factice"
    if local in _LOCAUX_FACTICES or re.fullmatch(r"(.)\1{3,}", local) or local.isdigit():
        return "", "adresse factice (test, noreply, aaaa...)"
    hote = urlparse(site if "//" in site else "//" + site).netloc.lower().removeprefix("www.") if site else ""
    nature = contacts_site._nature(texte, hote)
    if nature == "personnel":
        return "", "messagerie personnelle"
    if nature == "nominatif":
        return "", "adresse nominative"
    if C["verifier_dns"] and not _domaine_existe(domaine):
        return "", "domaine inexistant"
    return texte, ""


def normaliser_site(url: str) -> tuple[str, str]:
    """(adresse normalisée du site, motif du refus). Motif vide = accepté ; adresse vide = rien à contrôler."""
    brut = url.strip() if isinstance(url, str) else ""
    if not brut:
        return "", ""
    analyse = urlparse(brut if "://" in brut else "https://" + brut)
    hote = (analyse.hostname or "").lower()
    if analyse.scheme not in ("http", "https") or not hote or " " in brut or "." not in hote or hote == "localhost":
        return "", "adresse de site invalide"
    try:
        ipaddress.ip_address(hote)
        return "", "adresse de site invalide (adresse IP)"
    except ValueError:
        pass
    if _factice(hote):
        return "", "site factice"
    chemin = (hote + analyse.path).lower()
    nu = hote.removeprefix("www.")
    if (any(nu == r or nu.endswith("." + r) for r in CONFIG["monde"]["reseaux_sociaux"])
            or any(r in hote for r in CONFIG["monde"]["sources_refusees"]) or any(r in chemin for r in C["sites_refuses"])):
        return "", "réseau social, annuaire ou raccourci (pas le site de l'établissement)"
    if C["verifier_dns"] and not _domaine_existe(nu):
        return "", "domaine inexistant"
    requete = urlencode([(k, v) for k, v in parse_qsl(analyse.query) if not k.lower().startswith(("utm_", "fbclid", "gclid"))])
    chemin_propre = "" if analyse.path in ("", "/") else analyse.path
    return urlunparse((analyse.scheme, hote, chemin_propre, "", requete, "")), ""


def controler(df: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """(tableau dont les emails et sites refusés sont vides, nombre de refus par motif)."""
    df, motifs = df.copy(), Counter()
    if "site_web" in df.columns:
        for i, brut in df["site_web"].items():
            propre, motif = normaliser_site(brut)
            df.at[i, "site_web"] = propre
            if motif:
                motifs[f"site : {motif}"] += 1
    if "email" in df.columns:
        for i, brut in df["email"].items():
            site = df.at[i, "site_web"] if "site_web" in df.columns else ""
            propre, motif = controler_email(brut, site if isinstance(site, str) else "")
            df.at[i, "email"] = propre
            if motif:
                motifs[f"email : {motif}"] += 1
                if "source_email" in df.columns:
                    df.at[i, "source_email"] = ""
        maximum = C["etablissements_par_email"]
        if maximum and "nom" in df.columns:
            par_email = df[df["email"].ne("")].groupby("email")["nom"].nunique()
            partages = set(par_email[par_email > maximum].index)
            if partages:
                masque = df["email"].isin(partages)
                motifs[f"email : partagé par plus de {maximum} établissements"] += int(masque.sum())
                df.loc[masque, "email"] = ""
                if "source_email" in df.columns:
                    df.loc[masque, "source_email"] = ""
    return df, dict(motifs)


def resume(motifs: dict) -> str:
    """Phrase pour l'agent : « 3 contact(s) retiré(s) par le contrôle des emails et des sites web : email : adresse factice 2, ... »."""
    if not motifs:
        return ""
    return (f"{sum(motifs.values())} contact(s) retiré(s) par le contrôle des emails et des sites web : "
            + ", ".join(f"{m} {n}" for m, n in motifs.items()) + ".")
