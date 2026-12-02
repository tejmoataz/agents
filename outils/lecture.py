"""
Lecture de fichiers pour l'import (bibliothèques 100 % Python, non bloquées par Windows).

  lire_document(chemin) -> liste de morceaux {"page": n, "texte": "..."}   (PDF, Word, texte, HTML)
  lire_tableau(chemin)  -> DataFrame                                       (CSV, Excel)
"""
import re
import zipfile
from pathlib import Path

import pandas as pd
from bs4 import BeautifulSoup
from pypdf import PdfReader

from config import CONFIG

R = CONFIG["import_fichier"]


def _compacter(texte: str) -> str:
    """Réduit les grands espaces d'alignement en « | » : les colonnes restent lisibles, avec 2 à 3 fois moins de texte."""
    texte = texte.replace("\r", " ")
    lignes = (re.sub(r" {3,}", " | ", ligne).strip(" |") for ligne in texte.splitlines())
    return "\n".join(ligne for ligne in lignes if ligne)


def _decouper(texte: str, page: int) -> list[dict]:
    taille = R["taille_morceau_caracteres"]
    if len(texte) <= taille:
        return [{"page": page, "texte": texte}]
    morceaux, courant = [], ""
    for ligne in texte.splitlines(keepends=True):     # on coupe entre deux lignes, jamais au milieu
        if len(courant) + len(ligne) > taille and courant:
            morceaux.append({"page": page, "texte": courant})
            courant = ""
        courant += ligne
    return morceaux + ([{"page": page, "texte": courant}] if courant else [])


def _texte_docx(chemin: Path) -> str:
    with zipfile.ZipFile(chemin) as archive:
        xml = archive.read("word/document.xml").decode("utf-8")
    xml = re.sub(r"</w:p>|<w:br/>|</w:tr>", "\n", xml).replace("</w:tc>", " | ")
    return re.sub(r"<[^>]+>", "", xml)


def lire_document(chemin: Path) -> list[dict]:
    extension = chemin.suffix.lower()
    if extension == ".pdf":
        pages = PdfReader(chemin).pages
        morceaux = []
        for numero, page in enumerate(pages, start=1):
            morceaux += _decouper(_compacter(page.extract_text(extraction_mode="layout") or ""), numero)
        return [m for m in morceaux if m["texte"].strip()]
    if extension == ".docx":
        texte = _texte_docx(chemin)
    elif extension in {".html", ".htm"}:
        texte = BeautifulSoup(chemin.read_text(encoding="utf-8", errors="ignore"), "html.parser").get_text("\n")
    else:
        texte = chemin.read_text(encoding="utf-8", errors="ignore")
    return _decouper(_compacter(texte), 1)


def lire_tableau(chemin: Path) -> pd.DataFrame:
    if chemin.suffix.lower() in {".xlsx", ".xls"}:
        return pd.read_excel(chemin, dtype=str).fillna("")
    return pd.read_csv(chemin, sep=None, engine="python", dtype=str, keep_default_na=False)
