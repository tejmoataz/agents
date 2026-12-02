"""
Présentation des résultats d'A2 dans Excel (lisible, filtrable, liens cliquables) et validation par Excel.

  exporter_resultat(resultat, simulation) -> classeur : Résumé, Chauds, À valider, Actions, Non trouvés
  exporter_a_valider()                    -> classeur des cas « à valider » de la base, avec une colonne Décision
  importer_decisions(chemin, par)         -> applique les décisions remplies (confirmer / rejeter)
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pandas as pd
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from config import CONFIG, RACINE
from outils import recherche_chauds as rc, referentiel

POLICE = Font(name="Arial", size=10)
ENTETE = Font(name="Arial", size=10, bold=True, color="FFFFFF")
FOND_ENTETE = PatternFill("solid", fgColor="1F4E78")
FOND_SAISIE = PatternFill("solid", fgColor="FFF2CC")          # cellules à remplir (Décision, Raison)
LIEN = Font(name="Arial", size=10, color="0563C1", underline="single")
NB_LIENS = 5                                                   # colonnes « Article 1..5 »
LARGEURS = {"Date": 11, "UAI": 10, "Établissement": 38, "Ville": 20, "Faits": 22, "Relation": 18, "Journaux": 30,
            "Nb journaux": 8, "Justification": 60, "Article": 12, "Titre": 70, "Décision": 12, "Raison": 30,
            "Secteur": 9, "Département": 20, "Chauds (cas)": 12, "Classe": 30, "Tièdes : incidents": 14, "À valider (cas)": 14, "Rattachement": 28, "Commune (article)": 18, "Nom dans l'article": 32, "Indicateur": 40,
            "Valeur": 14, "Premier article": 11, "Raison": 30, "Candidats": 70, "Correct ?": 10, "Commentaire": 30,
            "Type": 9, "Vérification": 50, "Nature": 34, "Nb cas": 8, "Types de faits": 30, "Relations": 26,
            "Premier": 11, "Dernier": 11, "Tous les articles": 60, "Aussi Tiède": 28, "Proposition de l'agent": 40,
            "Confiance": 10, "Pourquoi cette proposition": 45, "UAI choisi": 12, "Résumé": 60, "Journal": 22, "Lien": 10}


def _dossier() -> Path:
    dossier = RACINE / CONFIG["a2"]["dossier_exports"]
    dossier.mkdir(parents=True, exist_ok=True)
    return dossier


def _jour(iso) -> str:
    try:
        return datetime.fromisoformat(str(iso)[:10]).strftime("%d/%m/%Y")
    except ValueError:
        return str(iso or "")


def _feuille(classeur: Workbook, titre: str, tableau: pd.DataFrame, saisie: tuple = ()) -> None:
    f = classeur.create_sheet(titre)
    colonnes = list(tableau.columns)
    f.append(colonnes)
    for ligne in tableau.itertuples(index=False):
        f.append([("" if pd.isna(v) else v) if not isinstance(v, list) else ", ".join(map(str, v)) for v in ligne])
    for cellule in f[1]:
        cellule.font, cellule.fill = ENTETE, FOND_ENTETE
        cellule.alignment = Alignment(vertical="center", wrap_text=True)
    for rangee in f.iter_rows(min_row=2):
        for cellule in rangee:
            cellule.font = POLICE
            cellule.alignment = Alignment(vertical="top", wrap_text=True)
    for n, nom in enumerate(colonnes, start=1):
        f.column_dimensions[get_column_letter(n)].width = LARGEURS.get(nom, 16)
        if nom.startswith("Article") or nom == "Lien":  # liens cliquables
            for r in range(2, f.max_row + 1):
                c = f.cell(row=r, column=n)
                if str(c.value).startswith("http"):
                    c.hyperlink, c.value, c.font = c.value, "ouvrir", LIEN
        if nom in saisie:
            for r in range(2, f.max_row + 1):
                f.cell(row=r, column=n).fill = FOND_SAISIE
    f.freeze_panes = "A2"
    if f.max_row > 1:
        f.auto_filter.ref = f.dimensions


def _cas(episodes: pd.DataFrame, categorie: str) -> pd.DataFrame:
    e = episodes[episodes["categorie"].eq(categorie)].sort_values(["nb_journaux", "date"], ascending=False)
    tableau = pd.DataFrame({"Date": e["date"].map(_jour), "Premier article": e["date_premier"].map(_jour),
                            "Classe": e["classe"], "UAI": e["uai"], "Établissement": e["nom_base"], "Ville": e["ville_base"],
                            "Département": e["departement_base"].map(rc.nom_departement), "Secteur": e["secteur"],
                            "Faits": e["faits"], "Relation": e["relation"], "Nb journaux": e["nb_journaux"],
                            "Journaux": e["journaux"], "Justification": e["justification"]})
    if categorie != "chaud":
        tableau.insert(3, "Raison", e["raison"])
    for k in range(NB_LIENS):                          # un lien cliquable par article (une cellule = un lien)
        tableau[f"Article {k + 1}"] = e["sources"].map(lambda s, k=k: s[k] if k < len(s) else "")
    return tableau


def _sources(episodes: pd.DataFrame) -> pd.DataFrame:
    """Une ligne par article utilisé pour classer un cas (tous les liens, sans limite)."""
    lignes = [{"UAI": e["uai"], "Établissement": e["nom_base"], "Date": _jour(e["date"]),
               "Catégorie": {"chaud": "Chaud", "tiede": "Tiède (incident)"}.get(e["categorie"], "À valider"),
               "Titre": titre, "Lien": lien}
              for _, e in episodes.iterrows() for lien, titre in zip(e["sources"], e["titres"] + [""] * len(e["sources"]))]
    return pd.DataFrame(lignes)


def _controle_qualite(episodes: pd.DataFrame, actions: pd.DataFrame, taille: int = 50) -> pd.DataFrame:
    """Échantillon au hasard à vérifier à la main (Correct ? oui / non) : mesure du taux d'erreur."""
    chauds = episodes[episodes["categorie"].eq("chaud")]
    a = chauds.sample(min(taille, len(chauds)), random_state=1) if not chauds.empty else chauds
    b = actions.sample(min(taille, len(actions)), random_state=1) if not actions.empty else actions
    lignes = [{"Type": "Chaud", "Établissement": e["nom_base"], "Justification": e["justification"],
               "Article 1": e["sources"][0], "Correct ?": "", "Commentaire": ""} for _, e in a.iterrows()]
    lignes += [{"Type": "Action", "Établissement": r["nom_base"], "Justification": r["titre"],
                "Article 1": r["lien"], "Correct ?": "", "Commentaire": ""} for _, r in b.iterrows()]
    return pd.DataFrame(lignes, columns=["Type", "Établissement", "Justification", "Article 1", "Correct ?", "Commentaire"])


