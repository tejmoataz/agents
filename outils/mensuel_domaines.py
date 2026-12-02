"""
Découverte MENSUELLE d'établissements (Égypte, Maroc) par leurs domaines web, sans liste figée :

    python -m outils.mensuel_domaines                    -> passage complet, enregistre les NOUVEAUX établissements
    python -m outils.mensuel_domaines --simulation       -> même passage, n'écrit rien
    python -m outils.mensuel_domaines --limite 20        -> ne lit que 20 sites (premier essai)
    python -m outils.mensuel_domaines --bilan            -> ce que la base contient grâce à cette découverte (n'écrit rien, ne lit aucun site)

Chaque mois : crt.sh donne les domaines actifs sous « edu.eg » et « ac.ma » ; seuls les domaines NOUVEAUX sont lus (le site officiel : nom, type, emails,
téléphones) ; un établissement reconnu est ajouté à la base (marqué version 1, séparé de la collecte France) ou, s'il y est déjà, complété sans
écraser. Un cache (collection « decouverte_domaines ») retient ce qui a été vu : les pages de connexion, les maternelles et les doublons ne sont pas relus,
un site illisible est réessayé aux passages suivants (3 essais au plus). Aucun mois manqué ne fait perdre quoi que ce soit : le passage compare toujours
l'état d'aujourd'hui à la base.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pandas as pd

from config import CONFIG, RACINE
from outils import controles, numeros
from outils import decouverte_sites as ds
from outils import referentiel
from outils.referentiel import CHAMPS, cle_un

D = CONFIG["decouverte_domaines"]
PAYS = {"eg": "Égypte", "ma": "Maroc"}
STATUTS_FINAUX = {"etablissement", "non_etablissement", "hors_perimetre", "doublon"}       # jamais relus
STATUTS_A_REESSAYER = {"illisible", "sans_nom"}                                           # relus aux passages suivants, 3 essais au plus
LIBELLES = {"illisible": "site illisible", "sans_nom": "sans nom exploitable", "non_etablissement": "page de connexion ou de service",
            "hors_perimetre": "maternelle ou primaire", "doublon": "même établissement qu'un autre domaine"}


def _cache():
    return referentiel._base()[D["collection_cache"]]


def _pays(suffixe: str) -> tuple[str, str]:
    code = suffixe.rsplit(".", 1)[-1]
    return PAYS.get(code, code.upper()), ds.REGIONS.get(code, code.upper())


def _a_lire(doc: dict | None, maintenant: datetime) -> bool:
    """Nouveau domaine : oui. Site illisible ou sans nom : réessai après quelques semaines, jusqu'à 3 essais. Le reste : jamais."""
    if doc is None:
        return True
    if doc.get("statut") in STATUTS_A_REESSAYER and doc.get("tentatives", 0) < D["tentatives_max"]:
        derniere = datetime.fromisoformat(doc.get("derniere_lecture") or doc.get("premiere_vue"))
        return maintenant - derniere >= timedelta(days=D["delai_nouvel_essai_jours"])
    return False


REGION_DU_PAYS = {nom: ds.REGIONS[code] for code, nom in PAYS.items()}


def _controler(fiches_ok: list[dict]) -> dict:
    """Mêmes contrôles que les listes du monde : numéros et emails faux, personnels ou partagés retirés, site web normalisé. Écrit dans les fiches."""
    if not fiches_ok:
        return {}
    df = pd.DataFrame([{k: f.get(k, "") for k in ("nom", "pays", "telephone", "email", "site_web", "source_email")} for f in fiches_ok])
    motifs: dict = {}
    for pays in df["pays"].unique():
        masque = df["pays"] == pays
        df.loc[masque], rejets = numeros.controler(df[masque], REGION_DU_PAYS.get(pays))
        motifs.update({f"téléphone : {m}": n for m, n in rejets.items()})
    df, rejets = controles.controler(df)
    motifs.update(rejets)
    for i, fiche in enumerate(fiches_ok):
        fiche.update({k: df.iloc[i][k] for k in ("telephone", "email", "site_web", "source_email")})
    return motifs


