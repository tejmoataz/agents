"""
ÉCHANTILLON À ÉTIQUETER et COMPARAISON DES DÉFINITIONS DU CHAUD – LECTURE SEULE (aucune écriture dans MongoDB, aucun appel LLM, aucun réseau).

    python -m outils.audit_echantillon                    -> lit le dernier Excel d'audit (donnees/exports/audit_chauds_*.xlsx)
    python -m outils.audit_echantillon --excel FICHIER    -> lit cet Excel d'audit
    python -m outils.audit_echantillon --mongo            -> relit les Chauds dans MongoDB (lecture seule), comme --audit-chauds
    python -m outils.audit_echantillon --resultats FICHIER -> totaux par groupe, APRÈS que vous avez rempli la colonne « Ma décision »

Écrit un classeur Excel de TRAVAIL INTERNE dans donnees/exports (titres d'articles : peuvent citer des personnes ; donnees/ est ignoré par git ; ne jamais le
commiter ni le partager). Le module refuse d'écrire ailleurs que sous donnees/. Feuilles :
  - Lisez-moi     : comment étiqueter ;
  - Échantillon   : des cas tirés au hasard (même graine = même tirage), MÉLANGÉS : le groupe et le verdict ne sont pas affichés pour que le jugement soit aveugle ;
  - Définitions   : trois définitions possibles du Chaud (nombre d'établissements, de cas) et l'effet de « verdict incertain = à valider » ;
  - Clé           : MASQUÉE, relie chaque numéro à son groupe (ne la démasquez qu'après avoir fini d'étiqueter).
Groupes de l'échantillon (15 cas chacun par défaut) : A harcèlement strict + verdict « oui » ; B harcèlement strict + verdict autre que « oui » ;
C violence + verdict « oui » ; D violence + verdict autre que « oui » (« incertain », « indisponible » ou « non »).
La définition du Chaud n'est PAS modifiée : ce sont des chiffres pour décider.
"""
from __future__ import annotations

import argparse
import glob
from datetime import datetime
from pathlib import Path

import pandas as pd
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

from config import RACINE
from outils import audit_chauds as ac

GRAINE, PAR_GROUPE = 2026, 15
D_HARC, D_VIOL = "harcèlement", "violence (pas du harcèlement)"
D_FAUX, D_NSP = "faux (pas un cas dans cet établissement)", "je ne sais pas"
DECISIONS = [D_HARC, D_VIOL, D_FAUX, D_NSP]
COLONNES_ATTENDUES = ["UAI", "Établissement", "Ville", "Date", "Faits", "Groupe", "Relation", "Verdict", "Titre", "Article 1", "Site web"]
# Définitions possibles du Chaud : ensemble de faits dont UN SEUL suffit (None = tout cas chaud, c'est la définition actuelle).
DEFINITIONS = {
    "A – harcèlement seul (strict + moqueries ou exclusion, insultes)": set(ac.STRICT) | set(ac.LARGE_PLUS),
    "B – A + violences sexuelles, menaces, racket": set(ac.STRICT) | set(ac.LARGE_PLUS) | {"violences sexuelles", "menaces", "racket"},
    "C – actuelle : harcèlement + toute violence": None,
}
LIBELLES_GROUPES = {"A": "A – harcèlement strict, verdict « oui »", "B": "B – harcèlement strict, verdict autre que « oui »",
                    "C": "C – violence, verdict « oui »", "D": "D – violence, verdict autre que « oui »"}


# ---------------------------------------------------------------------------
# Lecture des cas : Excel d'audit ou MongoDB
# ---------------------------------------------------------------------------
def dernier_audit(racine: Path | None = None) -> Path:
    fichiers = sorted(glob.glob(str((racine or RACINE) / "donnees" / "exports" / "audit_chauds_*.xlsx")))
    if not fichiers:
        raise FileNotFoundError("Aucun Excel d'audit dans donnees/exports : lancez d'abord  python -m agents.a2 --audit-chauds")
    return Path(fichiers[-1])


