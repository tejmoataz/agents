"""
Fusion SANS DOUBLON des listes officielles d'un pays étranger avec la base (MongoDB), selon la priorité de config.yaml (listes_officielles.priorites) :
liste officielle, puis site de l'établissement, puis OpenStreetMap, puis recherche web.

  - un établissement officiel déjà en base (même nom et même ville, ou nom très proche si UN SEUL correspond) est COMPLÉTÉ : une valeur d'une source de
    priorité plus haute remplace celle d'une source plus basse (l'ancienne valeur est gardée dans « anciennes_valeurs »), une valeur vide est remplie, une
    valeur de priorité égale ou plus haute n'est jamais écrasée ;
  - un nom qui correspond à PLUSIEURS établissements est « ambigu » : rien n'est fusionné ni créé (jamais de choix au hasard), il est listé dans l'Excel ;
  - sinon l'établissement est créé (marqué version 1 pour le Maroc et l'Égypte), avec la mention de sa source.
Chaque champ garde sa source dans « champs_source » (c'est ce qui permet d'appliquer la priorité aux passages suivants). Les coordonnées ne sont jamais
modifiées par une liste officielle. Rien n'est écrit en simulation.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from rapidfuzz import fuzz, process

from config import CONFIG, RACINE
from outils import referentiel
from outils.referentiel import CHAMPS, cle_un

L = CONFIG["listes_officielles"]
PRIORITES = L["priorites"]
OFFICIELLE = PRIORITES[0]
CHAMPS_FUSION = ["nom", "nom_local", "type", "secteur", "niveaux", "adresse", "ville", "province", "region", "telephone", "email", "site_web"]
CHAMPS_BASE = {"province": "departement"}                      # la province officielle est aussi dans « departement » (comme la base française)


def rang_source(texte: str) -> int:
    """Rang (1 = priorité la plus haute) d'une source d'après son nom."""
    t = (texte or "").lower()
    if "liste officielle" in t:                                  # « site officiel » (domaines) n'est PAS une liste officielle
        return 1
    if "openstreetmap" in t or "overture" in t:                    # bases ouvertes de lieux : même rang
        return 3
    if "recherche web" in t or "vérifié web" in t or "verifie web" in t:
        return 4
    return 2                                                    # site de l'établissement : domaines, lecture du site, contacts


def _rang_champ(doc: dict, champ: str) -> int:
    source = (doc.get("champs_source") or {}).get(champ)
    return rang_source(source) if source else rang_source(f"{doc.get('sources', '')} {doc.get('origine', '')}")


def _s(v) -> str:
    return "" if v is None or (isinstance(v, float) and v != v) else str(v).strip()


def _plein(v) -> bool:
    return bool(v) if isinstance(v, (list, tuple)) else _s(v) != ""


def _identifiant(pays: str, nom: str, ville: str, code: str) -> str:
    return CONFIG["decouverte"]["prefixe_identifiant"] + hashlib.sha1(f"officiel|{cle_un(pays)}|{code or cle_un(nom)}|{cle_un(ville)}".encode()).hexdigest()[:8].upper()


class Index:
    """Établissements déjà en base d'un pays : recherche par nom (et ville quand on la connaît)."""
    def __init__(self, docs: list[dict]):
        self.docs, self.cles, self.pos = docs, [], []
        for i, d in enumerate(docs):
            for n in {cle_un(d.get("nom", "")), cle_un(d.get("nom_local", ""))} - {""}:
                if len(n.split()) >= 2:
                    self.cles.append(n)
                    self.pos.append(i)

    def trouver(self, ligne: dict, seuil: int) -> tuple[str, list[dict]]:
        """('exact'|'proche'|'nouveau'|'ambigu', documents correspondants)."""
        noms = [cle_un(ligne.get("nom", "")), cle_un(ligne.get("nom_local", ""))]
        ville = cle_un(ligne.get("ville", ""))
        trouves: dict[int, int] = {}
        for n in [x for x in noms if x and len(x.split()) >= 2]:
            for _, score, k in process.extract(n, self.cles, scorer=fuzz.token_sort_ratio, score_cutoff=seuil, limit=8):
                i = self.pos[k]
                v = cle_un(self.docs[i].get("ville", ""))
                if ville and v and not (ville == v or ville in v or v in ville):
                    continue                                    # même nom dans une AUTRE ville : un autre établissement
                trouves[i] = max(score, trouves.get(i, 0))
        if not trouves:
            return "nouveau", []
        if len(trouves) > 1:
            return "ambigu", [self.docs[i] for i in trouves]
        i = next(iter(trouves))
        return ("exact" if trouves[i] == 100 else "proche"), [self.docs[i]]