def _liste_deroulante(feuille, colonnes: list, nom: str, choix: str) -> None:
    validation = DataValidation(type="list", formula1=f'"{choix}"', allow_blank=True)
    feuille.add_data_validation(validation)
    lettre = get_column_letter(colonnes.index(nom) + 1)
    validation.add(f"{lettre}2:{lettre}{max(feuille.max_row, 2)}")


def _union(series) -> str:
    vus = []
    for valeur in series:
        for morceau in (valeur if isinstance(valeur, list) else str(valeur or "").split(", ")):
            if morceau and morceau not in vus and morceau != rc.NON_PRECISE:
                vus.append(morceau)
    return ", ".join(vus)


def _par_etablissement(episodes: pd.DataFrame, categorie: str, exclure: set = frozenset(),
                       autres: pd.DataFrame | None = None) -> pd.DataFrame:
    """Une ligne par établissement : tous ses types, tous ses cas (justification de chacun), TOUS ses articles."""
    e = episodes[episodes["categorie"].eq(categorie) & ~episodes["uai"].isin(exclure)].sort_values("date")
    lignes = []
    for uai, g in e.groupby("uai", sort=False):
        sources = list(dict.fromkeys(s for liste in g["sources"] for s in liste))
        domaines = {d for liste in g["domaines"] for d in liste}
        cas = [f"Cas {n} ({_jour(c['date_premier'])}" + (f" au {_jour(c['date'])}" if c["date"] != c["date_premier"] else "")
               + f") :\n{c['justification']}" for n, (_, c) in enumerate(g.iterrows(), start=1)]
        ligne = {"UAI": uai, "Établissement": g["nom_base"].iloc[0], "Ville": g["ville_base"].iloc[0],
                 "Département": rc.nom_departement(g["departement_base"].iloc[0]), "Secteur": g["secteur"].iloc[0],
                 "Nature": _union(g["classe"].str.replace("Tiède – ", "", regex=False)),
                 "Nb cas": len(g), "Types de faits": _union(g["faits"]), "Relations": _union(g["relation"]),
                 "Premier": _jour(g["date_premier"].min()), "Dernier": _jour(g["date"].max()),
                 "Nb journaux": max(len(domaines), 1), "Journaux": _union(g["journaux"]),
                 "Justification": "\n\n".join(cas), "Tous les articles": "\n".join(sources)}
        if autres is not None:
            aussi = autres[autres["uai"].eq(uai)]
            ligne["Aussi Tiède"] = _union(aussi["classe"].str.replace("Tiède – ", "", regex=False)) if not aussi.empty else ""
        for k in range(NB_LIENS):
            ligne[f"Article {k + 1}"] = sources[k] if k < len(sources) else ""
        lignes.append(ligne)
    tableau = pd.DataFrame(lignes)
    if categorie == "chaud" and not tableau.empty:
        tableau = tableau.drop(columns="Nature").sort_values(["Nb journaux", "Nb cas"], ascending=False)
    return tableau


