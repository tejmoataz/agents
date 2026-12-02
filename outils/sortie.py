"""
Présentation d'une liste de résultats, pour tous les agents :
  - jusqu'à sortie.seuil_fichier résultats (5 par défaut) : affichés dans la discussion, sans fichier ;
  - au-delà : un fichier Excel est créé dans donnees/exports, et la discussion donne son chemin et un aperçu.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pandas as pd
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from config import CONFIG, RACINE

S = CONFIG.get("sortie", {})


def seuil() -> int:
    return int(S.get("seuil_fichier", 5))


def dossier() -> Path:
    d = RACINE / S.get("dossier", "donnees/exports")
    d.mkdir(parents=True, exist_ok=True)
    return d


def ecrire_excel(df: pd.DataFrame, nom: str) -> Path:
    chemin = dossier() / f"{nom}_{datetime.now():%Y%m%d_%H%M}.xlsx"
    with pd.ExcelWriter(chemin, engine="openpyxl") as ecrivain:
        df.to_excel(ecrivain, index=False, sheet_name="Résultats")
        feuille = ecrivain.sheets["Résultats"]
        for cellule in feuille[1]:
            cellule.font = Font(bold=True, color="FFFFFF")
            cellule.fill = PatternFill("solid", fgColor="1E3A4C")
            cellule.alignment = Alignment(vertical="center")
        feuille.freeze_panes = "A2"
        feuille.auto_filter.ref = feuille.dimensions
        for i, colonne in enumerate(df.columns, start=1):
            plus_long = max([len(str(colonne))] + [len(str(v)) for v in df[colonne].head(300)])
            feuille.column_dimensions[get_column_letter(i)].width = min(60, plus_long + 2)
    return chemin


def presenter(df: pd.DataFrame, nom: str, colonnes: list[str] | None = None, titre: str = "",
              seuil_fichier: int | None = None, colonnes_ecran: list[str] | None = None) -> str:
    """Texte à renvoyer à l'agent : le tableau si peu de lignes, sinon le chemin du fichier Excel et un aperçu."""
    if df is None or df.empty:
        return (titre + "\n" if titre else "") + "Aucun résultat."
    colonnes = [c for c in (colonnes or list(df.columns)) if c in df.columns]
    vue = df[colonnes].fillna("")
    limite = seuil() if seuil_fichier is None else seuil_fichier
    entete = f"{titre}\n" if titre else ""
    ecran = vue[[c for c in (colonnes_ecran or colonnes) if c in vue.columns]]      # l'écran peut montrer moins de colonnes
    if len(vue) <= limite:
        return f"{entete}{len(vue)} résultat(s) :\n" + ecran.to_string(index=False)
    chemin = ecrire_excel(vue, nom)
    return (f"{entete}{len(vue)} résultats : trop nombreux pour l'écran (plus de {limite}), "
            f"un fichier Excel a été créé :\n{chemin}\n\nAperçu des 3 premiers :\n{ecran.head(3).to_string(index=False)}")