def _valeurs(ligne: dict) -> dict:
    return {c: ligne.get(c) for c in CHAMPS_FUSION if _plein(ligne.get(c))}


def _appliquer(col, doc: dict, ligne: dict, source: str, maintenant: str, simulation: bool) -> dict:
    """Complète/remplace les champs de `doc` selon la priorité. Renvoie {champ : (ancienne valeur, nouvelle valeur)} pour ce qui change."""
    rang_nouveau, changes, anciennes, champs_source = rang_source(source), {}, dict(doc.get("anciennes_valeurs") or {}), dict(doc.get("champs_source") or {})
    for champ, valeur in _valeurs(ligne).items():
        ancien = doc.get(champ)
        if _plein(ancien) and (_s(ancien) == _s(valeur) or _rang_champ(doc, champ) <= rang_nouveau):
            if _s(ancien) == _s(valeur) and _rang_champ(doc, champ) > rang_nouveau:
                champs_source[champ] = source                        # même valeur : la source officielle la confirme
            continue
        if _plein(ancien):
            anciennes[champ] = ancien
        changes[champ] = (ancien, valeur)
        champs_source[champ] = source
    if not simulation and (changes or champs_source != (doc.get("champs_source") or {})):
        ensemble = {c: v[1] for c, v in changes.items()}
        if "province" in changes and not _plein(doc.get("departement")):
            ensemble["departement"] = changes["province"][1]
        if "ville" in changes and not _plein(doc.get("cle_ville")):
            ensemble["cle_ville"] = cle_un(changes["ville"][1])
        sources = _s(doc.get("sources"))
        if source not in sources:
            ensemble["sources"] = (sources + " + " if sources else "") + source
        col.update_one({"_id": doc["_id"]}, {"$set": {**ensemble, "champs_source": champs_source, **({"anciennes_valeurs": anciennes} if anciennes else {}),
                                                      "date_mise_a_jour": maintenant}})
    return changes


def _nouveau(ligne: dict, source: str, maintenant: str) -> dict:
    v1 = cle_un(ligne["pays"]) in {cle_un(p) for p in CONFIG["monde"]["pays_version_1"]}
    ident = _identifiant(ligne["pays"], ligne["nom"], ligne["ville"], ligne.get("code_officiel", ""))
    doc = {"_id": ident, "uai": ident, **{c: "" for c in CHAMPS}, **{c: ligne.get(c) if _plein(ligne.get(c)) else "" for c in CHAMPS_FUSION}}
    doc.update({"niveaux": ligne.get("niveaux") or [], "departement": ligne.get("province", ""), "type_source": "liste officielle", "pays": ligne["pays"],
                "code_officiel": ligne.get("code_officiel", ""), "sources": source, "origine": f"{source} (monde)", "dans_perimetre": False, "perimetre_v1": v1,
                "present_dans_sources": True, "cle_nom": cle_un(ligne["nom"]), "cle_ville": cle_un(ligne["ville"]),
                "champs_source": {c: source for c in CHAMPS_FUSION if _plein(ligne.get(c))},
                "verification": {"par": [source], "date": maintenant, "origine": f"{source} (monde)"},
                "date_premiere_vue": maintenant, "date_creation": maintenant, "date_mise_a_jour": maintenant})
    return doc


