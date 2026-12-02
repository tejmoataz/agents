"""
AUDIT des établissements Chauds d'A2 – LECTURE SEULE (aucune écriture dans MongoDB, aucun appel LLM, aucun réseau).

    python -m agents.a2 --audit-chauds            (ou : python -m outils.audit_chauds)

Écrit un classeur Excel de TRAVAIL INTERNE dans donnees/exports : il contient des titres d'articles (qui peuvent citer des personnes). Le dossier donnees/ est
ignoré par git : ce fichier ne doit jamais être commité ni partagé. Le module refuse d'écrire ailleurs que sous donnees/.

Titres et verdicts ne sont pas gardés dans MongoDB (RGPD) : ils sont retrouvés, par le LIEN de l'article, dans le dernier résultat de collecte complète
(journaux/dernier_resultat_a2.pkl : titre, verdict oui/non/incertain) et dans les onglets « Articles du jour » des classeurs de veille (titre seulement).
Un cas sans correspondance garde son lien et reçoit « titre indisponible » / « verdict indisponible ».
Le fichier .pkl est le résultat sauvegardé par ce même projet (pickle de confiance : ne jamais en charger un qui vient d'ailleurs).
"""
from __future__ import annotations

import glob
import pickle
from datetime import datetime
from pathlib import Path

import pandas as pd
from openpyxl import Workbook, load_workbook

from config import CONFIG, RACINE
from outils import export_excel, referentiel

A = CONFIG["audit_chauds"]
G = A["groupes"]
STRICT, LARGE_PLUS, VIOLENCE = set(G["harcelement_strict"]), set(G["harcelement_large_en_plus"]), set(G["violence"])
TYPES_A_CONTROLER, RELATIONS_A_CONTROLER, ADULTES = set(A["types_a_controler"]), set(A["relations_a_controler"]), A["relation_adultes"]
MOTIFS = {"type": "faits « autre », « plainte » ou « enquête » seuls", "relation": "relation « entre adultes » ou « non précisé »",
          "un_journal": "un seul journal", "verdict_incertain": "verdict de vérification « incertain »", "date_vide": "date du fait inconnue"}
# Variantes du critère « contrôlé » : un établissement est contrôlé s'il a au moins un cas chaud sans AUCUN des motifs de la variante.
VARIANTES = {
    "V1 – les 3 critères demandés (type, relation, un seul journal) + verdict incertain + date inconnue": {"type", "relation", "un_journal", "verdict_incertain", "date_vide"},
    "V2 – V1 sans le critère « un seul journal »": {"type", "relation", "verdict_incertain", "date_vide"},
    "V3 – V2, mais « non précisé » accepté (seul « entre adultes » bloque)": {"type", "adultes", "verdict_incertain", "date_vide"},
    "V4 – V3 sans verdict ni date (seulement le type de fait et « entre adultes »)": {"type", "adultes"},
}


def _s(v) -> str:
    return "" if v is None or (isinstance(v, float) and v != v) else str(v).strip()


def _lien(url) -> str:
    return _s(url).split("#")[0]