def lire_cas_excel(chemin: Path) -> pd.DataFrame:
    """Feuille « Cas » de l'Excel d'audit. Un lien affiché sous un autre texte est lu par son adresse réelle."""
    classeur = load_workbook(chemin)
    if "Cas" not in classeur.sheetnames:
        raise ValueError(f"Ce n'est pas un Excel d'audit des Chauds (feuille « Cas » absente) : {chemin}")
    feuille = classeur["Cas"]
    entetes = [c.value for c in feuille[1]]
    lignes = []
    for ligne in feuille.iter_rows(min_row=2):
        d = {}
        for h, cellule in zip(entetes, ligne):
            if h is None:
                continue
            lien = cellule.hyperlink.target if (str(h).startswith("Article") and cellule.hyperlink and cellule.hyperlink.target) else None
            valeur = lien or cellule.value
            d[h] = "" if valeur is None else str(valeur)
        lignes.append(d)
    cas = pd.DataFrame(lignes)
    manque = [h for h in COLONNES_ATTENDUES if h not in cas.columns]
    if manque:
        raise ValueError(f"Colonnes absentes de la feuille « Cas » : {', '.join(manque)}")
    return cas


def lire_cas_mongo(col=None, index: dict | None = None) -> pd.DataFrame:
    """Relit les Chauds dans MongoDB (find seulement) avec le même code que --audit-chauds ; mêmes colonnes que la feuille « Cas »."""
    cas = ac.auditer(col, index)["cas"]
    if cas.empty:
        return pd.DataFrame(columns=COLONNES_ATTENDUES)
    return cas[[c for c in cas.columns if not c.startswith("_")]].astype(str)


# ---------------------------------------------------------------------------
# Définitions du Chaud et effet de « incertain = à valider »
# ---------------------------------------------------------------------------
def _faits(cas: pd.DataFrame) -> pd.Series:
    return cas["Faits"].map(lambda s: {f for f in str(s).split(", ") if f})


def definitions(cas: pd.DataFrame) -> pd.DataFrame:
    """Pour chaque définition : établissements (et avec site web), cas, et ce que deviennent les établissements si un verdict « incertain » ne compte plus.
    Un verdict « indisponible » (cas apparus depuis la dernière collecte complète) n'est PAS incertain : il continue de compter."""
    faits, incertain = _faits(cas), cas["Verdict"].eq("incertain")
    lignes = []
    for nom, ensemble in DEFINITIONS.items():
        retenu = pd.Series(True, index=cas.index) if ensemble is None else faits.map(lambda f: bool(f & ensemble))
        etablissements = cas.loc[retenu, "UAI"].nunique()
        restent = cas.loc[retenu & ~incertain, "UAI"].nunique()
        lignes.append({"Définition": nom, "Établissements": etablissements, "dont avec site web": cas.loc[retenu & cas["Site web"].eq("oui"), "UAI"].nunique(),
                       "Cas": int(retenu.sum()), "Restent Chauds si « incertain » = à valider": restent,
                       "Perdraient leur seul cas Chaud": etablissements - restent})
    return pd.DataFrame(lignes)


# ---------------------------------------------------------------------------
# Échantillon
# ---------------------------------------------------------------------------
def groupes(cas: pd.DataFrame) -> dict[str, pd.DataFrame]:
    strict, violence, oui = cas["Groupe"].eq("harcèlement strict"), cas["Groupe"].eq("violence"), cas["Verdict"].eq("oui")
    return {"A": cas[strict & oui], "B": cas[strict & ~oui], "C": cas[violence & oui], "D": cas[violence & ~oui]}


