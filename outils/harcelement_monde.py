"""
A2 hors de France : y a-t-il du harcèlement dans cet établissement ?   (recherche web par Claude, une par établissement)

  Chaud  = au moins un cas de harcèlement ou de violence rapporté par un média, établissement confirmé ;
  Tiède  = incident grave dans l'établissement, ou action de prévention ;
  Froid  = rien trouvé. « Froid » ne veut PAS dire « sans harcèlement » : la presse locale est moins bien indexée.
Mêmes règles qu'en France : un seul article suffit, une source réellement trouvée est obligatoire, aucun nom de personne.
Moins fiable qu'en France : un seul agent, pas de second contrôle. Rien n'est écrit dans la base des établissements ;
avec enregistrer = True, les résultats vont dans la collection séparée « verifications_monde ».
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import pandas as pd
from pydantic import BaseModel

from config import CONFIG, RACINE
from outils import llm, monde, recherche_chauds as rc, recherche_web, referentiel, sortie
from outils.referentiel import cle_un

M = CONFIG["monde"]
COLONNES = ["pays", "ville", "nom", "type", "statut", "classe", "elements_retenus", "types_de_faits", "dates", "justification",
            "sources", "remarque", "site_web"]
CLASSE = {"chaud": rc.CLASSES["chaud"], "incident": rc.CLASSES["incident_interne"], "prevention": rc.CLASSES["prevention"],
          "froid": "Froid – rien trouvé (ne prouve pas l'absence de faits)"}
STATUT = {"chaud": "Chaud", "incident": "Tiède", "prevention": "Tiède", "froid": "Froid"}


class Element(BaseModel):
    categorie: str
    type_fait: str | None = None
    relation: str | None = None
    date: str | None = None
    resume: str
    journal: str | None = None
    source: str


class ResultatMonde(BaseModel):
    etablissement_confirme: bool = False
    elements: list[Element] = []
    remarque: str | None = None


def _domaine(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


def _refus(e: Element) -> str:
    """Raison du refus de la source, ou chaîne vide si elle est acceptable."""
    d = _domaine(e.source)
    if any(r in d for r in M["sources_refusees"]):
        return "annuaire ou comparateur d'écoles (ne prouve rien)"
    if e.categorie.strip().lower() in ("cas", "incident") and any(d == r or d.endswith("." + r) for r in M["reseaux_sociaux"]):
        return "réseau social (pas une preuve pour un cas ou un incident)"
    return ""


def _classer(elements: list[Element]) -> str:
    categories = {e.categorie.strip().lower() for e in elements}
    return "chaud" if "cas" in categories else "incident" if "incident" in categories else "prevention" if "prevention" in categories else "froid"


def _justification(nom: str, ville: str, pays: str, cle: str, elements: list[Element]) -> str:
    if cle == "froid":
        return ("Aucun article fiable trouvé par la recherche web (arabe, anglais, français). Cela ne prouve pas l'absence de "
                "faits : la presse locale est moins bien indexée.")
    retenus = [e for e in elements if (cle == "chaud" and e.categorie.lower() == "cas") or (cle != "chaud" and e.categorie.lower() == cle)]
    lignes = [f"Classe : {CLASSE[cle].upper()}.",
              f"Sources : {len(retenus)} élément(s) retenu(s), chacun avec une page réellement trouvée par la recherche web."]
    for e in retenus[:5]:
        detail = " · ".join(x for x in [e.date, e.journal, e.type_fait, e.relation] if x)
        lignes.append(f"- {detail or 'source web'} : {e.resume}")
    lignes += [f"Où : {nom}, {ville} ({pays}).",
               "Vérification : un seul agent, source réelle confirmée ; pas de second contrôle (recherche hors de France)."]
    return "\n".join(lignes)


def _verifier_un(e: dict) -> dict:
    nom, ville, pays = e["nom"], e.get("ville") or "", e.get("pays") or ""
    pays_affiche, code = monde.reconnaitre(pays)
    ligne = {"pays": pays_affiche, "ville": ville, "nom": nom, "type": e.get("type", ""), "site_web": e.get("site_web", ""), "statut": "Froid", "classe": CLASSE["froid"], "elements_retenus": 0,
             "types_de_faits": "", "dates": "", "justification": "", "sources": "", "remarque": ""}
    question = f"Établissement : {nom}. Ville : {ville or 'non précisée'}. Pays : {pays_affiche or 'non précisé'}."
    consignes = (RACINE / "prompts" / "harcelement_monde.md").read_text(encoding="utf-8")
    try:
        reponse, trouvees = recherche_web.rechercher(question, consignes, ResultatMonde, pays=code or "")
    except recherche_web.PlafondAtteint as erreur:
        return {**ligne, "statut": "arrêt", "remarque": str(erreur)}
    except llm.EchecLLM as erreur:
        return {**ligne, "statut": "échec", "remarque": str(erreur)[:120]}
    valides = [x for x in reponse.elements if recherche_web.sources_valides([x.source], trouvees)]      # anti-invention
    ecartes = len(reponse.elements) - len(valides)
    refuses: dict[str, int] = {}
    acceptees = []
    for x in valides:
        raison = _refus(x)
        if raison:
            refuses[raison] = refuses.get(raison, 0) + 1
        else:
            acceptees.append(x)
    valides = acceptees
    if not reponse.etablissement_confirme:
        valides = []                                                                                 # homonyme possible : rien retenu
    cle = _classer(valides)
    retenus = [x for x in valides if (cle == "chaud" and x.categorie.lower() == "cas") or (cle != "chaud" and x.categorie.lower() == cle)]
    remarques = [r for r in [reponse.remarque, "établissement non confirmé (homonyme possible) : rien retenu"
                 if not reponse.etablissement_confirme and reponse.elements else "",
                 f"{ecartes} élément(s) écarté(s) : source non retrouvée" if ecartes else "",
                 *[f"{n} élément(s) écarté(s) : {raison}" for raison, n in refuses.items()],
                 "prévention appuyée par un réseau social : à vérifier à la main"
                 if any(x.categorie.lower() == "prevention" and any(_domaine(x.source) == r or _domaine(x.source).endswith("." + r)
                                                                     for r in M["reseaux_sociaux"]) for x in retenus) else ""] if r]
    return {**ligne, "statut": STATUT[cle], "classe": CLASSE[cle], "elements_retenus": len(retenus),
            "types_de_faits": ", ".join(sorted({x.type_fait for x in retenus if x.type_fait})),
            "dates": ", ".join(sorted({x.date for x in retenus if x.date})),
            "justification": _justification(nom, ville, pays_affiche, cle, valides),
            "sources": " ; ".join(dict.fromkeys(x.source for x in retenus)), "remarque": " | ".join(remarques),
            "_elements": [x.model_dump() for x in retenus]}


def lire_fichier(fichier: str, contient: str | None = None, limite: int | None = None, a_partir_de: int = 1) -> list[dict]:
    """Établissements d'un fichier Excel créé par A1a (dossier donnees/exports uniquement)."""
    dossier = sortie.dossier().resolve()
    brut = Path(fichier)
    if brut.parent != Path(".") and brut.resolve().parent != dossier:       # même contrôle sous Windows et sous Linux
        raise ValueError("Fichier refusé : seuls les fichiers du dossier donnees/exports sont lus.")
    df = pd.read_excel(dossier / brut.name).fillna("")
    if contient:
        cle = cle_un(contient)
        df = df[[cle in cle_un(f"{r.get('nom', '')} {r.get('type', '')}") for r in df.to_dict("records")]]
    df = df.iloc[max(1, int(a_partir_de or 1)) - 1:]                                  # lot suivant : à partir du Nᵉ établissement
    df = df.head(int(limite)) if limite else df
    return [{"nom": r["nom"], "ville": r.get("ville", ""), "pays": r.get("pays", ""), "type": r.get("type", ""),
             "site_web": r.get("site_web", "")} for r in df.to_dict("records")]


