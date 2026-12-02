"""
UNE SEULE COMMANDE pour collecter tout ce qui est possible sur les établissements du Maroc et d'Égypte (primaire seul et maternelle exclus) :

    python -m outils.collecte_complete --simulation      -> toutes les étapes, RIEN n'est écrit dans la base (Excel d'inspection seulement)
    python -m outils.collecte_complete                   -> les mêmes étapes, enregistre dans la base
    python -m outils.collecte_complete --pays MA         -> un seul pays
    python -m outils.collecte_complete --avec-claude     -> ajoute le secours Claude (payant, plafonné) à l'étape de complément

Étapes, dans l'ordre de priorité des sources (liste officielle > site de l'établissement > OpenStreetMap > recherche web) :
  1. listes officielles (Maroc, Égypte) : lues si le fichier est dans donnees/sources/officielles, sinon sautées avec le nom du fichier attendu ;
  2. découverte par domaines (crt.sh : edu.eg, ac.ma) puis lecture des sites officiels : noms, emails, téléphones ;
  3. OpenStreetMap (export HOT/HDX) : tous les lieux d'enseignement, avec province, commune, coordonnées ;
  4. Overture Maps (gratuit) : téléphones, sites et emails, qui complètent les fiches et créent les établissements manquants (tuiles gardées sur disque,
     reprenable) ; puis sites et contacts des lieux OpenStreetMap (ROR, Wikidata), reprenable aussi ;
  5. complément : public ou privé, niveaux, adresse sans code postal, liens (mots-clés d'abord, Claude en secours avec --avec-claude).
Une étape qui échoue n'arrête pas les suivantes : elle est signalée dans le bilan final. Chaque étape peut être relancée seule (voir leurs modules).
Arrêt : Ctrl+C (ce qui est fait est gardé ; l'étape 4 reprend où elle s'est arrêtée).
"""
from __future__ import annotations

import argparse
import time
import traceback

from config import CONFIG

PAYS = {"MA": "Maroc", "EG": "Égypte"}


def _etape(numero: int, titre: str, fonction, bilan: list) -> None:
    print(f"\n=== Étape {numero} : {titre} ===", flush=True)
    debut = time.time()
    try:
        print(fonction(), flush=True)
        bilan.append((numero, titre, "OK", round(time.time() - debut)))
    except KeyboardInterrupt:
        bilan.append((numero, titre, "ARRÊTÉ (Ctrl+C)", round(time.time() - debut)))
        raise
    except Exception as erreur:                                    # une étape en panne n'arrête pas les autres
        print(f"ERREUR : {type(erreur).__name__} : {str(erreur)[:300]}", flush=True)
        traceback.print_exc(limit=2)
        bilan.append((numero, titre, f"ÉCHEC : {type(erreur).__name__}", round(time.time() - debut)))


def lancer(simulation: bool = True, pays: list[str] | None = None, avec_claude: bool = False, limite_complement: int | None = None) -> list:
    codes = pays or list(PAYS)
    noms = [PAYS[c] for c in codes]
    bilan: list = []

    def listes() -> str:
        from outils import fusion_officielle, liste_officielle
        sortie = []
        for nom in noms:
            try:
                sorties = liste_officielle.charger(nom)
            except ValueError as e:
                sortie.append(str(e))
                continue
            sortie.append(liste_officielle.resume(sorties))
            if any("erreur" not in s for s in sorties):
                sortie.append(fusion_officielle.texte(fusion_officielle.fusionner(sorties, liste_officielle.reglages(nom), simulation=simulation)))
        return "\n".join(sortie) + "\n(Une liste « INDISPONIBLE » est sautée : déposez son fichier dans donnees/sources/officielles puis relancez.)"

    def domaines() -> str:
        from outils import mensuel_domaines
        return mensuel_domaines.texte(mensuel_domaines.lancer(simulation=simulation))

    def osm() -> str:
        from outils import affichage, import_osm
        return affichage.pour_terminal(import_osm.texte(import_osm.lancer(simulation=simulation, pays=codes)))

    def overture() -> str:
        from outils import affichage, import_overture
        return affichage.pour_terminal(import_overture.texte(import_overture.lancer(simulation=simulation, pays=codes)))

    def contacts_osm() -> str:
        from outils import collecte_osm
        collecte_osm.collecte(collecte_osm.DOSSIER, codes, None)
        return collecte_osm.exporter(collecte_osm.DOSSIER, codes).as_posix()

    def complement() -> str:
        from outils import completer_web
        rapport = completer_web.completer(simulation, limite_complement, noms, claude=avec_claude)
        _DETAILS.extend(rapport["details"])
        return completer_web.texte(rapport)

    _etape(1, "listes officielles", listes, bilan)
    _etape(2, "découverte par domaines et sites officiels", domaines, bilan)
    _etape(3, "OpenStreetMap (HOT/HDX)", osm, bilan)
    _etape(4, "Overture Maps : téléphones, sites et emails (gratuit)", overture, bilan)
    _etape(4, "sites et contacts des lieux OpenStreetMap (ROR, Wikidata)", contacts_osm, bilan)
    # le fichier d'état de l'étape 4 est repris par l'étape 3 : on la rejoue si des contacts ont été trouvés et qu'on écrit
    if not simulation:
        _etape(3, "OpenStreetMap, reprise des contacts trouvés à l'étape 4", osm, bilan)
    _etape(5, "complément : public/privé, niveaux, adresse, liens", complement, bilan)
    return bilan