def tirer(cas: pd.DataFrame, par_groupe: int = PAR_GROUPE, graine: int = GRAINE) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(échantillon mélangé avec numéros, nombre de cas disponibles et tirés par groupe). Un groupe trop petit est pris en entier."""
    morceaux, comptes = [], []
    for lettre, dispo in groupes(cas).items():
        pris = dispo.sample(n=min(par_groupe, len(dispo)), random_state=graine)
        morceaux.append(pris.assign(_lettre=lettre))
        comptes.append({"Groupe": LIBELLES_GROUPES[lettre], "Cas disponibles": len(dispo), "Cas tirés": len(pris)})
    tirage = pd.concat(morceaux, ignore_index=True) if morceaux else cas.iloc[0:0]
    tirage = tirage.sample(frac=1, random_state=graine).reset_index(drop=True)          # mélangé : on ne devine pas le groupe
    tirage.insert(0, "N°", range(1, len(tirage) + 1))
    return tirage, pd.DataFrame(comptes)


# ---------------------------------------------------------------------------
# Excel de travail
# ---------------------------------------------------------------------------
LISEZ_MOI = [
    "COMMENT ÉTIQUETER (environ 30 minutes pour 60 cas)",
    "Pour chaque ligne de la feuille « Échantillon », lisez le titre ; ouvrez le lien si le titre ne suffit pas. Dans la colonne « Ma décision », choisissez :",
    f"  • {D_HARC} : harcèlement, cyberharcèlement, harcèlement sexuel, moqueries ou exclusion répétées, ENTRE membres de cet établissement ;",
    f"  • {D_VIOL} : agression, violences, violences sexuelles, menaces ou racket entre membres de cet établissement, mais pas du harcèlement ;",
    f"  • {D_FAUX} : un autre établissement, un autre sujet, une personne extérieure, une action de prévention, un article sans fait ;",
    f"  • {D_NSP} : ni le titre ni l'article ne permettent de trancher.",
    "Vous ne voyez ni le groupe ni le verdict de l'agent, pour que votre jugement ne soit pas influencé.",
    "La feuille « Clé » est masquée : ne la démasquez qu'après avoir fini.",
    "Quand vous avez fini, enregistrez le fichier puis lancez :  python -m outils.audit_echantillon --resultats <ce fichier>",
    "Il affiche seulement des totaux par groupe (aucun titre) : ce sont eux que vous pouvez partager.",
    "",
    "FICHIER DE TRAVAIL INTERNE : il contient des titres d'articles qui peuvent citer des personnes. Ne le commitez pas, ne l'envoyez pas.",
]


def _entete(feuille, titres: list[str]) -> None:
    feuille.append(titres)
    for cellule in feuille[1]:
        cellule.font = Font(bold=True, color="FFFFFF")
        cellule.fill = PatternFill("solid", fgColor="305496")
        cellule.alignment = Alignment(vertical="center", wrap_text=True)
    feuille.freeze_panes = "A2"


def ecrire_excel(tirage: pd.DataFrame, defs: pd.DataFrame, comptes: pd.DataFrame, source: str, dossier: Path | None = None) -> Path:
    dossier = (dossier or RACINE / "donnees" / "exports").resolve()
    if not dossier.is_relative_to((RACINE / "donnees").resolve()):
        raise ValueError(f"Refusé : cet Excel contient des titres d'articles et ne doit être écrit que sous donnees/ (ignoré par git). Dossier demandé : {dossier}")
    dossier.mkdir(parents=True, exist_ok=True)
    classeur = Workbook()
    lisez = classeur.active
    lisez.title = "Lisez-moi"
    lisez.column_dimensions["A"].width = 150
    for ligne in LISEZ_MOI + ["", f"Source des cas : {source} ; tirage : graine {GRAINE}, {PAR_GROUPE} cas par groupe au plus."]:
        lisez.append([ligne])
    lisez["A1"].font = Font(bold=True)

    feuille = classeur.create_sheet("Échantillon")
    _entete(feuille, ["N°", "Établissement", "Ville", "Date", "Titre", "Lien", "Ma décision", "Commentaire"])
    for _, r in tirage.iterrows():
        feuille.append([int(r["N°"]), r["Établissement"], r["Ville"], r["Date"], r["Titre"], r["Article 1"], None, None])
        if str(r["Article 1"]).startswith("http"):
            feuille.cell(row=feuille.max_row, column=6).hyperlink = str(r["Article 1"])
        feuille.cell(row=feuille.max_row, column=5).alignment = Alignment(wrap_text=True, vertical="top")
    for colonne, largeur in zip("ABCDEFGH", (6, 34, 20, 12, 80, 45, 38, 30)):
        feuille.column_dimensions[colonne].width = largeur
    if len(tirage):
        liste = DataValidation(type="list", formula1='"' + ",".join(DECISIONS) + '"', allow_blank=True, showErrorMessage=True,
                               errorTitle="Choix", error="Choisissez une des quatre décisions de la liste.")
        feuille.add_data_validation(liste)
        liste.add(f"G2:G{len(tirage) + 1}")

    resume = classeur.create_sheet("Définitions")
    _entete(resume, list(defs.columns))
    for ligne in defs.itertuples(index=False):
        resume.append(list(ligne))
    resume.append([])
    resume.append(["Un verdict « indisponible » (cas apparus depuis la dernière collecte complète) n'est pas compté comme incertain."])
    resume.append(["Le statut ne baisse jamais automatiquement : les « perdraient leur seul cas Chaud » seraient une liste pour décision humaine tracée."])
    resume.append([])
    _entete_comptes = ["Groupe de l'échantillon", "Cas disponibles", "Cas tirés"]
    resume.append(_entete_comptes)
    for ligne in comptes.itertuples(index=False):
        resume.append(list(ligne))
    resume.column_dimensions["A"].width = 64
    for colonne in "BCDEF":
        resume.column_dimensions[colonne].width = 26

    cle = classeur.create_sheet("Clé")
    _entete(cle, ["N°", "Groupe", "Verdict", "Faits", "Relation", "UAI"])
    for _, r in tirage.iterrows():
        cle.append([int(r["N°"]), LIBELLES_GROUPES[r["_lettre"]], r["Verdict"], r["Faits"], r["Relation"], r["UAI"]])
    cle.sheet_state = "hidden"
    chemin = dossier / f"audit_echantillon_{datetime.now():%Y%m%d_%H%M}.xlsx"
    classeur.save(chemin)
    return chemin


# ---------------------------------------------------------------------------
# Totaux après étiquetage
# ---------------------------------------------------------------------------
def resultats(chemin: Path) -> pd.DataFrame:
    """Totaux par groupe d'après la colonne « Ma décision » (feuille « Échantillon ») et la feuille masquée « Clé ». Aucun titre n'est renvoyé."""
    classeur = load_workbook(chemin)
    if "Échantillon" not in classeur.sheetnames or "Clé" not in classeur.sheetnames:
        raise ValueError(f"Ce n'est pas un fichier d'échantillon (feuille « Échantillon » ou « Clé » absente) : {chemin}")
    decisions = {int(l[0].value): (l[6].value or "").strip() for l in classeur["Échantillon"].iter_rows(min_row=2) if l[0].value is not None}
    lignes = []
    for l in classeur["Clé"].iter_rows(min_row=2):
        if l[0].value is not None:
            lignes.append({"Groupe": l[1].value, "Décision": decisions.get(int(l[0].value), "")})
    tous = pd.DataFrame(lignes, columns=["Groupe", "Décision"])
    sortie = []
    for groupe, morceau in list(tous.groupby("Groupe", sort=True)) + [("Ensemble", tous)]:
        n = morceau["Décision"].value_counts()
        harc, viol, faux, nsp = (int(n.get(d, 0)) for d in DECISIONS)
        sur = harc + viol + faux                                  # les « je ne sais pas » ne comptent ni pour ni contre
        sortie.append({"Groupe": groupe, "Cas tirés": len(morceau), "Pas encore étiquetés": int((morceau["Décision"] == "").sum()), "harcèlement": harc,
                       "violence": viol, "faux": faux, "je ne sais pas": nsp,
                       "% harcèlement": round(100 * harc / sur) if sur else None, "% vrai cas (harcèlement ou violence)": round(100 * (harc + viol) / sur) if sur else None,
                       "% faux": round(100 * faux / sur) if sur else None})
    return pd.DataFrame(sortie)


# ---------------------------------------------------------------------------
def lancer(source: str = "excel", chemin_excel: Path | None = None, col=None, index: dict | None = None, dossier: Path | None = None,
           par_groupe: int = PAR_GROUPE) -> dict:
    if source == "mongo":
        cas, origine = lire_cas_mongo(col, index), "MongoDB (lecture seule)"
    else:
        chemin_excel = chemin_excel or dernier_audit()
        cas, origine = lire_cas_excel(chemin_excel), f"Excel d'audit {Path(chemin_excel).name}"
    defs = definitions(cas)
    tirage, comptes = tirer(cas, par_groupe)
    return {"source": origine, "cas": len(cas), "definitions": defs, "comptes": comptes, "tirage": tirage, "fichier": ecrire_excel(tirage, defs, comptes, origine, dossier)}


def texte(r: dict) -> str:
    L = [f"ÉCHANTILLON ET DÉFINITIONS DU CHAUD – LECTURE SEULE (rien n'a été écrit dans la base) – source : {r['source']} ({r['cas']} cas chauds)", "",
         "Trois définitions possibles du Chaud (établissements ayant au moins un cas qui correspond) :"]
    for d in r["definitions"].itertuples(index=False):
        L += [f"  {d[0]}", f"      {d[1]} établissements ({d[2]} avec site web), {d[3]} cas",
              f"      si « incertain » devenait « à valider » : {d[4]} restent Chauds, {d[5]} perdraient leur seul cas Chaud"]
    L += ["", "Échantillon à étiqueter (cas tirés au hasard, mélangés) :"]
    L += [f"  {c['Groupe']} : {c['Cas tirés']} cas tirés sur {c['Cas disponibles']} disponibles" for _, c in r["comptes"].iterrows()]
    chemin = r["fichier"]
    try:
        chemin = Path(chemin).relative_to(RACINE).as_posix()
    except ValueError:
        pass
    L += ["", f"Excel de travail INTERNE (titres d'articles) : {chemin}", "  Ignoré par git (donnees/) : ne jamais le commiter ni le partager.",
          "  Remplissez la colonne « Ma décision », enregistrez, puis lancez :  python -m outils.audit_echantillon --resultats <fichier>"]
    return "\n".join(L)


def texte_resultats(tableau: pd.DataFrame) -> str:
    L = ["RÉSULTATS DE L'ÉTIQUETAGE (totaux seulement, aucun titre) :", ""]
    for r in tableau.itertuples(index=False):
        pct = lambda v: "?" if v is None or v != v else f"{int(v)} %"
        L.append(f"  {r[0]} : {r[1]} cas, {r[2]} pas encore étiquetés | harcèlement {r[3]}, violence {r[4]}, faux {r[5]}, je ne sais pas {r[6]}"
                 f" | % harcèlement {pct(r[7])}, % vrai cas {pct(r[8])}, % faux {pct(r[9])}")
    L += ["", "  Les pourcentages sont calculés sans les « je ne sais pas »."]
    return "\n".join(L)


if __name__ == "__main__":
    from outils import affichage
    parser = argparse.ArgumentParser(description="Échantillon à étiqueter et comparaison des définitions du Chaud (lecture seule).")
    parser.add_argument("--excel", metavar="FICHIER", help="Excel d'audit à lire (défaut : le dernier audit_chauds_*.xlsx de donnees/exports)")
    parser.add_argument("--mongo", action="store_true", help="relire les Chauds dans MongoDB (lecture seule) au lieu de l'Excel")
    parser.add_argument("--resultats", metavar="FICHIER", help="totaux par groupe d'un échantillon déjà étiqueté")
    parser.add_argument("--par-groupe", type=int, default=PAR_GROUPE, help=f"cas tirés par groupe (défaut {PAR_GROUPE})")
    a = parser.parse_args()
    if a.resultats:
        print(affichage.pour_terminal(texte_resultats(resultats(Path(a.resultats)))))
    else:
        print(affichage.pour_terminal(texte(lancer("mongo" if a.mongo else "excel", Path(a.excel) if a.excel else None, par_groupe=a.par_groupe))))