def construire_liste(a: dict) -> list[dict]:
    """Les établissements à vérifier, d'après les paramètres de l'outil : une liste, un fichier d'A1a, ou pays + ville.
    limite (10 par défaut) et a_partir_de permettent de traiter une longue liste lot par lot ; tout = true : toute la liste."""
    debut = max(1, int(a.get("a_partir_de") or 1))
    limite = None if a.get("tout") else int(a.get("limite") or 10)
    if a.get("etablissements"):
        return a["etablissements"]
    if a.get("fichier"):
        return lire_fichier(a["fichier"], a.get("contient"), limite, debut)
    if a.get("pays") and a.get("ville"):
        if monde.est_france(a["pays"]):
            raise ValueError("France : les statuts Chaud, Tiède et Froid sont déjà dans la base (outils lister_etablissements et statistiques).")
        df, _ = monde.lister(a["pays"], ville=a["ville"], types=a.get("types"))
        if a.get("contient"):
            cle = cle_un(a["contient"])
            df = df[[cle in cle_un(f"{r['nom']} {r['type']}") for r in df.to_dict("records")]]
        lignes = df.to_dict("records")[debut - 1:]
        lignes = lignes[:limite] if limite else lignes
        return [{"nom": r["nom"], "ville": r["ville"], "pays": r["pays"], "type": r["type"], "site_web": r["site_web"]} for r in lignes]
    raise ValueError("Indiquer une liste d'établissements, un fichier créé par A1a, ou un pays et une ville.")