def _a_verifier(lignes: pd.DataFrame) -> pd.DataFrame:
    if lignes.empty:
        return pd.DataFrame()
    v = lambda c: lignes[c] if c in lignes else ""
    proposition = [f"{n} ({u})" if u else "" for n, u in zip(v("proposition_nom") if "proposition_nom" in lignes else [""] * len(lignes),
                                                           v("proposition_uai") if "proposition_uai" in lignes else [""] * len(lignes))]
    return pd.DataFrame({
        "Date": lignes["date"].map(_jour), "Raison": lignes["raison"], "Nom dans l'article": v("etablissement"),
        "Commune (article)": v("commune"), "Faits": v("type_fait"), "Nature": v("nature"),
        "Candidats": v("candidats"), "Proposition de l'agent": proposition,
        "Confiance": v("proposition_confiance"), "Pourquoi cette proposition": v("proposition_raison"),
        "Titre": lignes["titre"], "Article 1": lignes["lien"], "Décision": "", "UAI choisi": "", "Commentaire": ""})


def exporter_resultat(resultat: dict, simulation: bool, nom: str | None = None, en_plus: dict | None = None) -> Path:
    """4 onglets : Résumé, Chauds, Tièdes (prévention + incidents, colonne Nature), À vérifier."""
    episodes, cas = resultat["episodes"], resultat["cas"]
    verifier = resultat.get("a_verifier", pd.DataFrame())
    classeur = Workbook()
    classeur.remove(classeur.active)
    chauds = set(episodes.loc[episodes["categorie"].eq("chaud"), "uai"]) if not episodes.empty else set()
    tiedes_ep = episodes[episodes["categorie"].eq("tiede")] if not episodes.empty else episodes
    feuille_chauds = _par_etablissement(episodes, "chaud", autres=tiedes_ep) if not episodes.empty else pd.DataFrame()
    feuille_tiedes = _par_etablissement(episodes, "tiede", exclure=chauds) if not episodes.empty else pd.DataFrame()
    compte = lambda c: int(episodes["categorie"].eq(c).sum()) if not episodes.empty else 0
    nature = lambda mot: int(feuille_tiedes["Nature"].str.contains(mot).sum()) if not feuille_tiedes.empty else 0
    raisons = verifier["raison"].value_counts() if not verifier.empty else pd.Series(dtype=int)
    resume = pd.DataFrame({"Indicateur": [
        "Mode", "Départements", "Articles lus", "Articles pertinents", "Faits extraits",
        "CHAUDS : établissements", "CHAUDS : cas (un établissement peut en avoir plusieurs)",
        "TIÈDES : établissements (sans cas Chaud)", "   dont prévention (lutte contre le harcèlement)",
        "   dont incident dans l'établissement", "   dont incident aux abords",
        "À VÉRIFIER : total", *[f"   {r}" for r in raisons.index],
        "Établissements introuvables retrouvés ou ajoutés à la base",
        "Établissements ambigus résolus par la recherche approfondie", "Rejetés par l'agent vérificateur (pas un vrai cas)",
        "Établissements trouvés en lisant l'article", "Cas renforcés par une 2e source", "Dépense Claude ($)"],
        "Valeur": ["SIMULATION (rien enregistré)" if simulation else "RÉEL (enregistré dans la base)",
                   len(resultat["departements"]), resultat["articles"], resultat["pertinents"], len(cas),
                   len(chauds), compte("chaud"), len(feuille_tiedes), nature("prévention"),
                   nature("dans l'établissement"), nature("aux abords"), len(verifier), *raisons.tolist(),
                   resultat.get("inconnus_retrouves", 0), resultat.get("resolus_par_recherche", 0),
                   len(resultat.get("rejetes", [])),
                   resultat.get("nommes_par_lecture", 0), resultat.get("renforces_par_seconde_source", 0),
                   round(resultat["depense_claude"], 3)]})
    if nom:                                                          # veille : pas de départements, la France entière
        resume.loc[resume["Indicateur"].eq("Départements"), "Valeur"] = "France entière"
    _feuille(classeur, "Résumé", resume)
    _feuille(classeur, "Chauds", feuille_chauds)
    _feuille(classeur, "Tièdes", feuille_tiedes)
    tableau = _a_verifier(verifier)
    if not tableau.empty:
        _feuille(classeur, "À vérifier", tableau, saisie=("Décision", "UAI choisi", "Commentaire"))
        _liste_deroulante(classeur["À vérifier"], list(tableau.columns), "Décision",
                          "accepter la proposition,choisir un autre UAI,rejeter")
    for titre, tableau in (en_plus or {}).items():                  # onglets propres à la veille (mode d'emploi, cas du jour, articles)
        _feuille(classeur, titre, tableau)
    if "Lisez-moi" in classeur.sheetnames:
        classeur.move_sheet("Lisez-moi", offset=-classeur.sheetnames.index("Lisez-moi"))     # le mode d'emploi s'ouvre en premier
    zone = resultat["departements"][0] if len(resultat["departements"]) == 1 else f"{len(resultat['departements'])}_departements"
    chemin = _dossier() / (f"A2_{nom}_{datetime.now():%Y%m%d_%H%M}.xlsx" if nom
                           else f"A2_{'simulation' if simulation else 'reel'}_{zone}_{datetime.now():%Y%m%d_%H%M}.xlsx")
    classeur.save(chemin)
    return chemin