def _nettoyer(col, simulation: bool) -> dict:
    """
    Reprend les établissements déjà enregistrés par cette découverte : adresses que les contrôles refusent aujourd'hui (boîte technique, factice, personnelle)
    et emails ou numéros partagés par plus de 2 établissements sont retirés. Sans danger à chaque passage : ne retire que de mauvaises valeurs.
    """
    docs = list(col.find({"sources": {"$regex": "crt.sh"}}, {"nom": 1, "email": 1, "telephone": 1, "site_web": 1}))
    a_vider: dict = {}
    retires = {"emails refusés": 0, "emails partagés": 0, "téléphones partagés": 0}
    for d in docs:
        if d.get("email") and controles.controler_email(d["email"], d.get("site_web", ""))[1]:
            a_vider.setdefault(d["_id"], set()).add("email")
            retires["emails refusés"] += 1
    for champ, maximum, libelle in (("email", CONFIG["controle_contacts"]["etablissements_par_email"], "emails partagés"),
                                    ("telephone", CONFIG["controle_numeros"]["etablissements_par_numero"], "téléphones partagés")):
        par_valeur: dict = {}
        for d in docs:
            if d.get(champ) and champ not in a_vider.get(d["_id"], ()):
                par_valeur.setdefault(d[champ], []).append(d)
        for valeur, liste in par_valeur.items():
            if maximum and len({d["nom"] for d in liste}) > maximum:
                for d in liste:
                    a_vider.setdefault(d["_id"], set()).add(champ)
                retires[libelle] += len(liste)
    if not simulation:
        for identifiant, champs in a_vider.items():
            col.update_one({"_id": identifiant}, {"$set": {**{c: "" for c in champs}, **({"source_email": ""} if "email" in champs else {})}})
    return retires