# ---------------------------------------------------------------------------
# Titres et verdicts retrouvés dans les anciens fichiers
# ---------------------------------------------------------------------------
def index_articles(racine: Path = RACINE) -> dict[str, dict]:
    """{lien : {titre, verdict, raison, source}} : d'abord le pickle de la collecte complète (avec verdict), puis les onglets « Articles du jour » des veilles."""
    index: dict[str, dict] = {}
    pkl = racine / A["pickle"]
    if pkl.exists():
        with pkl.open("rb") as f:
            r = pickle.load(f)
        jour = datetime.fromtimestamp(pkl.stat().st_mtime).strftime("%Y-%m-%d")
        for _, a in r["cas"].iterrows():
            index.setdefault(_lien(a["lien"]), {"titre": _s(a["titre"]), "verdict": _s(a.get("verdict")), "raison": _s(a.get("raison_verification")),
                                                "source": f"collecte complète du {jour}"})
        for _, e in r["episodes"].iterrows():                      # liens des épisodes absents des articles (titre seulement)
            for lien, titre in zip(e["sources"], list(e["titres"]) + [""] * len(e["sources"])):
                if titre:
                    index.setdefault(_lien(lien), {"titre": _s(titre), "verdict": "", "raison": "", "source": f"collecte complète du {jour}"})
    for fichier in sorted(glob.glob(str(racine / A["classeurs_veille"]))):
        classeur = load_workbook(fichier)
        if "Articles du jour" not in classeur.sheetnames:
            continue
        feuille = classeur["Articles du jour"]
        entetes = [c.value for c in feuille[1]]
        if "Titre" not in entetes or "Lien" not in entetes:
            continue
        i_titre, i_lien = entetes.index("Titre"), entetes.index("Lien")
        jour = Path(fichier).stem.split("_")[2]
        for ligne in feuille.iter_rows(min_row=2):
            cellule = ligne[i_lien]
            lien = _lien(cellule.hyperlink.target if cellule.hyperlink else cellule.value)
            if lien.startswith("http"):
                index.setdefault(lien, {"titre": _s(ligne[i_titre].value), "verdict": "", "raison": "", "source": f"veille du {jour}"})
    return index


# ---------------------------------------------------------------------------
# Lecture des Chauds
# ---------------------------------------------------------------------------
def groupe(faits: set[str]) -> str:
    """Groupe du cas, par priorité : harcèlement strict, puis large (moqueries, insultes), puis violence, puis autre."""
    if faits & STRICT:
        return "harcèlement strict"
    if faits & LARGE_PLUS:
        return "harcèlement large (moqueries, insultes)"
    if faits & VIOLENCE:
        return "violence"
    return "autre"


def _verdict_du_cas(liens: list[str], index: dict) -> tuple[str, str, str, str]:
    """(titre(s), verdict, raison, source du titre). Verdict : oui si un article est « oui », sinon incertain, sinon vide ; « indisponible » si aucun lien retrouvé."""
    trouves = [index[l] for l in liens if l in index]
    if not trouves:
        return "titre indisponible", "verdict indisponible", "", "indisponible"
    verdicts = [t["verdict"] for t in trouves if t["verdict"]]
    verdict = "oui" if "oui" in verdicts else ("incertain" if "incertain" in verdicts else (verdicts[0] if verdicts else "verdict indisponible"))
    raison = next((t["raison"] for t in trouves if t["raison"]), "")
    return " | ".join(dict.fromkeys(t["titre"] for t in trouves if t["titre"])) or "titre indisponible", verdict, raison, trouves[0]["source"]