def exporter_a_valider() -> Path | None:
    liste = rc.a_valider()
    if liste.empty:
        return None
    classeur = Workbook()
    mode = classeur.active
    mode.title = "Mode d'emploi"
    for ligne in [["Validation des cas rapportés par un seul journal"], [],
                  ["1. Onglet « À valider » : cliquer sur « ouvrir » pour lire l'article."],
                  ["2. Remplir UNIQUEMENT les cellules jaunes : Décision (liste : confirmer / rejeter) et Raison."],
                  ["3. Laisser la Décision vide pour décider plus tard. Ne pas modifier les autres colonnes."],
                  ["4. Enregistrer, puis lancer : python -m agents.a2 --importer-decisions <ce fichier> --par \"Prénom Nom\""],
                  [], ["Exemple de ligne remplie :"],
                  ["Décision = rejeter", "Raison = l'article parle d'une autre université"],
                  [], ["Confirmer = le fait est réel et concerne bien cet établissement -> il devient Chaud."],
                  ["Rejeter = mauvais établissement, pas un fait, source non fiable... -> le cas est écarté."]]:
        mode.append(ligne)
    for rangee in mode.iter_rows():
        for cellule in rangee:
            cellule.font = POLICE
    mode["A1"].font = Font(name="Arial", size=12, bold=True)
    mode.column_dimensions["A"].width = 100
    tableau = pd.DataFrame({"UAI": liste["uai"], "Date": liste["date"].map(_jour), "Établissement": liste["etablissement"],
                            "Ville": liste["ville"], "Pourquoi à valider": liste.get("raison", ""),
                            "Faits": liste["faits"], "Relation": liste["relation"],
                            "Justification": liste.get("justification", ""), "Journaux": liste["journal"],
                            "Article 1": liste["lien"], "Titre": liste["titre"], "Décision": "", "Raison": ""})
    _feuille(classeur, "À valider", tableau, saisie=("Décision", "Raison"))
    feuille = classeur["À valider"]
    _liste_deroulante(feuille, list(tableau.columns), "Décision", "confirmer,rejeter")
    chemin = _dossier() / f"A2_a_valider_{datetime.now():%Y%m%d_%H%M}.xlsx"
    classeur.save(chemin)
    return chemin


def importer_decisions(chemin: str, par: str) -> list[str]:
    feuille = pd.read_excel(chemin, sheet_name="À valider", dtype=str).fillna("")
    messages = []
    for _, ligne in feuille.iterrows():
        decision = ligne["Décision"].strip().lower()
        if decision not in {"confirmer", "rejeter"}:
            continue
        iso = datetime.strptime(ligne["Date"].strip(), "%d/%m/%Y").strftime("%Y-%m-%d")
        messages.append(rc.valider(ligne["UAI"].strip(), iso, confirmer=decision == "confirmer", par=par,
                                   raison=ligne["Raison"].strip()))
    return messages or ["Aucune décision remplie dans le fichier."]