_DETAILS: list = []                       # ce que l'étape de complément a trouvé (ajouté à l'Excel, même en simulation)
COLONNES_EXCEL = ["nom", "nom_local", "type", "niveaux", "secteur", "pays", "region", "province", "ville", "adresse", "telephone", "email", "site_web", "liens",
                  "latitude", "longitude", "sources", "licence"]


def exporter_excel(noms: list[str], bilan: list, simulation: bool, dossier=None):
    """UN fichier Excel à envoyer : résumé, tous les établissements du Maroc / d'Égypte (état de la base) et ce que le complément a trouvé. Ne lit que la base."""
    from datetime import datetime

    import pandas as pd

    from config import RACINE
    from outils import referentiel
    col = referentiel.collection()
    docs = list(col.find({"pays": {"$in": noms}}, {c: 1 for c in COLONNES_EXCEL} | {"_id": 0}))
    tout = pd.DataFrame(docs).reindex(columns=COLONNES_EXCEL)
    for c in ("niveaux", "liens"):
        tout[c] = tout[c].map(lambda v: ", ".join(v) if isinstance(v, list) else (v if isinstance(v, str) else ""))
    tout = tout.fillna("").sort_values(["pays", "ville", "nom"], key=lambda s: s.astype(str).str.lower())
    resume = [("Date", datetime.now().strftime("%Y-%m-%d %H:%M")), ("Mode", "SIMULATION (base non modifiée)" if simulation else "RÉEL (base mise à jour)"),
              ("Établissements au total", len(tout))]
    for pays in noms:
        p = tout[tout["pays"] == pays]
        resume += [(f"{pays} : établissements", len(p))] + [(f"{pays} : avec {c}", int((p[c] != "").sum())) for c in ("site_web", "email", "telephone", "adresse", "secteur", "niveaux")]
        resume += [(f"{pays} : {t}", int((p["type"] == t).sum())) for t in sorted(p["type"].unique()) if t]
    resume += [(f"Étape {n} · {t}", f"{e} ({d} s)") for n, t, e, d in bilan]
    resume.append(("Licence", "Données OpenStreetMap : ODbL © les contributeurs d'OpenStreetMap"))
    dossier = dossier or RACINE / "donnees" / "exports"
    dossier.mkdir(parents=True, exist_ok=True)
    chemin = dossier / f"collecte_maroc_egypte_{datetime.now():%Y%m%d_%H%M}.xlsx"
    with pd.ExcelWriter(chemin) as w:
        pd.DataFrame(resume, columns=["Information", "Valeur"]).to_excel(w, sheet_name="Résumé", index=False)
        for pays in noms:
            tout[tout["pays"] == pays].to_excel(w, sheet_name=pays[:30], index=False)
        if _DETAILS:
            pd.DataFrame(_DETAILS).to_excel(w, sheet_name="Complément trouvé", index=False)
    return chemin


def texte_bilan(bilan: list, simulation: bool, noms: list[str] | None = None) -> str:
    lignes = ["", "BILAN DE LA COLLECTE" + (" (SIMULATION : rien n'a été enregistré)" if simulation else "")]
    lignes += [f"  Étape {n} · {t} : {etat} ({d} s)" for n, t, etat, d in bilan]
    try:
        from outils import import_osm
        lignes.append(import_osm.bilan())
    except Exception as e:
        lignes.append(f"  (bilan de la base indisponible : {type(e).__name__})")
    try:
        fichier = exporter_excel(noms or list(PAYS.values()), bilan, simulation)
        lignes.append(f"\nFICHIER EXCEL À ENVOYER : donnees/exports/{fichier.name}  (sur votre machine : donnees\\exports\\{fichier.name})")
    except Exception as e:
        lignes.append(f"\n(Excel final non écrit : {type(e).__name__} : {str(e)[:150]})")
    return "\n".join(lignes)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Collecte tout ce qui est possible sur les établissements du Maroc et d'Égypte, en une commande.")
    parser.add_argument("--simulation", action="store_true", help="ne rien écrire dans la base")
    parser.add_argument("--pays", nargs="+", choices=list(PAYS))
    parser.add_argument("--avec-claude", action="store_true", help="secours Claude (payant, plafonné) pour le complément")
    parser.add_argument("--limite-complement", type=int, help=f"établissements examinés par l'étape 5 (défaut : {CONFIG['completer_web']['limite_defaut']})")
    a = parser.parse_args()
    sim = a.simulation or CONFIG["agent"]["mode_simulation"]
    resultat: list = []
    try:
        resultat = lancer(sim, a.pays, a.avec_claude, a.limite_complement)
    except KeyboardInterrupt:
        print("\nArrêt demandé : ce qui est déjà fait est conservé.")
    from outils import affichage
    print(affichage.pour_terminal(texte_bilan(resultat, sim, [PAYS[c] for c in a.pays] if a.pays else None)))