class ConfirmationRequise(ValueError):
    """Au-delà de harcelement_sans_confirmation établissements : le coût est annoncé et l'accord de l'utilisateur obligatoire."""


def verifier(etablissements: list[dict], enregistrer: bool = False, confirme: bool = False) -> tuple[pd.DataFrame, str]:
    """(tableau, information). Les établissements sont vérifiés par petits groupes en parallèle."""
    n = len(etablissements)
    if not etablissements:
        raise ValueError("Aucun établissement à vérifier.")
    if n > M["harcelement_max_total"]:
        raise ValueError(f"{n} établissements : le maximum est {M['harcelement_max_total']} par demande. Traitez la liste par lots "
                         "(paramètres limite et a_partir_de).")
    if n > M["harcelement_sans_confirmation"] and not confirme:
        minutes = max(1, round(n / M["parallele"] * 0.75))
        raise ConfirmationRequise(f"{n} établissements à vérifier : environ {n * M['cout_par_etablissement_usd']:.1f} $ et {minutes} minutes "
                                  "(estimations non mesurées). Annoncer ce coût à l'utilisateur, attendre son accord explicite, "
                                  "puis relancer avec confirme = true.")
    recherche_web.RW["plafond_par_lancement"] = max(recherche_web.RW["plafond_par_lancement"], M["plafond_recherches"], 3 * n + 10)
    with ThreadPoolExecutor(max_workers=M["parallele"]) as groupe:
        lignes = list(groupe.map(_verifier_un, etablissements))
    if enregistrer:
        maintenant = datetime.now(timezone.utc).isoformat(timespec="seconds")
        col = referentiel._base()["verifications_monde"]
        for ligne in lignes:
            if ligne["statut"] in {"Chaud", "Tiède", "Froid"}:
                document = {c: ligne[c] for c in COLONNES} | {"elements": ligne.get("_elements", []), "date": maintenant}
                col.replace_one({"_id": f"{cle_un(ligne['pays'])}|{cle_un(ligne['ville'])}|{cle_un(ligne['nom'])}"}, document, upsert=True)
    df = pd.DataFrame([{c: l.get(c, "") for c in COLONNES} for l in lignes], columns=COLONNES)
    nb = recherche_web.recherches_faites()
    repartition = ", ".join(f"{s} {n}" for s, n in df["statut"].value_counts().items())
    info = (f"{len(df)} établissement(s) vérifié(s) par recherche web : {repartition}. {nb} recherches web utilisées au total "
            f"(environ {nb * CONFIG['recherche_web']['prix_recherche_usd']:.2f} $ de recherches, plus les tokens). "
            "Moins fiable qu'en France : un seul agent. « Froid » = rien trouvé, pas « sans harcèlement ».")
    return df, info


def texte(df: pd.DataFrame, info: str) -> str:
    """Pour l'agent : 5 établissements ou moins = sources, justification et remarques de chacun ; au-delà = fichier Excel."""
    if df.empty:
        return "Aucun résultat."
    if len(df) > sortie.seuil():
        compact = "\n".join(f"- {l['nom']} ({l['ville']}) : {l['statut']} · {l['elements_retenus']} élément(s) retenu(s) · "
                            f"{l['sources'] or 'aucune source'}" for _, l in df.head(40).iterrows())
        return (sortie.presenter(df, "harcelement_monde", titre=info, colonnes_ecran=["pays", "ville", "nom", "statut", "elements_retenus", "types_de_faits", "sources"])
                + "\n\nListe complète :\n" + compact + (f"\n… et {len(df) - 40} autres dans le fichier" if len(df) > 40 else ""))
    blocs = [info, ""]
    for _, l in df.iterrows():
        blocs += [f"{l['nom']} ({l['ville']}, {l['pays']}) : {l['statut']} · {l['classe']}",
                  f"  Sources : {l['sources'] or 'aucune'}",
                  "  Justification : " + str(l["justification"]).replace("\n", "\n    ")]
        if l["remarque"]:
            blocs.append(f"  Remarque : {l['remarque']}")
        blocs.append("")
    return "\n".join(blocs)