def importer_a_verifier(chemin: str, par: str) -> list[str]:
    """Applique les décisions de l'onglet « À vérifier » :
    accepter la proposition / choisir un autre UAI -> le fait est rattaché à cet établissement et enregistré
    (Chaud, ou Tiède selon sa nature) ; rejeter -> écarté. Chaque décision est gardée (qui, quand, pourquoi)
    et le lien n'est plus jamais reproposé."""
    import re as _re
    from datetime import datetime as _dt, timezone as _tz
    feuille = pd.read_excel(chemin, sheet_name="À vérifier", dtype=str).fillna("")
    # « ouvrir » n'est que le texte affiché : la vraie adresse est dans le lien de la cellule
    onglet = load_workbook(chemin)["À vérifier"]
    entetes = [c.value for c in onglet[1]]
    colonne = entetes.index("Article 1") + 1
    feuille["Article 1"] = [(onglet.cell(row=r, column=colonne).hyperlink.target
                             if onglet.cell(row=r, column=colonne).hyperlink else str(onglet.cell(row=r, column=colonne).value or ""))
                            for r in range(2, len(feuille) + 2)]
    col_decisions = referentiel._base()["decisions_a_verifier"]
    messages, episodes = [], []
    for _, ligne in feuille.iterrows():
        decision, lien = ligne["Décision"].strip().lower(), ligne["Article 1"].strip()
        nom_article = ligne["Nom dans l'article"]
        if decision not in {"accepter la proposition", "choisir un autre uai", "rejeter"} or not lien:
            continue
        uai = ""
        if decision == "accepter la proposition":
            trouve = _re.search(r"\((\w{8})\)", ligne["Proposition de l'agent"])
            uai = trouve.group(1) if trouve else ""
        elif decision == "choisir un autre uai":
            uai = ligne["UAI choisi"].strip().upper()
        doc = referentiel.collection().find_one({"uai": uai}) if uai else None
        if decision != "rejeter" and not doc:
            messages.append(f"⚠ ligne ignorée (UAI introuvable) : {nom_article} – « {uai} »")
            continue
        col_decisions.update_one({"_id": lien}, {"$set": {
            "decision": decision, "uai": uai, "par": par, "commentaire": ligne["Commentaire"],
            "raison_initiale": ligne["Raison"], "date": _dt.now(_tz.utc).isoformat(timespec="seconds")}}, upsert=True)
        if decision == "rejeter":
            messages.append(f"rejeté : {nom_article}")
            continue
        nature = ligne["Nature"] or "cas"
        categorie = "chaud" if nature == "cas" else "tiede"
        classe = (rc.CLASSES["chaud"] if nature == "cas" else rc.CLASSES["prevention"] if nature == "action"
                  else rc.CLASSES["incident_interne"])
        jour = _dt.strptime(ligne["Date"], "%d/%m/%Y").strftime("%Y-%m-%d") if ligne["Date"] else _dt.now().strftime("%Y-%m-%d")
        domaine = rc.presse.domaine(lien)
        episode = {"uai": uai, "nom_base": doc["nom"], "ville_base": doc.get("ville", ""),
                   "departement_base": doc.get("departement", ""), "secteur": str(doc.get("secteur") or "").capitalize(),
                   "date": jour, "date_premier": jour, "faits": ligne["Faits"] or "autre", "relation": rc.NON_PRECISE,
                   "gravite": rc.TYPES.get(ligne["Faits"], rc.TYPES["autre"]), "journaux": [domaine],
                   "domaines": [domaine], "nb_journaux": 1, "sources": [lien], "titres": [], "nb_sources": 1,
                   "categorie": categorie, "classe": classe, "raison": f"décision humaine ({par})", "resume": "",
                   "verification": f"Validé par {par} le {_dt.now():%d/%m/%Y} ({ligne['Raison']})"}
        episode["justification"] = rc._justifier(pd.Series(episode))
        episodes.append(episode)
        messages.append(f"rattaché à {doc['nom']} ({uai}) : {classe}")
    if episodes:
        messages.append(f"Enregistrement : {rc.enregistrer({'episodes': pd.DataFrame(episodes, columns=rc.COLONNES_CAS)})}")
    return messages or ["Aucune décision remplie dans l'onglet « À vérifier »."]
