"""
A1b – IMPORT de la saisie manuelle LinkedIn (étape 5). Aucune requête réseau, aucune lecture de LinkedIn, MongoDB et Odoo ne sont pas touchés.

    python -m outils.decideurs --importer-linkedin donnees/exports/FICHIER.xlsx --simulation     -> totaux seulement, aucun fichier écrit
    python -m outils.decideurs --importer-linkedin donnees/exports/FICHIER.xlsx                  -> écrit un NOUVEL Excel sous donnees/exports (le fichier d'origine n'est jamais modifié)

La feuille « LinkedIn à consulter » donne, pour chaque personne sans LinkedIn, deux liens GOOGLE à ouvrir à la main (profil LinkedIn probable : nom, établissement et ville entre guillemets + site:linkedin.com/in ; vérification du poste actuel). L'import ne lit pas ces liens : il retrouve ses colonnes par leur NOM, donc un ancien Excel reste importable.
La personne qui saisit remplit, dans une copie de l'Excel d'A1b, la feuille « LinkedIn à consulter » : « LinkedIn (saisi à la main) », « Email (saisi à la main) »,
« Téléphone (saisi à la main) » et « Date de saisie » (AAAA-MM-JJ). L'import relit ces lignes, les valide, et les intègre à la feuille « Personnes » du nouvel Excel avec la source
« LinkedIn (saisie manuelle) » et la date de saisie (colonne « Sources et dates des coordonnées »). Le nom du nouvel Excel contient la date et l'heure : un fichier existant n'est jamais écrasé.

Rapprochement d'une personne : UAI + nom + prénom, sans tenir compte des accents, des majuscules ni des espaces en trop.
Une valeur déjà présente n'est jamais remplacée. Un doublon, une personne introuvable, un lien qui n'est pas un profil LinkedIn, un email factice, un numéro invalide,
une date absente, mal écrite ou dans le futur : refusés, avec leur motif dans la colonne « Résultat de l'import ». Le résumé affiché ne contient que des totaux (aucun nom).
"""
from __future__ import annotations

import re
from collections import Counter
from copy import copy
from datetime import date, datetime
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from outils import decideurs as d

SOURCE_MANUELLE = "LinkedIn (saisie manuelle)"
FEUILLE_LINKEDIN, FEUILLE_PERSONNES, COLONNE_RESULTAT = "LinkedIn à consulter", "Personnes", "Résultat de l'import"
SAISIES = {"linkedin": "LinkedIn (saisi à la main)", "email": "Email (saisi à la main)", "tel": "Téléphone (saisi à la main)", "date": "Date de saisie"}
COLONNES_PERSONNES = ("UAI", "Nom", "Prénom", "Email(s)", "Téléphone(s)", "LinkedIn", "Sources et dates des coordonnées", "Site web de l'établissement")

M_INTROUVABLE = "personne introuvable"
M_DATE = "date de saisie absente ou invalide (AAAA-MM-JJ attendu)"
M_FUTUR = "date de saisie dans le futur"
M_DOUBLON = "doublon (personne déjà importée dans ce fichier)"
M_LIEN = "lien LinkedIn invalide (le profil d'une personne est attendu)"
M_EMAIL = "email invalide ou factice"
M_TEL = "téléphone invalide"


def _norm(x) -> str:
    """Minuscules, sans accents, espaces en trop retirés."""
    return re.sub(r"\s+", " ", d._n(str(x or ""))).strip()


def cle_personne(uai, nom, prenom) -> tuple[str, str, str]:
    return (re.sub(r"\s+", "", str(uai or "")).upper(), _norm(nom), _norm(prenom))


