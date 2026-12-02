"""
A2 hors de France : cas de harcèlement ou de violence rapportés par les médias dans les écoles et universités d'UNE VILLE,
sur une période (par défaut les 12 derniers mois), sans partir d'une liste d'établissements.

Deux recherches web (écoles, collèges et lycées ; universités et établissements supérieurs). Même règles que partout :
médias uniquement (pas de réseau social ni d'annuaire), source réellement trouvée obligatoire, aucun nom de personne.
Chaque cas est gardé même si l'établissement n'est pas nommé. La date est contrôlée ici : un fait hors période est écarté ;
une date approximative ou absente est signalée. Un seul agent, presse locale moins bien indexée : liste non exhaustive.
Rien n'est enregistré sauf enregistrer = True (collection séparée « cas_monde », jamais la base française).
"""
from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta, timezone

import pandas as pd
from pydantic import BaseModel

from config import CONFIG, RACINE
from outils import harcelement_monde as hm, llm, monde, recherche_web, referentiel, sortie

M = CONFIG["monde"]
COLONNES = ["pays", "ville", "etablissement", "etablissement_fr", "niveau", "type_de_fait", "relation", "date", "resume", "journal",
            "source", "autres_sources", "remarque"]


class CasVille(BaseModel):
    etablissement: str | None = None
    etablissement_traduit: str | None = None
    niveau: str | None = None
    autres_sources: list[str] = []
    type_fait: str | None = None
    relation: str | None = None
    date: str | None = None
    resume: str
    journal: str | None = None
    source: str


class ResultatVille(BaseModel):
    cas: list[CasVille] = []
    remarque: str | None = None


def _date(texte: str | None) -> tuple[date | None, bool]:
    """(date la plus tardive possible, approximative ?). 2026 -> 31/12/2026 (approximative) ; 2026-03 -> 31/03/2026."""
    if not texte:
        return None, False
    morceaux = texte.strip().split("-")
    try:
        annee = int(morceaux[0])
        if len(morceaux) == 1:
            return date(annee, 12, 31), True
        mois = int(morceaux[1])
        if len(morceaux) == 2:
            return date(annee, mois, calendar.monthrange(annee, mois)[1]), True
        return date(annee, mois, int(morceaux[2][:2])), False
    except (ValueError, IndexError):
        return None, False


def chercher(pays: str, ville: str, mois: int | None = None, inclure_sans_date: bool = True,
             inclure_primaire: bool = False) -> tuple[pd.DataFrame, str]:
    if monde.est_france(pays):
        raise ValueError("France : les cas sont déjà dans la base (outils lister_etablissements, statistiques et rapport_du_matin).")
    mois = int(mois or M["periode_mois_defaut"])
    nom_pays, code = monde.reconnaitre(pays)
    aujourdhui = date.today()
    depuis = aujourdhui - timedelta(days=round(mois * 30.44))
    consignes = (RACINE / "prompts" / "harcelement_ville.md").read_text(encoding="utf-8")
    recherche_web.RW["plafond_par_lancement"] = max(recherche_web.RW["plafond_par_lancement"], M["plafond_recherches"])
    lignes, vus, avertissements, refuses, primaires = [], set(), [], 0, 0
    for categorie in M["categories_villes"]:
        question = (f"Pays : {nom_pays}. Ville : {ville}. Catégorie : {categorie}. Période : depuis le {depuis.isoformat()} "
                    f"(les {mois} derniers mois). Date du jour : {aujourdhui.isoformat()}.")
        try:
            reponse, trouvees = recherche_web.rechercher(question, consignes, ResultatVille, pays=code or "")
        except recherche_web.PlafondAtteint as erreur:
            avertissements.append(f"arrêt : {erreur}")
            break
        except llm.EchecLLM as erreur:
            avertissements.append(f"échec ({categorie}) : {str(erreur)[:100]}")
            continue
        for c in reponse.cas:
            if not recherche_web.sources_valides([c.source], trouvees) or c.source in vus:     # anti-invention, doublons
                continue
            if hm._refus(hm.Element(categorie="cas", resume="", source=c.source)):          # annuaire, réseau social
                refuses += 1
                continue
            if (c.niveau or "").strip().lower() in ("maternelle", "primaire") and not inclure_primaire:
                primaires += 1                                                               # hors périmètre NetEthic
                continue
            fin, approximative = _date(c.date)
            remarques = []
            if fin is None:
                if not inclure_sans_date:
                    continue
                remarques.append("date inconnue")
            elif fin < depuis:                                                               # hors période
                continue
            elif approximative:
                remarques.append("date approximative")
            autres = [s for s in recherche_web.sources_valides(c.autres_sources, trouvees)
                      if s != c.source and not hm._refus(hm.Element(categorie="cas", resume="", source=s))]
            vus.add(c.source)
            vus.update(autres)                                                               # même fait, autre média : pas de doublon
            lignes.append({"pays": nom_pays, "ville": ville, "etablissement": c.etablissement or "",
                           "etablissement_fr": c.etablissement_traduit or "", "niveau": c.niveau or "",
                           "type_de_fait": c.type_fait or "", "relation": c.relation or "", "date": c.date or "",
                           "resume": c.resume, "journal": c.journal or "", "source": c.source,
                           "autres_sources": " ; ".join(autres), "remarque": " | ".join(remarques)})
    df = pd.DataFrame(lignes, columns=COLONNES)
    if not df.empty:
        df = df.sort_values("date", ascending=False, key=lambda s: s.replace("", "0000")).reset_index(drop=True)
    nb = recherche_web.recherches_faites()
    nommes = df[df["etablissement"].ne("")]["etablissement"].value_counts() if not df.empty else pd.Series(dtype=int)
    info = (f"{len(df)} cas trouvés à {ville} ({nom_pays}) depuis le {depuis.isoformat()} ({mois} mois), dont {len(nommes)} établissement(s) "
            f"nommé(s){' : ' + ', '.join(f'{n} ({k})' for n, k in nommes.head(5).items()) if len(nommes) else ''}. "
            f"{nb} recherches web utilisées au total (environ {nb * CONFIG['recherche_web']['prix_recherche_usd']:.2f} $ de recherches, "
            "plus les tokens). Un seul agent, presse locale moins bien indexée : liste non exhaustive, « aucun cas » ne prouve pas l'absence de faits.")
    if refuses:
        info += f" {refuses} source(s) écartée(s) : réseau social ou annuaire."
    if primaires:
        info += f" {primaires} cas écarté(s) : école maternelle ou primaire (hors périmètre NetEthic ; inclure_primaire = true pour les garder)."
    if avertissements:
        info += " Avertissements : " + " ; ".join(avertissements)
    return df, info