def auditer(col=None, index: dict | None = None) -> dict:
    """Lit les Chauds (find uniquement) et renvoie {etablissements, cas}. Aucune écriture."""
    col = col if col is not None else referentiel.collection()
    index = index if index is not None else index_articles()
    etablissements, lignes = [], []
    projection = {"uai": 1, "nom": 1, "ville": 1, "departement": 1, "type": 1, "secteur": 1, "site_web": 1, "classification.statut": 1, "cas_harcelement": 1}
    for doc in col.find({"classification.statut": "chaud"}, projection):
        chauds = [c for c in doc.get("cas_harcelement") or [] if c.get("categorie") == "chaud"]
        base = {"UAI": doc.get("uai") or doc["_id"], "Établissement": _s(doc.get("nom")), "Ville": _s(doc.get("ville")), "Département": _s(doc.get("departement")),
                "Type": _s(doc.get("type")), "Secteur": _s(doc.get("secteur")), "Site web": "oui" if _s(doc.get("site_web")) else "non"}
        drapeaux_cas = []
        for c in chauds:
            faits = {f for f in _s(c.get("faits")).split(", ") if f}
            liens = [_lien(l) for l in c.get("sources") or []]
            titre, verdict, raison, source = _verdict_du_cas(liens, index)
            relation, nb = _s(c.get("relation")), int(c.get("nb_journaux") or len(c.get("journaux") or []) or 1)
            drapeaux = {"type": bool(faits) and faits <= TYPES_A_CONTROLER or not faits, "relation": relation in RELATIONS_A_CONTROLER or not relation,
                        "adultes": relation == ADULTES, "un_journal": nb <= 1, "verdict_incertain": verdict == "incertain", "date_vide": not _s(c.get("date"))}
            drapeaux_cas.append(drapeaux)
            bloquants = [k for k in MOTIFS if drapeaux[k]]
            lignes.append({**base, "Date": _s(c.get("date")), "Faits": ", ".join(sorted(faits)), "Groupe": groupe(faits), "Relation": relation or "non précisé",
                           "Nb journaux": nb, "Journaux": ", ".join(c.get("journaux") or []), "Titre": titre, "Verdict": verdict, "Raison de la vérification": raison,
                           "Source du titre": source, "Validé à la main": "oui" if c.get("decision") else "",
                           "À contrôler": "oui" if bloquants else "", "Motifs": " ; ".join(MOTIFS[k] for k in bloquants),
                           **{f"Article {k + 1}": liens[k] if k < len(liens) else "" for k in range(3)},
                           "_faits": faits, "_drapeaux": drapeaux})
        etab = {**base, "Cas chauds": len(chauds), "Groupes": ", ".join(sorted({groupe({f for f in _s(c.get('faits')).split(', ') if f}) for c in chauds})),
                "Sans aucun cas chaud": "oui" if not chauds else ""}
        for nom, interdits in VARIANTES.items():
            etab[nom] = bool(chauds) and any(not any(d[k] for k in interdits) for d in drapeaux_cas)
        etablissements.append(etab)
    return {"etablissements": pd.DataFrame(etablissements), "cas": pd.DataFrame(lignes)}


# ---------------------------------------------------------------------------
# Résumé et Excel
# ---------------------------------------------------------------------------
def resume(r: dict) -> pd.DataFrame:
    e, c = r["etablissements"], r["cas"]
    lignes: list[tuple[str, object]] = [("Date de l'audit", datetime.now().strftime("%Y-%m-%d %H:%M")), ("Mode", "LECTURE SEULE (rien n'a été écrit)"),
                                        ("Établissements Chauds", len(e)), ("   dont avec un site web", int((e["Site web"] == "oui").sum()) if len(e) else 0),
                                        ("   dont sans aucun cas chaud (rejet humain ou remplacement)", int((e["Sans aucun cas chaud"] == "oui").sum()) if len(e) else 0),
                                        ("Cas chauds (un établissement peut en avoir plusieurs)", len(c))]
    if len(c):
        strict, large = c["Groupe"] == "harcèlement strict", c["Groupe"].isin(["harcèlement strict", "harcèlement large (moqueries, insultes)"])
        lignes += [("CAS DE HARCÈLEMENT – STRICT (harcèlement, cyberharcèlement, harcèlement sexuel)", int(strict.sum())),
                   ("   établissements concernés", c.loc[strict, "UAI"].nunique()),
                   ("CAS DE HARCÈLEMENT – LARGE (strict + moqueries ou exclusion + insultes)", int(large.sum())),
                   ("   établissements concernés", c.loc[large, "UAI"].nunique())]
        lignes += [(f"Cas – groupe « {g} »", int(n)) for g, n in c["Groupe"].value_counts().items()]
        brut = pd.Series([f for fs in c["_faits"] for f in fs]).value_counts()
        lignes += [(f"Cas contenant le fait « {f} »", int(n)) for f, n in brut.items()]
        lignes += [(f"Cas – relation « {k} »", int(n)) for k, n in c["Relation"].value_counts().items()]
        lignes += [("Cas rapportés par 1 journal", int((c["Nb journaux"] == 1).sum())), ("Cas rapportés par 2 journaux", int((c["Nb journaux"] == 2).sum())),
                   ("Cas rapportés par 3 journaux ou plus", int((c["Nb journaux"] >= 3).sum()))]
        lignes += [(f"Cas « à contrôler » – motif : {t}", int(sum(1 for d in c["_drapeaux"] if d[k]))) for k, t in MOTIFS.items()]
        lignes += [("Cas « à contrôler » (au moins un motif)", int((c["À contrôler"] == "oui").sum())),
                   ("Cas validés à la main", int((c["Validé à la main"] == "oui").sum())),
                   ("Cas dont le titre est indisponible (lien non retrouvé dans les anciens fichiers)", int((c["Titre"] == "titre indisponible").sum())),
                   ("Cas dont le verdict est indisponible", int((c["Verdict"] == "verdict indisponible").sum())),
                   ("Cas au verdict « incertain »", int((c["Verdict"] == "incertain").sum()))]
    for nom in VARIANTES:
        if len(e):
            lignes += [(f"ÉTABLISSEMENTS CONTRÔLÉS – {nom}", int(e[nom].sum())), ("   dont avec un site web", int((e[nom] & (e["Site web"] == "oui")).sum()))]
    return pd.DataFrame(lignes, columns=["Indicateur", "Valeur"])


