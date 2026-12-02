"""
Valeur « type d'établissement » du score d'A2 (composante `type`) : catholique, privé sous contrat, privé hors contrat, public.

Les fichiers officiels donnent le secteur (public ou privé) et le type de contrat, mais pas la religion :
  - privé + nom qui évoque l'enseignement catholique (Sacré-Cœur, Notre-Dame, Saint-…, Institution…) -> « catholique »
    (le nom ne sert JAMAIS pour un établissement public : « Collège Saint-Exupéry » public reste public)
  - privé + « sous contrat » -> privé sous contrat (environ 95 % des privés sous contrat sont catholiques : c'est un bon indicateur)
  - privé + « hors contrat » -> privé hors contrat ; privé sans information de contrat -> prive_contrat_inconnu
  - public -> public ; secteur absent (établissement hors de France) -> inconnu
Les valeurs (de 0 à 1) et les mots sont dans config.yaml, section a2.score.
"""
from __future__ import annotations

import re
import unicodedata

from config import CONFIG

S = CONFIG["a2"]["score"]
VALEURS = S["type_etablissement"]


def _forme(texte) -> str:
    """« Sacré-C?ur » ou « Sacré-Cœur » -> ' sacre coeur ' (un « ? » entre deux lettres est un œ abîmé dans certains fichiers officiels)."""
    if not isinstance(texte, str):
        return " "
    t = texte.lower().replace("œ", "oe").replace("æ", "ae")
    t = re.sub(r"(?<=[a-zà-ÿ])\?(?=[a-zà-ÿ])", "oe", t)
    t = unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode("ascii")
    return " " + re.sub(r"[^a-z0-9]+", " ", t).strip() + " "


_CATHOLIQUE = [f" {_forme(m).strip()} " for m in S["mots_catholique"]]
_AUTRES = [f" {_forme(m).strip()} " for m in S["mots_non_catholique"]]


def categorie(secteur, contrat, nom) -> str:
    """'catholique', 'prive_sous_contrat', 'prive_hors_contrat', 'prive_contrat_inconnu', 'public' ou 'inconnu'."""
    s, c, n = _forme(secteur), _forme(contrat), _forme(nom)
    if "prive" in s:
        if any(m in n for m in _CATHOLIQUE) and not any(m in n for m in _AUTRES):
            return "catholique"
        regime = c + s                                   # certaines sources écrivent le contrat dans le secteur (« Privé sous contrat »)
        if "hors" in regime:
            return "prive_hors_contrat"
        if "sous" in regime or "association" in regime or "simple" in regime:
            return "prive_sous_contrat"
        return "prive_contrat_inconnu"
    if "public" in s:
        return "public"
    return "inconnu"


def valeur(secteur, contrat, nom) -> float:
    """Valeur de 0 à 1 de la composante `type` du score."""
    return float(VALEURS[categorie(secteur, contrat, nom)])
