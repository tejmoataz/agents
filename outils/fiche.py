"""
Fiche d'UN établissement, à la demande (pour une personne comme Baya, puis pour l'agent principal).

  1. LA BASE D'ABORD : identité, statut, classe, score, tous les cas et leurs articles ;
  2. PUIS SEULEMENT LES NOUVEAUTÉS : articles publiés depuis la dernière vérification de CET établissement
     (Google News « when: » + Bing ; mémoire non relue). Jamais vérifié -> recherche complète depuis 2000 ;
  3. nouvel article -> même chaîne que la collecte (lecture, rattachement, vérificateur, regroupement), plus
     son site officiel -> enregistré (sauf simulation), statut reclassé si besoin (il ne peut que monter) ;
  4. la date de vérification est enregistrée ; la fiche dit ce que l'on peut demander ensuite.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

import pandas as pd

from config import CONFIG
from outils import memoire, presse, recherche_chauds as rc, referentiel
from outils.referentiel import cle_un

A2 = CONFIG["a2"]


def identifier(texte: str) -> list[dict]:
    """« Lycée Jean Moulin, Lyon » -> établissement(s) de la base (plusieurs si le nom est ambigu)."""
    nom, _, ville = (morceau.strip() for morceau in texte.partition(","))
    memo, seuil = {}, CONFIG["a1a"]["correspondance"]["seuil_sur"]
    if ville:
        base = rc._base({"cle_ville": {"$regex": f"^{cle_un(ville)}( |$)"}}, memo)
    else:
        mots = [m for m in cle_un(nom).split() if m not in rc._GENERIQUES] or cle_un(nom).split()
        base = rc._base({"cle_nom": {"$regex": max(mots, key=len)}}, memo)
    trouves = rc._chercher(nom, base, seuil) if not base.empty else base
    uais = list(trouves["uai"]) if not trouves.empty else []
    return list(referentiel.collection().find({"uai": {"$in": uais}}))


def suggestions(texte: str, nombre: int = 8) -> list[dict]:
    """Rien trouvé : établissements proches (même nom ailleurs, ou noms ressemblants dans la ville)."""
    from rapidfuzz import fuzz, process
    nom, _, ville = (morceau.strip() for morceau in texte.partition(","))
    col, vus = referentiel.collection(), {}
    mots = [m for m in cle_un(nom).split() if m not in rc._GENERIQUES]
    if mots:                                              # 1. même nom distinctif, ailleurs en France
        for d in col.find({"cle_nom": {"$regex": max(mots, key=len)}, "dans_perimetre": True},
                          {"uai": 1, "nom": 1, "ville": 1}).limit(200):
            vus[d["uai"]] = d
    if ville:                                             # 2. noms ressemblants dans la ville demandée
        dans_ville = list(col.find({"cle_ville": {"$regex": f"^{cle_un(ville)}( |$)"}, "dans_perimetre": True},
                                   {"uai": 1, "nom": 1, "ville": 1, "cle_nom": 1}))
        for _, _, k in process.extract(cle_un(nom), [d["cle_nom"] for d in dans_ville], scorer=fuzz.token_set_ratio,
                                       limit=nombre):
            vus[dans_ville[k]["uai"]] = dans_ville[k]
    classes = sorted(vus.values(), key=lambda d: -fuzz.token_set_ratio(cle_un(texte), cle_un(f"{d['nom']} {d.get('ville', '')}")))
    return classes[:nombre]


def _jour(iso) -> str:
    return rc._jour(iso) if iso else "jamais"


def afficher(doc: dict) -> str:
    c = doc.get("classification", {})
    cas = sorted(doc.get("cas_harcelement", []), key=lambda x: x.get("date", ""), reverse=True)
    lignes = [f"=== {doc['nom']} ({doc['uai']}) ===",
              f"{doc.get('type', '')} {doc.get('secteur', '')} – {doc.get('adresse', '')} {doc.get('code_postal', '')} "
              f"{doc.get('ville', '')} ({rc.nom_departement(doc.get('departement', ''))})",
              f"Téléphone : {doc.get('telephone') or '?'} | Email : {doc.get('email') or '?'} | Site : {doc.get('site_web') or '?'}",
              f"STATUT : {str(c.get('statut', 'froid')).upper()} | Classe : {c.get('classe') or '-'} | "
              f"Score : {c.get('score', 0):.2f} | Dernière vérification : {_jour(c.get('date_derniere_verification'))}"]
    if not cas:
        lignes.append("Aucun cas ni action connus pour l'instant.")
    for n, x in enumerate(cas, start=1):
        from outils import google_liens
        sources = list(dict.fromkeys(google_liens.lisible(s) for s in x.get("sources", [])))
        lignes += [f"\n--- {n}. {x.get('classe') or x.get('categorie')} – {x.get('faits')} ({_jour(x.get('date'))}) – "
                   f"{len(sources)} article(s)", x.get("justification", ""), *sources]
    return "\n".join(lignes)


def _requetes(doc: dict) -> list[str]:
    ville = rc._ville_courte(doc.get("ville", ""))
    court = " ".join(m for m in doc["nom"].replace("-", " ").split() if cle_un(m) not in rc._GENERIQUES)
    return list(dict.fromkeys([f'"{court}" {ville}'.strip(), f"{doc['nom']} {ville}".strip()]))


def nouveautes(doc: dict, simulation: bool) -> dict:
    """Articles depuis la dernière vérification de cet établissement ; enregistrés sauf en simulation."""
    depuis = doc.get("classification", {}).get("date_derniere_verification")
    maintenant = datetime.now(timezone.utc)
    if depuis:
        heures = max(1, math.ceil((maintenant - datetime.fromisoformat(depuis)).total_seconds() / 3600))
        filtre = f" when:{heures}h" if heures <= 48 else f" when:{math.ceil(heures / 24)}d"
        travaux = [(q + filtre, None) for q in _requetes(doc)]
        with memoire.sans_lecture("google_news", "bing_news"):        # nouveautés : jamais la mémoire
            lignes = rc._executer(travaux, doc.get("departement", ""), "recherche des nouveautés")
        lignes = [a for a in lignes if not a.get("date") or a["date"] >= depuis[:10]]
    else:                                                               # jamais vérifié : tout depuis 2000
        travaux = [(q, p) for q in _requetes(doc) for p in [None, *presse.periodes()]]
        lignes = rc._executer(travaux, doc.get("departement", ""), "recherche complète")
    connus = {s for x in doc.get("cas_harcelement", []) for s in x.get("sources", [])}
    articles = rc.mettre_en_forme(lignes)
    articles = articles[~articles["lien"].isin(connus)] if not articles.empty else articles
    pertinents = rc.prefiltrer(articles) if not articles.empty else articles
    cas = pd.DataFrame()
    if not pertinents.empty:
        from outils import verification_cas
        cas = rc.rattacher(rc.extraire(pertinents))
        cas = verification_cas.verifier(cas[cas["uai"].eq(doc["uai"])].copy())
    from outils import sites_officiels
    visite = sites_officiels.chercher_un(doc)
    if not visite.empty:
        cas = pd.concat([cas, visite], ignore_index=True)
    episodes = rc.regrouper(cas) if not cas.empty else pd.DataFrame(columns=rc.COLONNES_CAS)
    resultat = {"articles": len(articles), "pertinents": len(pertinents), "episodes": episodes,
                "depuis": depuis, "enregistrement": None}
    if not simulation:
        if not episodes.empty:
            resultat["enregistrement"] = rc.enregistrer({"episodes": episodes})
        referentiel.collection().update_one({"_id": doc["uai"]}, {"$set": {
            "classification.date_derniere_verification": maintenant.isoformat(timespec="seconds")}})
    return resultat


AIDE = """Vous pouvez ensuite demander :
  • la fiche d'un autre établissement : --etablissement "Nom, Ville"
  • de chercher les nouveautés sans rien enregistrer : ajouter --simulation
  • la liste des cas à vérifier : --a-valider --excel
  • (bientôt) les personnes à contacter et leurs coordonnées (agent A1b), l'ajout dans Odoo (A3),
    un message prêt à envoyer (A4)."""
