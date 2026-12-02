"""
Contrôle des numéros de téléphone des listes d'établissements du monde (Google Maps, OpenStreetMap, recherche web, sites officiels).

Un numéro est RETIRÉ (la case reste vide, jamais « à vérifier ») quand il est :
  - illisible, ou impossible pour le pays (la bibliothèque phonenumbers le juge invalide) ;
  - fait d'au plus 2 chiffres différents (000000000, 1000000000, 222222222) ;
  - une suite de 6 chiffres qui montent ou descendent (123456789, 987654321) ;
  - un motif répété (121212, 123123123, six chiffres identiques de suite) ;
  - partagé par plus de controle_numeros.etablissements_par_numero établissements de noms différents (numéro d'annuaire, de standard
    commun ou saisi par erreur : il ne peut pas servir à joindre un établissement précis).
Les numéros acceptés sont écrits au format international (+20 2 27418396) : un même numéro écrit de plusieurs façons devient un seul.
"""
from __future__ import annotations

import re
from collections import Counter

import pandas as pd
import phonenumbers

from config import CONFIG

_BLOC_REPETE = re.compile(r"(\d{2,3})\1{2,}$")
_MEME_CHIFFRE = re.compile(r"(\d)\1{5,}")


def _suite(chiffres: str, pas: int, longueur: int = 6) -> bool:
    serie = 1
    for a, b in zip(chiffres, chiffres[1:]):
        serie = serie + 1 if int(b) - int(a) == pas else 1
        if serie >= longueur:
            return True
    return False


def motif_suspect(chiffres: str) -> str:
    """Raison pour laquelle ces chiffres (sans indicatif de pays) ressemblent à un faux numéro, ou chaîne vide."""
    if len(set(chiffres)) <= 2:
        return "chiffres répétés (type 000000)"
    if _MEME_CHIFFRE.search(chiffres) or _BLOC_REPETE.search(chiffres):
        return "motif répété"
    if _suite(chiffres, 1) or _suite(chiffres, -1):
        return "suite de chiffres (type 123456)"
    return ""


def normaliser(numero: str, region: str | None = None) -> tuple[str, str]:
    """(numéro au format international, motif du refus). Motif vide = accepté ; numéro vide = rien à contrôler."""
    texte = (numero or "").strip() if isinstance(numero, str) else ""
    if not texte:
        return "", ""
    try:
        analyse = phonenumbers.parse(texte, region or None)
    except phonenumbers.NumberParseException:
        return "", "illisible"
    if not phonenumbers.is_valid_number(analyse):
        return "", "invalide pour le pays"
    motif = motif_suspect(str(analyse.national_number))
    if motif:
        return "", motif
    return phonenumbers.format_number(analyse, phonenumbers.PhoneNumberFormat.INTERNATIONAL), ""


def controler(df: pd.DataFrame, region: str | None = None) -> tuple[pd.DataFrame, dict]:
    """(tableau dont les numéros refusés sont vides, nombre de refus par motif)."""
    df, motifs = df.copy(), Counter()
    if "telephone" not in df.columns:
        return df, {}
    for i, brut in df["telephone"].items():
        numero, motif = normaliser(brut, region)
        df.at[i, "telephone"] = numero
        if motif:
            motifs[motif] += 1
    maximum = CONFIG["controle_numeros"]["etablissements_par_numero"]
    if maximum and "nom" in df.columns:
        par_numero = df[df["telephone"].ne("")].groupby("telephone")["nom"].nunique()
        partages = set(par_numero[par_numero > maximum].index)
        if partages:
            masque = df["telephone"].isin(partages)
            motifs[f"partagé par plus de {maximum} établissements"] += int(masque.sum())
            df.loc[masque, "telephone"] = ""
    return df, dict(motifs)


def resume(motifs: dict) -> str:
    """Phrase pour la réponse de l'agent : « 4 numéro(s) retiré(s) par le contrôle : invalide pour le pays 3, ... »."""
    if not motifs:
        return ""
    return f"{sum(motifs.values())} numéro(s) retiré(s) par le contrôle : " + ", ".join(f"{m} {n}" for m, n in motifs.items()) + "."