def enregistrer(df: pd.DataFrame) -> int:
    """Garde les cas à part (collection cas_monde, une ligne par article) ; la base française n'est jamais touchée."""
    col, maintenant = referentiel._base()["cas_monde"], datetime.now(timezone.utc).isoformat(timespec="seconds")
    for ligne in df.to_dict("records"):
        col.replace_one({"_id": ligne["source"]}, {**ligne, "date_enregistrement": maintenant}, upsert=True)
    return len(df)


def _compact(df: pd.DataFrame, maximum: int = 40) -> str:
    """Une ligne par cas : l'agent voit TOUS les cas (date, établissement, source) même quand le détail est dans le fichier."""
    lignes = [f"- {l['date'] or 'date inconnue'} · {l['etablissement'] or 'établissement non nommé'}"
              f"{' (' + l['etablissement_fr'] + ')' if l['etablissement_fr'] else ''} · {l['type_de_fait']} ({l['relation']}) · "
              f"{l['journal'] or 'média'} · {l['source']}" for _, l in df.head(maximum).iterrows()]
    if len(df) > maximum:
        lignes.append(f"… et {len(df) - maximum} autres dans le fichier")
    return "\n".join(lignes)


def texte(df: pd.DataFrame, info: str) -> str:
    """Pour l'agent : 5 cas ou moins = détail de chacun ; au-delà = fichier Excel et liste compacte de tous les cas."""
    if df.empty:
        return info + "\nAucun cas trouvé : cela ne prouve pas l'absence de faits."
    if len(df) > sortie.seuil():
        return (sortie.presenter(df, "harcelement_ville", titre=info, colonnes_ecran=["etablissement", "date", "type_de_fait", "relation", "source"])
                + "\n\nListe complète des cas :\n" + _compact(df))
    blocs = [info, ""]
    for _, l in df.iterrows():
        blocs += [f"{l['etablissement'] or 'établissement non nommé'}{' (' + l['etablissement_fr'] + ')' if l['etablissement_fr'] else ''} · "
                  f"{l['date'] or 'date inconnue'} · {l['type_de_fait']} ({l['relation']})",
                  f"  {l['resume']}", f"  Source : {l['source']} ({l['journal'] or 'média'})"]
        if l["autres_sources"]:
            blocs.append(f"  Autres médias : {l['autres_sources']}")
        if l["remarque"]:
            blocs.append(f"  Remarque : {l['remarque']}")
        blocs.append("")
    return "\n".join(blocs)