def _jour(valeur) -> date | None:
    """Date de saisie : texte AAAA-MM-JJ ou cellule de date d'Excel ; None sinon."""
    if isinstance(valeur, datetime):
        return valeur.date()
    if isinstance(valeur, date):
        return valeur
    texte = str(valeur or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", texte):
        try:
            return datetime.strptime(texte, "%Y-%m-%d").date()
        except ValueError:
            return None
    return None


def linkedin_propre(brut: str) -> str | None:
    """Adresse d'un profil LinkedIn sans paramètres ni barre finale ; None si ce n'est pas un profil de personne."""
    adresse = brut.strip().split("?")[0].split("#")[0].rstrip("/")
    if re.match(r"^(?:[a-z]{2,3}\.)?linkedin\.com/", adresse, re.I):
        adresse = "https://" + adresse
    return adresse if d._LINKEDIN_PERSONNE.match(adresse) else None


def _colonnes(feuille, noms, titre: str) -> dict[str, int]:
    entetes = {str(c.value).strip(): c.column for c in feuille[1] if c.value}
    manquantes = [n for n in noms if n not in entetes]
    if manquantes:
        raise ValueError(f"colonne manquante dans la feuille « {titre} » : {', '.join(manquantes)} (relancez la collecte pour obtenir un Excel à jour)")
    return entetes


def importer(fichier: Path, simulation: bool = True, dossier: Path | None = None, maintenant: datetime | None = None) -> dict:
    """Valide la saisie manuelle de `fichier` et, sans `simulation`, écrit un NOUVEL Excel. Le fichier d'origine n'est jamais modifié."""
    maintenant = maintenant or datetime.now()
    aujourdhui = maintenant.date()
    fichier = Path(fichier)
    if not fichier.exists():
        raise FileNotFoundError(f"fichier introuvable : {fichier}")
    dossier = (dossier or d.RACINE / "donnees" / "exports").resolve()
    if not simulation and not dossier.is_relative_to((d.RACINE / "donnees").resolve()):
        raise ValueError(f"Refusé : ce fichier contient des noms de personnes et ne doit être écrit que sous donnees/ (ignoré par git). Dossier demandé : {dossier}")
    classeur = load_workbook(fichier)
    for nom in (FEUILLE_LINKEDIN, FEUILLE_PERSONNES):
        if nom not in classeur.sheetnames:
            raise ValueError(f"feuille « {nom} » absente : ce n'est pas un Excel d'A1b")
    fl, fp = classeur[FEUILLE_LINKEDIN], classeur[FEUILLE_PERSONNES]
    cl = _colonnes(fl, ("UAI", "Nom", "Prénom", *SAISIES.values()), FEUILLE_LINKEDIN)
    cp = _colonnes(fp, COLONNES_PERSONNES, FEUILLE_PERSONNES)
    if COLONNE_RESULTAT in cl:
        col_resultat = cl[COLONNE_RESULTAT]
    else:
        col_resultat = fl.max_column + 1
        entete = fl.cell(1, col_resultat, COLONNE_RESULTAT)
        modele = fl.cell(1, col_resultat - 1)
        entete.font, entete.fill, entete.alignment = copy(modele.font), copy(modele.fill), copy(modele.alignment)
        fl.column_dimensions[get_column_letter(col_resultat)].width = 60
    index: dict[tuple, list[int]] = {}
    for i in range(2, fp.max_row + 1):
        index.setdefault(cle_personne(fp.cell(i, cp["UAI"]).value, fp.cell(i, cp["Nom"]).value, fp.cell(i, cp["Prénom"]).value), []).append(i)

    def cellule(ligne: int, nom: str):
        return fp.cell(ligne, cp[nom])

    def ajouter_source(ligne: int, texte: str) -> None:
        c = cellule(ligne, "Sources et dates des coordonnées")
        c.value = (str(c.value) + "\n" if c.value else "") + texte

    def appliquer(ligne: int, champ: str, valeur: str, type_: str, jour: date) -> bool:
        """Écrit la valeur dans la feuille Personnes ; False si elle y est déjà (une valeur existante n'est jamais remplacée)."""
        if champ == "LinkedIn":
            c = cellule(ligne, "LinkedIn")
            if str(c.value or "").strip():
                return False
            c.value, etiquette = valeur, f"LinkedIn {valeur}"
        elif champ == "email":
            c = cellule(ligne, "Email(s)")
            if valeur.lower() in str(c.value or "").lower():
                return False
            c.value, etiquette = (str(c.value) + " ; " if c.value else "") + f"{valeur} ({type_})", f"Email {valeur}"
        else:
            c = cellule(ligne, "Téléphone(s)")
            existants = {re.sub(r"\D", "", p.split(" (")[0])[-9:] for p in str(c.value or "").split(" ; ") if p.strip()}
            if re.sub(r"\D", "", valeur)[-9:] in existants:
                return False
            c.value, etiquette = (str(c.value) + " ; " if c.value else "") + f"{valeur} ({type_})", f"Téléphone {valeur}"
        ajouter_source(ligne, f"{etiquette} : {SOURCE_MANUELLE} ({jour:%Y-%m-%d})")
        return True

    refus, par_champ = Counter(), Counter()
    lues = ignorees = importees = lignes_avec_refus = deja_present = 0
    importes: set[tuple] = set()
    for i in range(2, fl.max_row + 1):
        valeur = lambda nom: fl.cell(i, cl[nom]).value
        saisi = {k: str(valeur(SAISIES[k]) or "").strip() for k in ("linkedin", "email", "tel")}
        if not any(saisi.values()):
            ignorees += 1
            fl.cell(i, col_resultat, "ignorée : rien saisi")
            continue
        lues += 1
        cle = cle_personne(valeur("UAI"), valeur("Nom"), valeur("Prénom"))
        cibles = index.get(cle)
        jour = _jour(valeur(SAISIES["date"]))
        motif = (M_INTROUVABLE if not cibles else M_DATE if jour is None else M_FUTUR if jour > aujourdhui else M_DOUBLON if cle in importes else None)
        if motif:
            refus[motif] += 1
            lignes_avec_refus += 1
            fl.cell(i, col_resultat, "refusé : " + motif)
            continue
        hote = d._hote(str(cellule(cibles[0], "Site web de l'établissement").value or ""))
        valides, textes_refus = [], []
        if saisi["linkedin"]:
            lien = linkedin_propre(saisi["linkedin"])
            valides.append(("LinkedIn", lien, "")) if lien else textes_refus.append((M_LIEN, M_LIEN))
        if saisi["email"]:
            e = d.email_publie(saisi["email"], hote)
            valides.append(("email", e[0], e[1])) if e else textes_refus.append((M_EMAIL, M_EMAIL))
        if saisi["tel"]:
            t = d.telephone_publie(saisi["tel"])
            if t:
                valides.append(("téléphone", t[0], t[1]))
            else:
                refus_tel = d.telephone_refuse(saisi["tel"])
                textes_refus.append((M_TEL, f"{M_TEL} ({refus_tel[1]})" if refus_tel else M_TEL))
        acceptes, presents = [], []
        for champ, valeur_ok, type_ in valides:
            if sum(appliquer(ligne, champ, valeur_ok, type_, jour) for ligne in cibles):
                acceptes.append(champ)
            else:
                presents.append(champ)
        if acceptes:
            importes.add(cle)
            importees += 1
            for champ in acceptes:
                par_champ[champ] += 1
        deja_present += len(presents)
        for generique, _ in textes_refus:
            refus[generique] += 1
        lignes_avec_refus += bool(textes_refus)
        morceaux = ([f"importé : {', '.join(acceptes)}"] if acceptes else []) + ([f"déjà présent : {', '.join(presents)}"] if presents else []) + [f"refusé : {detail}" for _, detail in textes_refus]
        fl.cell(i, col_resultat, " ; ".join(morceaux))
    chemin = None
    if not simulation:
        dossier.mkdir(parents=True, exist_ok=True)
        base = f"{fichier.stem}_importe_{maintenant:%Y%m%d_%H%M%S}"
        chemin, n = dossier / f"{base}.xlsx", 1
        while chemin.exists():                                              # jamais d'écrasement, même dans la même seconde
            n += 1
            chemin = dossier / f"{base}_{n}.xlsx"
        classeur.save(chemin)
    return {"lues": lues, "ignorees": ignorees, "importees": importees, "par_champ": par_champ, "deja_present": deja_present, "lignes_avec_refus": lignes_avec_refus,
            "refus": refus, "fichier": chemin, "simulation": simulation}


def texte(r: dict) -> str:
    """Totaux seulement : aucun nom, aucune adresse."""
    lignes = [f"IMPORT DE LA SAISIE MANUELLE LINKEDIN – {'SIMULATION (aucun fichier écrit)' if r['simulation'] else 'NOUVEL EXCEL ÉCRIT'} (totaux seulement, aucun nom ; aucune requête LinkedIn ; MongoDB et Odoo non touchés)",
              f"  Lignes avec une saisie : {r['lues']} · lignes vides ignorées : {r['ignorees']}",
              f"  Lignes importées : {r['importees']} (LinkedIn {r['par_champ']['LinkedIn']}, email {r['par_champ']['email']}, téléphone {r['par_champ']['téléphone']})",
              f"  Valeurs déjà présentes, non remplacées : {r['deja_present']}",
              f"  Lignes avec au moins un refus : {r['lignes_avec_refus']}"]
    lignes += [f"      refus : {m} : {k}" for m, k in r["refus"].most_common()]
    if r["fichier"]:
        try:
            chemin = Path(r["fichier"]).relative_to(d.RACINE).as_posix()
        except ValueError:
            chemin = str(r["fichier"])
        lignes += ["", f"Nouvel Excel de travail INTERNE (noms de personnes) : {chemin}", "  Le fichier d'origine n'a pas été modifié. Ignoré par git (donnees/) : ne jamais le commiter, ni le partager."]
    return "\n".join(lignes)