def ecrire_excel(r: dict, dossier: Path | None = None) -> Path:
    dossier = (dossier or RACINE / A["dossier_sortie"]).resolve()
    if not dossier.is_relative_to((RACINE / "donnees").resolve()):
        raise ValueError(f"Refusé : l'Excel de l'audit contient des titres d'articles et ne doit être écrit que sous donnees/ (ignoré par git). Dossier demandé : {dossier}")
    dossier.mkdir(parents=True, exist_ok=True)
    e, c = r["etablissements"], r["cas"]
    privees = lambda t: t[[x for x in t.columns if not x.startswith("_")]]
    colonnes_e = [x for x in e.columns if x not in VARIANTES]
    controle = e[colonnes_e].copy() if len(e) else e
    for n, nom in enumerate(VARIANTES, start=1):
        controle[f"Contrôlé V{n}"] = e[nom].map({True: "oui", False: ""}) if len(e) else []
    classeur = Workbook()
    classeur.remove(classeur.active)
    export_excel._feuille(classeur, "Résumé", resume(r))
    export_excel._feuille(classeur, "Établissements", controle)
    export_excel._feuille(classeur, "Cas", privees(c) if len(c) else c)
    export_excel._feuille(classeur, "À contrôler", privees(c[c["À contrôler"] == "oui"]) if len(c) else c)
    chemin = dossier / f"audit_chauds_{datetime.now():%Y%m%d_%H%M}.xlsx"
    classeur.save(chemin)
    return chemin


def lancer(col=None, index: dict | None = None, dossier: Path | None = None) -> dict:
    r = auditer(col, index)
    r["fichier"] = ecrire_excel(r, dossier)
    return r


def texte(r: dict) -> str:
    lignes = ["AUDIT DES CHAUDS – LECTURE SEULE (rien n'a été écrit dans la base)"]
    lignes += [f"  {i} : {v}" for i, v in resume(r).itertuples(index=False) if not str(i).startswith("Date")]
    chemin = r["fichier"]
    try:
        chemin = Path(chemin).relative_to(RACINE).as_posix()
    except ValueError:
        pass
    lignes.append(f"\nExcel de travail INTERNE (titres d'articles) : {chemin}\n  Ignoré par git (donnees/) : ne jamais le commiter ni le partager.")
    return "\n".join(lignes)


if __name__ == "__main__":
    from outils import affichage
    print(affichage.pour_terminal(texte(lancer())))
