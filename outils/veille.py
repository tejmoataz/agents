"""
Veille quotidienne d'A2 :  python -m agents.a2 --quotidien [--simulation]

Chaque jour ouvré (Airflow, lundi à vendredi, 9 h 30) : seulement les articles publiés depuis le dernier passage, sur toute la France
(le lundi, la période couvre le week-end).
  1. recherches nationales, par région et dans les journaux (~600 recherches, environ 30 minutes) ;
  2. mêmes étapes que la collecte complète : lecture, rattachement, enquêtes, agent vérificateur, enregistrement
     (les sites officiels sont relus lors de la mise à jour du référentiel, A1a, chaque lundi à 9 h 30) ;
  3. le « rapport du matin » est enregistré dans MongoDB (collection rapports_a2, un document par jour) ;
  4. les cas que l'agent ne peut pas classer seul vont dans la collection a_verifier_quotidien.
Pour la veille : Claude seulement et dépense plafonnée (veille.budget_usd). Un échec lève une erreur : Airflow
passe la tâche en rouge et la relance ; la mémoire des recherches évite de tout refaire.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from pathlib import Path
from datetime import datetime, timedelta, timezone

import pandas as pd

from config import CONFIG, RACINE
from outils import export_excel, llm, memoire, presse, recherche_chauds as rc, referentiel

V = CONFIG["veille"]


def _db():
    return referentiel._base()


def _chemin_projet(chemin) -> str:
    """Chemin relatif au dossier du projet (« donnees/exports/... ») : le même sur le PC et dans Airflow, où le chemin absolu est celui du conteneur Docker."""
    chemin = Path(chemin)
    try:
        return chemin.resolve().relative_to(RACINE).as_posix()
    except ValueError:
        return str(chemin)


def _paris(iso) -> str:
    """Date et heure de Paris, lisibles (« 16/11/2026 10:31 »)."""
    return pd.Timestamp(iso).tz_convert("Europe/Paris").strftime("%d/%m/%Y %H:%M")


def fenetre(jours_manuels: int | None = None, maintenant: datetime | None = None) -> tuple[datetime, int, str | None]:
    """
    Période à couvrir : (début de la période, nombre de jours pour les moteurs de recherche, dernier passage réussi).
    Aucune durée fixe : la période commence à l'heure du dernier passage réussi (moins une petite marge) et va jusqu'à maintenant.
    Un week-end ou un jour où l'ordinateur est resté éteint s'ajoute donc tout seul. Seul un rattrapage demandé à la main (--jours N) fixe la durée.
    """
    maintenant = maintenant or datetime.now(timezone.utc)
    derniere = (_db()["meta"].find_one({"_id": "veille_a2"}) or {}).get("derniere_execution")
    if jours_manuels:
        depuis = maintenant - timedelta(days=max(1, min(V["jours_max"], jours_manuels)))
    elif derniere:
        depuis = datetime.fromisoformat(derniere) - timedelta(hours=V["tolerance_heures"])
    else:
        depuis = maintenant - timedelta(days=V["premiere_fois_jours"])
    depuis = max(depuis, maintenant - timedelta(days=V["jours_max"]))                 # plafond : 30 jours
    jours = max(1, math.ceil((maintenant - depuis).total_seconds() / 86400))           # les moteurs ne comptent qu'en jours entiers
    return depuis, jours, derniere


def requetes() -> list[str]:
    regions = sorted(r for r in referentiel.collection().distinct("region", {"dans_perimetre": True}) if r)
    nationales = rc.construire_requetes([""])
    par_region = [q for region in regions for q in rc.construire_requetes([region])[: V["requetes_par_region"]]]
    par_journal = [f"{q} site:{j}" for j in V["journaux"] for q in nationales[: V["requetes_par_journal"]]]
    return list(dict.fromkeys(nationales + par_region + par_journal))


_STATS = {"recherches": 0, "anciens_ecartes": 0}


def collecter(depuis: datetime, jours: int) -> pd.DataFrame:
    """Articles publiés depuis `depuis`, sans ceux déjà enregistrés. Jamais la mémoire : une veille cherche du neuf."""
    travaux = [(f"{q} when:{jours}d", None) for q in requetes()]
    _STATS["recherches"] = len(travaux)
    _STATS["anciens_ecartes"] = 0
    print(f"Veille : {len(travaux)} recherches, articles publiés depuis le {_paris(depuis)} (heure de Paris)", flush=True)
    with memoire.sans_lecture("google_news", "bing_news"):
        lignes = rc._executer(travaux, "", "veille")
    if not lignes:
        return pd.DataFrame()
    articles = rc.mettre_en_forme(lignes)
    if articles.empty:
        return articles
    connus = set(referentiel.collection().distinct("cas_harcelement.sources"))
    articles = articles[~articles["lien"].isin(connus)].reset_index(drop=True)
    if "date" in articles.columns and not articles.empty:
        # Bing News ne filtre pas par date (« when:Nd » n'est pas pris en compte) : on écarte ici les articles plus vieux que la fenêtre
        limite = pd.Timestamp(depuis)
        anciens = pd.to_datetime(articles["date"], errors="coerce", utc=True, format="mixed") < limite              # un article sans date est gardé
        _STATS["anciens_ecartes"] = int(anciens.sum())
        if anciens.any():
            print(f"  {int(anciens.sum())} article(s) publiés avant le {_paris(depuis)} écartés", flush=True)
        articles = articles[~anciens].reset_index(drop=True)
    return articles


def _statuts(uais: set) -> dict:
    if not uais:
        return {}
    return {d["uai"]: {"statut": (d.get("classification") or {}).get("statut", "froid"), "nom": d.get("nom", ""),
                       "ville": d.get("ville", ""), "type": d.get("type", "")}
            for d in referentiel.collection().find({"uai": {"$in": sorted(uais)}})}


def _garder_a_verifier(a_verifier, jour: str) -> int:
    """Cas non classés : gardés dans MongoDB (le fichier de la dernière collecte complète n'est pas touché)."""
    if a_verifier is None or len(a_verifier) == 0:
        return 0
    col, n = _db()["a_verifier_quotidien"], 0
    for ligne in json.loads(a_verifier.to_json(orient="records", date_format="iso", force_ascii=False)):
        cle = hashlib.sha1(json.dumps(ligne, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        if not col.find_one({"_id": cle}, {"_id": 1}):
            col.insert_one({"_id": cle, "date_veille": jour, "statut": "en attente", **{str(k): v for k, v in ligne.items()}})
            n += 1
    return n


def _feuilles_en_plus(articles: pd.DataFrame, resultat: dict, rapport: dict) -> dict:
    """Onglets ajoutés à l'Excel habituel : mode d'emploi, cas du jour (un par ligne, avec l'établissement), tous les articles lus."""
    episodes = resultat["episodes"]
    morceaux = []
    for categorie, etiquette in (("chaud", "Chaud"), ("tiede", "Tiède")):
        t = export_excel._cas(episodes, categorie) if not episodes.empty else pd.DataFrame()
        if not t.empty:
            t.insert(0, "Catégorie", etiquette)
            morceaux.append(t)
    cas = pd.concat(morceaux, ignore_index=True) if morceaux else pd.DataFrame({"Cas du jour": ["Aucun cas de harcèlement ni de violence trouvé dans les articles de cette veille."]})
    liens = {s for liste in episodes["sources"] for s in liste} if not episodes.empty else set()
    dates = pd.to_datetime(articles["date"], errors="coerce", utc=True, format="mixed")      # chaque date est lue séparément
    liste = pd.DataFrame({"Date de publication": dates.dt.tz_convert("Europe/Paris").dt.strftime("%d/%m/%Y %H:%M"),
                          "Journal": articles["journal"], "Titre": articles["titre"],
                          "Cas retenu": articles["lien"].map(lambda lien: "Oui" if lien in liens else "Non"), "Lien": articles["lien"]})
    liste = liste.assign(_t=dates).sort_values("_t", ascending=False).drop(columns="_t")
    if rapport.get("depuis"):
        quand = (f"depuis le {_paris(rapport['depuis'])} (heure de Paris), c'est-à-dire depuis le dernier passage réussi moins {V['tolerance_heures']} h de marge "
                 f"pour les articles que les moteurs indexent avec retard ; si l'ordinateur est resté éteint (week-end, jour d'absence), la période "
                 f"s'allonge d'autant, au plus {V['jours_max']} jours")
    else:
        quand = f"pendant les {24 * rapport['depuis_jours']} dernières heures"
    explications = [
        f"Veille du {rapport['date']} : fichier créé chaque jour ouvré (lundi à vendredi) à 9 h 30 par Airflow (ou à la main : python -m agents.a2 --quotidien).", "",
        "CE QUE FAIT LA VEILLE",
        f"1. Elle cherche les articles publiés {quand}, dans toute la France : {_STATS['recherches']} recherches dans "
        "Google News et Bing News (nationales, par région, et dans une trentaine de journaux).",
        "2. Elle écarte les articles déjà enregistrés et ceux publiés avant la période (Bing ne filtre pas par date : "
        f"{rapport.get('anciens_ecartes', 0)} article(s) trop anciens écartés), puis un filtre gratuit garde ceux qui parlent d'un établissement scolaire et d'un fait "
        "de harcèlement ou de violence.",
        "3. Claude lit chaque article gardé : il extrait le fait, retrouve l'établissement (avec le lieu du journal quand le nom est ambigu) "
        "et classe le cas.",
        "4. Classement : CHAUD = harcèlement ou violence entre membres de l'établissement ; TIÈDE = action de prévention ou incident ; "
        "un cas que Claude ne peut pas classer seul va dans « À vérifier ».",
        "5. Les statuts sont enregistrés dans MongoDB (un statut ne baisse jamais, un seul article suffit pour Chaud).", "",
        "RÉSULTAT DE CETTE VEILLE",
        f"Articles nouveaux lus : {rapport['articles_nouveaux']} · pertinents : {rapport['pertinents']} · établissements qui passent à Chaud : "
        f"{len(rapport['nouveaux_chauds'])} · cas à vérifier : {rapport['a_verifier']}.",
        f"Dépense Claude : {rapport['depense_claude_usd']} $ · durée : {rapport['duree_min']} min.",
        *([f"Moteur(s) de recherche suspendu(s) car ils refusaient les requêtes : {', '.join(rapport['sources_suspendues'])} (les autres ont continué)."]
          if rapport.get("sources_suspendues") else []), "",
        "ONGLETS : Résumé (chiffres) · Chauds et Tièdes (un établissement par ligne) · Cas du jour (un cas par ligne, avec l'article) · "
        "À vérifier (cas à décider) · Articles du jour (tous les articles lus ; « Cas retenu » = oui si un cas en est sorti).",
        "LIMITES : les moteurs ne donnent pas tous les articles publiés ; Google News refuse parfois les requêtes ; un cas n'est ajouté que s'il "
        "n'est pas déjà enregistré."]
    return {"Lisez-moi": pd.DataFrame({"Ce que fait la veille quotidienne": explications}), "Cas du jour": cas, "Articles du jour": liste}


def _periode(rapport: dict) -> list[str]:
    """Lignes « Période couverte » : exacte (depuis le dernier passage) ; pour un ancien rapport, en jours."""
    if not rapport.get("depuis"):
        return [f"  Période couverte : {rapport['depuis_jours']} derniers jours"]
    lignes = [f"  Période couverte : depuis le {_paris(rapport['depuis'])} (heure de Paris)"]
    if rapport.get("manuel"):
        lignes.append(f"  Rattrapage demandé à la main : {rapport['depuis_jours']} jour(s)")
    elif rapport.get("derniere_veille"):
        lignes.append(f"  Dernier passage réussi : {_paris(rapport['derniere_veille'])} (marge de {V['tolerance_heures']} h avant)")
    else:
        lignes.append("  Premier passage : aucun passage réussi avant")
    return lignes


def texte(rapport: dict) -> str:
    lignes = [f"RAPPORT DU MATIN – veille du {rapport['date']}{' (SIMULATION : rien n enregistré)' if rapport.get('simulation') else ''}",
              *_periode(rapport),
              f"  Articles nouveaux : {rapport['articles_nouveaux']} · pertinents : {rapport['pertinents']}",
              f"  Nouveaux établissements Chauds : {len(rapport['nouveaux_chauds'])}"]
    lignes += [f"    - {c['nom']} ({c['ville']}) : {c['avant']} → chaud" for c in rapport["nouveaux_chauds"][:15]]
    if len(rapport["nouveaux_chauds"]) > 15:
        lignes.append(f"    … et {len(rapport['nouveaux_chauds']) - 15} autres (voir MongoDB, collection rapports_a2)")
    if rapport.get("anciens_ecartes"):
        lignes.append(f"  Articles trop anciens écartés (Bing ne filtre pas par date) : {rapport['anciens_ecartes']}")
    if rapport.get("sources_suspendues"):
        lignes.append(f"  Moteurs suspendus pendant la veille (refus répétés) : {', '.join(rapport['sources_suspendues'])}")
    lignes += [f"  Cas à vérifier : {rapport['a_verifier']}",
               f"  Dépense Claude : {rapport['depense_claude_usd']} $ · durée : {rapport['duree_min']} min"]
    if rapport.get("fichier_excel"):
        lignes.append(f"  Fichier Excel (dans le dossier du projet) : {rapport['fichier_excel']}")
    return "\n".join(lignes)


def lancer(simulation: bool = False, jours: int | None = None) -> dict:
    debut = time.perf_counter()
    if V.get("claude_seul"):
        for tache in CONFIG["taches"].values():
            tache["fournisseurs"] = ["claude"]
    CONFIG["relais"]["budget_claude_usd"] = V["budget_usd"]
    presse.reinitialiser_sources()
    presse.activer_coupe_circuit(True)                                  # un moteur qui refuse (503, 429) ne ralentit plus toute la veille
    maintenant, jour = datetime.now(timezone.utc), datetime.now().date().isoformat()
    depuis, jours_recherche, derniere = fenetre(jours, maintenant)         # jours : rattrapage demandé à la main (--jours N), sinon depuis le dernier passage
    articles = collecter(depuis, jours_recherche)
    rapport = {"_id": jour, "date": jour, "depuis_jours": jours_recherche, "depuis": depuis.isoformat(timespec="seconds"),
               "manuel": bool(jours), "derniere_veille": derniere,
               "articles_nouveaux": len(articles), "pertinents": 0, "nouveaux_chauds": [], "a_verifier": 0,
               "simulation": simulation, "anciens_ecartes": _STATS["anciens_ecartes"]}
    resultat = None
    if not articles.empty:
        resultat = rc.chercher_chauds([], articles=articles, sites=False)
        rapport["pertinents"] = int(resultat["pertinents"])
        episodes = resultat["episodes"]
        chauds = set(episodes.loc[episodes["categorie"].eq("chaud"), "uai"]) if not episodes.empty else set()
        avant = _statuts(chauds)                                       # AVANT l'enregistrement
        rapport["nouveaux_chauds"] = [{"uai": u, "nom": d["nom"], "ville": d["ville"], "avant": d["statut"]}
                                      for u, d in sorted(avant.items()) if d["statut"] != "chaud"]
        rapport["a_verifier"] = len(resultat.get("a_verifier", []))       # cas trouvés ce jour-là (doublons compris)
        if not simulation:
            rapport["enregistrement"] = rc.enregistrer(resultat)
            _garder_a_verifier(resultat.get("a_verifier"), jour)
    rapport["sources_suspendues"] = presse.suspendues()
    rapport["depense_claude_usd"] = round(llm.depense_claude(), 3)
    rapport["duree_min"] = round((time.perf_counter() - debut) / 60, 1)
    if resultat is not None and V.get("excel", True):
        try:
            rapport["fichier_excel"] = _chemin_projet(export_excel.exporter_resultat(resultat, simulation, nom="veille",
                                                                                    en_plus=_feuilles_en_plus(articles, resultat, rapport)))
        except Exception as erreur:                                     # le fichier est un plus : il n'empêche jamais d'enregistrer le rapport
            rapport["fichier_excel"] = f"non créé ({type(erreur).__name__} : {str(erreur)[:80]})"
    if not simulation:
        _db()["rapports_a2"].replace_one({"_id": jour}, rapport, upsert=True)
        _db()["meta"].update_one({"_id": "veille_a2"}, {"$set": {"derniere_execution": maintenant.isoformat(timespec="seconds")}},
                                 upsert=True)
    print("\n" + texte(rapport), flush=True)
    return rapport