def _retirer_noms_invalides(col, cache, simulation: bool, dossier: Path | None = None) -> dict:
    """
    Reprend les établissements créés par cette découverte dont le nom ne passe pas les règles d'aujourd'hui (personne, slogan, page d'erreur, organisme) :
    un nom réparable est corrigé (« Mastery School Website » devient « Mastery School »), les autres sont retirés de la base après sauvegarde de leurs valeurs
    et leur domaine est remis dans le cache (« sans nom » à réessayer, ou « organisme » définitif). Ne touche jamais aux établissements venus d'ailleurs.
    """
    compte = {"renommes": 0, "retires": 0}
    invalides = []
    for d in col.find({"origine": {"$regex": "^crt\\.sh"}}):
        domaine = (d.get("domaines") or [""])[0]
        verdict = ds.verdict_nom(d.get("nom", ""), d.get("nom_local", ""), domaine)
        if verdict != "ok":
            invalides.append((d, domaine, verdict))
    retires = []
    for d, domaine, verdict in invalides:
        nom2, local2 = ds.choisir_noms({"titre": d.get("nom", "")}, domaine) if verdict == "inexploitable" else ("", "")
        if nom2:
            compte["renommes"] += 1
            if not simulation:
                col.update_one({"_id": d["_id"]}, {"$set": {"nom": nom2, "nom_local": local2 or d.get("nom_local", ""), "cle_nom": cle_un(nom2)}})
        else:
            compte["retires"] += 1
            retires.append((d, verdict))
    if retires and not simulation:
        dossier = dossier or RACINE / "donnees" / "sauvegardes"
        dossier.mkdir(parents=True, exist_ok=True)
        (dossier / f"retrait_noms_{datetime.now():%Y%m%d_%H%M}.json").write_text(
            json.dumps([{k: v for k, v in d.items()} for d, _ in retires], ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        for d, verdict in retires:
            col.delete_one({"_id": d["_id"]})
            for domaine in d.get("domaines", []):
                cache.update_one({"_id": domaine}, {"$set": {"statut": "non_etablissement" if verdict == "organisme" else "sans_nom", "tentatives": 0,
                                                              "raison": "organisme (société, fondation, fonds…)" if verdict == "organisme" else "nom non exploitable",
                                                              "derniere_lecture": datetime.now(timezone.utc).isoformat(timespec="seconds")}})
    return compte


def _identifiant(domaine: str) -> str:
    return CONFIG["decouverte"]["prefixe_identifiant"] + hashlib.sha1(f"domaine|{domaine}".encode()).hexdigest()[:8].upper()


def _enregistrer(col, fiche: dict, maintenant: str, simulation: bool) -> str:
    """'nouveau' | 'complete' | 'reconnu'. Retrouve d'abord l'établissement par son domaine, puis par son nom : jamais de doublon, jamais d'écrasement."""
    domaine, motif = fiche["domaine"], re.compile(r"(^|//|\.)" + re.escape(fiche["domaine"]) + r"(/|$)", re.I)
    cle_nom, cle_ville = cle_un(fiche["nom"]), cle_un(fiche["ville"])
    existant = col.find_one({"domaines": domaine}) or col.find_one({"site_web": {"$regex": motif.pattern, "$options": "i"}}) \
        or col.find_one({"cle_nom": cle_nom, "pays": fiche["pays"]})
    if existant:
        ajouts = {c: fiche[c] for c in ("email", "telephone", "site_web", "nom_local", "adresse", "ville") if fiche[c] and not existant.get(c)}
        if not simulation:
            col.update_one({"_id": existant["_id"]}, {"$set": {**ajouts, **({"date_mise_a_jour": maintenant} if ajouts else {})}, "$addToSet": {"domaines": domaine}})
        return "complete" if ajouts else "reconnu"
    if not simulation:
        col.insert_one({"_id": _identifiant(domaine), "uai": _identifiant(domaine), **{c: "" for c in CHAMPS},
                        "nom": fiche["nom"], "nom_local": fiche["nom_local"], "type": fiche["type"], "type_source": fiche["type_origine"], "ville": fiche["ville"],
                        "adresse": fiche["adresse"], "pays": fiche["pays"], "telephone": fiche["telephone"], "email": fiche["email"], "source_email": fiche["source_email"],
                        "site_web": fiche["site_web"], "latitude": fiche["latitude"], "longitude": fiche["longitude"], "domaines": [domaine],
                        "sources": fiche["sources"], "origine": f"{fiche['sources']} (monde)", "dans_perimetre": False,
                        "perimetre_v1": cle_un(fiche["pays"]) in {cle_un(p) for p in CONFIG["monde"]["pays_version_1"]}, "present_dans_sources": True,
                        "cle_nom": cle_nom, "cle_ville": cle_ville,
                        "verification": {"par": fiche["sources"].split(" + "), "date": maintenant, "origine": f"{fiche['sources']} (monde)"},
                        "date_premiere_vue": maintenant, "date_creation": maintenant, "date_mise_a_jour": maintenant})
    return "nouveau"


def lancer(simulation: bool = False, limite: int | None = None, suffixes: list[str] | None = None, client=None, lister=None, lecteur=None,
           pause: float | None = None, dossier_export: Path | None = None, excel: bool = True, dossier_sauvegarde: Path | None = None) -> dict:
    lister = lister or ds.domaines_crtsh
    pause = D["pause_s"] if pause is None else pause
    maintenant_dt = datetime.now(timezone.utc)
    maintenant = maintenant_dt.isoformat(timespec="seconds")
    cache, col = _cache(), referentiel.collection()
    rapport = {"date": maintenant, "simulation": simulation, "suffixes": {}, "erreurs": [], "nouveaux": [], "completes": [], "reconnus": 0, "non_retenus": [],
               "fichier": "", "controles": {}, "nettoyage": {}, "noms_corriges": {"renommes": 0, "retires": 0}}
    a_lire = []
    propre = client or httpx.Client(follow_redirects=True)
    try:
        if lecteur is None:                                          # liste de secours (noms d'universités par domaine) : chargée une fois, jamais bloquante
            try:
                noms_secours = ds.noms_hipo(propre)
            except (ds.DecouverteErreur, httpx.HTTPError) as erreur:
                noms_secours = {}
                rapport["erreurs"].append(str(erreur))
            lecteur = lambda domaine, pays, region, suffixe: ds.fiche_domaine(domaine, pays, region, suffixe, noms_secours)
        for suffixe in suffixes or D["suffixes"]:
            try:
                domaines = lister(suffixe, propre)
            except ds.DecouverteErreur as erreur:
                rapport["erreurs"].append(str(erreur))
                continue
            connus = {d["_id"]: d for d in cache.find({"suffixe": suffixe})}
            stats = {"domaines": len(domaines), "nouveaux_domaines": 0, "relus": 0, "deja_traites": 0}
            for domaine in domaines["domaine"]:
                doc = connus.get(domaine)
                if doc is None:
                    stats["nouveaux_domaines"] += 1
                    a_lire.append((suffixe, domaine, doc))
                elif _a_lire(doc, maintenant_dt):
                    stats["relus"] += 1
                    a_lire.append((suffixe, domaine, doc))
                else:
                    stats["deja_traites"] += 1
            rapport["suffixes"][suffixe] = stats
    finally:
        if client is None:
            propre.close()
    if limite:
        a_lire = a_lire[:limite]
    fiches = []
    for i, (suffixe, domaine, doc) in enumerate(a_lire):
        pays, region = _pays(suffixe)
        try:
            fiche = lecteur(domaine, pays, region, suffixe)
        except Exception as erreur:                                  # un site qui plante ne doit jamais arrêter le passage
            fiche = {"domaine": domaine, "pays": pays, "statut": "illisible", "raison": f"erreur : {type(erreur).__name__}", "nom": "", "titre": ""}
        fiche.update({"suffixe": suffixe, "tentatives": (doc or {}).get("tentatives", 0) + 1, "premiere_vue": (doc or {}).get("premiere_vue", maintenant)})
        fiches.append(fiche)
        if pause and i < len(a_lire) - 1:
            time.sleep(pause)
    vus: dict[tuple, dict] = {}                                      # même nom dans le même pays : un seul établissement (le domaine le plus court)
    for fiche in sorted((f for f in fiches if f["statut"] == "etablissement"), key=lambda f: (len(f["domaine"]), f["domaine"])):
        cle = (cle_un(fiche["nom"]), fiche["pays"])
        if cle in vus:
            fiche.update({"statut": "doublon", "raison": f"même établissement que {vus[cle]['domaine']}"})
            vus[cle].setdefault("autres_domaines", []).append(fiche["domaine"])
        else:
            vus[cle] = fiche
    rapport["controles"] = _controler([f for f in fiches if f["statut"] == "etablissement"])
    for fiche in fiches:
        if not simulation:
            cache.replace_one({"_id": fiche["domaine"]}, {"_id": fiche["domaine"], "suffixe": fiche["suffixe"], "statut": fiche["statut"], "raison": fiche.get("raison", ""),
                                                          "nom": fiche.get("nom", ""), "titre": fiche.get("titre", ""), "tentatives": fiche["tentatives"],
                                                          "premiere_vue": fiche["premiere_vue"], "derniere_lecture": maintenant}, upsert=True)
        if fiche["statut"] == "etablissement":
            issue = _enregistrer(col, fiche, maintenant, simulation)
            for autre in fiche.get("autres_domaines", []):
                if not simulation:
                    col.update_one({"domaines": fiche["domaine"]}, {"$addToSet": {"domaines": autre}})
            if issue == "nouveau":
                rapport["nouveaux"].append(fiche)
            elif issue == "complete":
                rapport["completes"].append(fiche)
            else:
                rapport["reconnus"] += 1
        else:
            rapport["non_retenus"].append(fiche)
    rapport["lus"] = len(fiches)
    rapport["noms_corriges"] = _retirer_noms_invalides(col, cache, simulation, dossier_sauvegarde)
    rapport["nettoyage"] = _nettoyer(col, simulation)
    if excel and fiches:
        dossier = dossier_export or RACINE / "donnees" / "exports"
        dossier.mkdir(parents=True, exist_ok=True)
        chemin = dossier / f"decouverte_{maintenant_dt:%Y%m%d_%H%M}.xlsx"
        colonnes = ["nom", "nom_local", "type", "pays", "ville", "site_web", "email", "telephone", "domaine", "suffixe"]
        with pd.ExcelWriter(chemin) as ecrivain:
            pd.DataFrame(rapport["nouveaux"], columns=colonnes).to_excel(ecrivain, sheet_name="Nouveaux", index=False)
            pd.DataFrame(rapport["completes"], columns=colonnes).to_excel(ecrivain, sheet_name="Complétés", index=False)
            pd.DataFrame([{"domaine": f["domaine"], "suffixe": f["suffixe"], "statut": LIBELLES.get(f["statut"], f["statut"]), "raison": f.get("raison", ""),
                           "titre": f.get("titre", "")} for f in rapport["non_retenus"]], columns=["domaine", "suffixe", "statut", "raison", "titre"]
                          ).to_excel(ecrivain, sheet_name="Non retenus", index=False)
        try:
            rapport["fichier"] = chemin.relative_to(RACINE).as_posix()
        except ValueError:
            rapport["fichier"] = str(chemin)
    return rapport


def texte(rapport: dict) -> str:
    lignes = [f"RAPPORT MENSUEL – découverte d'établissements par leurs domaines (Égypte, Maroc) – {rapport['date'][:10]}" + (" (SIMULATION : rien n'a été enregistré)" if rapport["simulation"] else "")]
    for suffixe, s in rapport["suffixes"].items():
        lignes.append(f"  {suffixe} : {s['domaines']} domaines · {s['nouveaux_domaines']} nouveaux · {s['relus']} à réessayer · {s['deja_traites']} déjà traités")
    for erreur in rapport["erreurs"]:
        lignes.append(f"  ERREUR : {erreur}")
    comptes = {}
    for f in rapport["non_retenus"]:
        comptes[f["statut"]] = comptes.get(f["statut"], 0) + 1
    lignes.append(f"  Sites lus ce mois-ci : {rapport['lus']}" + "".join(f" · {LIBELLES[s]} : {n}" for s, n in comptes.items()))
    raisons = {}
    for f in rapport["non_retenus"]:
        if f["statut"] == "illisible":
            motif = f.get("raison", "").removeprefix("site illisible : ")
            raisons[motif] = raisons.get(motif, 0) + 1
    if raisons:
        lignes.append("  Sites illisibles, par raison : " + " · ".join(f"{m} {n}" for m, n in sorted(raisons.items(), key=lambda x: -x[1])))
    nouveaux = rapport["nouveaux"]
    lignes.append(f"  Nouveaux établissements : {len(nouveaux)} (dont {sum(1 for f in nouveaux if f['email'])} avec un email, {sum(1 for f in nouveaux if f['telephone'])} avec un téléphone)")
    lignes += [f"    - {f['domaine']} · {f['type']} · {f['pays']} · {f['nom']}" for f in nouveaux[:15]]               # le nom en dernier : une ligne avec de l'arabe reste lisible
    if len(nouveaux) > 15:
        lignes.append(f"    … et {len(nouveaux) - 15} autres (voir le fichier Excel)")
    secours = sum(1 for f in nouveaux if f.get("source_nom") == "liste Hipo")
    if secours:
        lignes.append(f"  Dont {secours} nommé(s) par la liste Hipo (le site ne donnait pas de nom exploitable)")
    refus = {k: n for k, n in {**rapport["controles"], **{f"retiré de la base : {k}": n for k, n in rapport["nettoyage"].items()}}.items() if n}
    if refus:
        lignes.append("  Contrôles : " + " · ".join(f"{k} {n}" for k, n in refus.items()))
    corriges = rapport["noms_corriges"]
    if corriges["renommes"] or corriges["retires"]:
        lignes.append(f"  Noms non exploitables déjà en base : {corriges['renommes']} corrigé(s), {corriges['retires']} retiré(s) (sauvegarde dans donnees/sauvegardes)")
    lignes.append(f"  Déjà connus et complétés : {len(rapport['completes'])} · reconnus sans rien ajouter : {rapport['reconnus']}")
    if rapport["fichier"]:
        lignes.append(f"  Fichier Excel (dans le dossier du projet) : {rapport['fichier']}")
    return "\n".join(lignes)


def bilan() -> str:
    """Ce que la base contient grâce à la découverte par domaines, et l'état du cache. Ne lit que la base."""
    col, cache = referentiel.collection(), _cache()
    filtre = {"sources": {"$regex": "crt.sh"}}
    total = col.count_documents(filtre)
    lignes = [f"BILAN – établissements issus de la découverte par domaines : {total}"]
    if total:
        lignes.append(f"  avec un email : {col.count_documents({**filtre, 'email': {'$ne': ''}})} · avec un téléphone : {col.count_documents({**filtre, 'telephone': {'$ne': ''}})} · "
                      f"avec une ville : {col.count_documents({**filtre, 'ville': {'$ne': ''}})}")
        lignes.append("  par pays : " + " · ".join(f"{p} {col.count_documents({**filtre, 'pays': p})}" for p in PAYS.values()))
        lignes.append("  par type : " + " · ".join(f"{t} {col.count_documents({**filtre, 'type': t})}" for t in ("universités", "écoles supérieures et instituts", "lycées et collèges")))
    statuts = {}
    for doc in cache.find({}, {"statut": 1}):
        statuts[doc["statut"]] = statuts.get(doc["statut"], 0) + 1
    lignes.append("  domaines déjà vus : " + (f"{sum(statuts.values())} (" + " · ".join(f"{LIBELLES.get(k, 'établissement')} {n}" for k, n in sorted(statuts.items())) + ")" if statuts else "aucun"))
    return "\n".join(lignes)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Découverte mensuelle d'établissements par leurs domaines (crt.sh) puis lecture de leur site officiel.")
    parser.add_argument("--simulation", action="store_true", help="ne rien enregistrer")
    parser.add_argument("--limite", type=int, help="nombre maximum de sites à lire (premier essai)")
    parser.add_argument("--suffixes", nargs="+", help="suffixes à explorer (par défaut : ceux de config.yaml)")
    parser.add_argument("--bilan", action="store_true", help="afficher ce que la base contient grâce à cette découverte, sans rien lire ni écrire")
    args = parser.parse_args()
    if args.bilan:
        raise SystemExit(print(bilan()))
    from outils import affichage                                    # l'arabe s'affiche à l'endroit dans le terminal (les journaux d'Airflow, eux, gardent le texte tel quel)
    print(affichage.pour_terminal(texte(lancer(simulation=args.simulation, limite=args.limite, suffixes=args.suffixes))))