def fusionner(sorties: list[dict], pays: dict, simulation: bool = True, col=None, dossier_export: Path | None = None, excel: bool = True) -> dict:
    """Fusionne les listes déjà chargées (liste_officielle.charger). Renvoie le rapport (voir texte())."""
    col = col if col is not None else referentiel.collection()
    maintenant = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rapport = {"date": maintenant, "simulation": simulation, "pays": pays["pays"], "listes": {}, "nouveaux": [], "completes": [], "identiques": 0, "ambigus": [], "doublons_liste": 0, "fichier": ""}
    existants = list(col.find({"pays": pays["pays"]}))
    index, vus = Index(existants), set()
    nouveaux_docs = []
    for s in sorties:
        if "erreur" in s:
            rapport["listes"][s["nom"]] = {"erreur": s["erreur"]}
            continue
        source = f"{OFFICIELLE} {pays['pays']} ({s['nom']})"
        stats = Counter()
        for ligne in s["retenus"].to_dict("records"):
            cle = (cle_un(ligne["nom"]), cle_un(ligne["ville"]), ligne.get("code_officiel", ""))
            if cle in vus:
                rapport["doublons_liste"] += 1
                continue
            vus.add(cle)
            etat, docs = index.trouver(ligne, L["seuil_nom"])
            if etat == "ambigu":
                rapport["ambigus"].append({"nom": ligne["nom"], "ville": ligne["ville"], "correspond_a": " | ".join(f"{d.get('nom')} ({d.get('ville', '')})" for d in docs)})
                stats["ambigus"] += 1
            elif etat == "nouveau":
                doc = _nouveau(ligne, source, maintenant)
                nouveaux_docs.append(doc)
                index.docs.append(doc)                                   # un doublon plus loin dans la même liste est reconnu
                for n in {cle_un(doc["nom"]), cle_un(doc.get("nom_local", ""))} - {""}:
                    if len(n.split()) >= 2:
                        index.cles.append(n)
                        index.pos.append(len(index.docs) - 1)
                rapport["nouveaux"].append(ligne)
                stats["nouveaux"] += 1
            else:
                changes = _appliquer(col, docs[0], ligne, source, maintenant, simulation)
                if changes:
                    rapport["completes"].append({"etablissement": docs[0].get("nom", ""), "ville": docs[0].get("ville", ""), "methode": etat,
                                                 "champs": ", ".join(f"{c}: {_s(a) or '∅'} → {_s(b)}" for c, (a, b) in changes.items())})
                    stats["completes"] += 1
                else:
                    rapport["identiques"] += 1
                    stats["identiques"] += 1
        rapport["listes"][s["nom"]] = {"lignes": len(s["retenus"]), **stats}
    if nouveaux_docs and not simulation:
        for debut in range(0, len(nouveaux_docs), 500):
            col.insert_many(nouveaux_docs[debut:debut + 500])
    if excel:
        dossier = dossier_export or RACINE / "donnees" / "exports"
        dossier.mkdir(parents=True, exist_ok=True)
        chemin = dossier / f"liste_officielle_{cle_un(pays['pays']).replace(' ', '_')}_{datetime.now():%Y%m%d_%H%M}.xlsx"
        with pd.ExcelWriter(chemin) as w:
            nouveaux = pd.DataFrame(rapport["nouveaux"])
            if "niveaux" in nouveaux:
                nouveaux["niveaux"] = nouveaux["niveaux"].map(", ".join)
            nouveaux.to_excel(w, sheet_name="Nouveaux", index=False)
            pd.DataFrame(rapport["completes"], columns=["etablissement", "ville", "methode", "champs"]).to_excel(w, sheet_name="Complétés", index=False)
            pd.DataFrame(rapport["ambigus"], columns=["nom", "ville", "correspond_a"]).to_excel(w, sheet_name="Ambigus", index=False)
        try:
            rapport["fichier"] = chemin.relative_to(RACINE).as_posix()
        except ValueError:
            rapport["fichier"] = str(chemin)
    return rapport


def texte(r: dict) -> str:
    lignes = [f"RAPPORT – fusion des listes officielles ({r['pays']}) – {r['date'][:10]}" + (" (SIMULATION : rien n'a été enregistré)" if r["simulation"] else ""),
              "  Priorité des sources : " + " > ".join(PRIORITES)]
    for nom, s in r["listes"].items():
        lignes.append(f"  Liste {nom} : INDISPONIBLE – {s['erreur']}" if "erreur" in s else
                      f"  Liste {nom} : {s['lignes']} lignes · {s.get('nouveaux', 0)} nouveaux · {s.get('completes', 0)} complétés · {s.get('identiques', 0)} identiques · {s.get('ambigus', 0)} ambigus")
    lignes.append(f"  Doublons dans les listes : {r['doublons_liste']} (un seul gardé)")
    if r["ambigus"]:
        lignes.append("  AMBIGUS (nom qui correspond à plusieurs établissements : rien fusionné, rien créé) : " + " · ".join(f"{a['nom']} ({a['ville']})" for a in r["ambigus"][:5]))
    if r["fichier"]:
        lignes.append(f"  Fichier Excel (dans le dossier du projet) : {r['fichier']}")
    return "\n".join(lignes)
