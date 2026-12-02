"""
Collecte REPRENABLE des informations des établissements OpenStreetMap du Maroc et d'Égypte (export HOT/HDX, ~6 000 lieux sans site connu) :
  1. site officiel et coordonnées par ROR puis Wikidata (résultat gardé seulement si le nom correspond à plus de 92 % et, pour Wikidata, que le lieu
     est à moins de 5 km quand les deux ont des coordonnées) ;
  2. si un site est trouvé : emails professionnels et téléphones (page d'accueil et pages contact, robots.txt respecté).

ARRÊT ET REPRISE : chaque lieu traité est écrit tout de suite dans un fichier d'état (une ligne par lieu). Ctrl+C, un fichier « STOP » dans le dossier
d'état, une coupure de courant ou un redémarrage ne perdent rien : relancer la même commande reprend là où on s'était arrêté.
AUTRE POSTE : copier le dossier donnees/collecte_osm (le fichier etat.jsonl) sur l'autre ordinateur, ou le mettre sur un dossier partagé et donner
--dossier ; la collecte y continue sans refaire ce qui est fait. Deux ordinateurs ne doivent pas écrire dans le même fichier en même temps
(copier le fichier de l'un à l'autre, ou utiliser --pays MA sur l'un et --pays EG sur l'autre puis fusionner avec --fusionner).

    python -m outils.collecte_osm                      -> reprend / lance la collecte (Maroc et Égypte)
    python -m outils.collecte_osm --pays MA            -> un seul pays
    python -m outils.collecte_osm --limite 50          -> au plus 50 lieux dans ce passage (premier essai)
    python -m outils.collecte_osm --export             -> écrit seulement l'Excel de ce qui est déjà collecté
    python -m outils.collecte_osm --etat                -> avancement
    python -m outils.collecte_osm --dossier D:\\partage\\collecte_osm
    python -m outils.collecte_osm --fusionner autre\\etat.jsonl
Ne modifie jamais la base. Licence des lieux : ODbL © les contributeurs d'OpenStreetMap.
"""
from __future__ import annotations

import argparse
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from math import cos, hypot, radians
from pathlib import Path
from urllib.parse import urlparse

import pandas as pd
from rapidfuzz import fuzz

from outils import contacts_site, hdx_osm
from outils import sources_ouvertes as so

RACINE = Path(__file__).resolve().parent.parent
DOSSIER = RACINE / "donnees" / "collecte_osm"
SEUIL_NOM = 92
LOT = 24                       # lieux soumis d'un coup : on peut s'arrêter entre deux lots
PARALLELE = 4


def _norm_nom(t: str) -> str:
    return hdx_osm.norm(t)


def _nom_proche(a: str, b: str) -> bool:
    a, b = _norm_nom(a), _norm_nom(b)
    return len(a.split()) >= 2 and fuzz.token_sort_ratio(a, b) >= SEUIL_NOM


def _km(lat1, lon1, lat2, lon2) -> float:
    return hypot((lat1 - lat2) * 111, (lon1 - lon2) * 111 * cos(radians(lat1)))


def traiter(lieu: dict) -> dict:
    """Un lieu OSM -> {osm_id, site_web, source_site, ror_id, wikidata, emails, telephones, ...}. Ne lève jamais d'exception."""
    res = {"osm_id": lieu["osm_id"], "site_web": None, "source_site": None, "ror_id": None, "wikidata": None, "emails": [], "telephones": [],
           "source_email": None, "date": datetime.now().isoformat(timespec="seconds")}
    code = "MA" if lieu["pays"] == "Maroc" else "EG"
    try:
        for nom in lieu["noms"][:2]:
            for o in so.ror(nom, code, 5):
                if o["site_web"] and _nom_proche(nom, o["nom"]):
                    res.update(site_web=o["site_web"], source_site="ROR", ror_id=o["ror_id"])
                    break
            if res["site_web"]:
                break
            langue = "ar" if any("\u0600" <= c <= "\u06ff" for c in nom) else "fr"
            for w in so.wikidata(nom, langue, 5):
                if not (w["site_web"] and w["nom"] and _nom_proche(nom, w["nom"])):
                    continue
                if None not in (w["latitude"], lieu["latitude"]) and _km(w["latitude"], w["longitude"], lieu["latitude"], lieu["longitude"]) > 5:
                    continue
                res.update(site_web=w["site_web"], source_site="Wikidata", wikidata=w["qid"])
                break
            if res["site_web"]:
                break
            time.sleep(0.2)
        if res["site_web"]:
            lu = contacts_site.contacts(res["site_web"], code)
            res.update(emails=lu["emails"], telephones=lu["telephones"], source_email=lu.get("source_email"))
    except Exception as e:
        res["erreur"] = str(e)[:100]
    return res


def _lieux(pays: list[str]) -> list[dict]:
    return [r for c in pays for r in hdx_osm.charger(c).to_dict("records")]


def _lire_etat(fichier: Path) -> dict:
    etat = {}
    if fichier.exists():
        for ligne in fichier.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(ligne)
                etat[d["osm_id"]] = d
            except (ValueError, KeyError):
                pass                                   # ligne coupée par un arrêt brutal : ignorée, le lieu sera refait
    return etat


def fusionner(dossier: Path, autre: Path) -> None:
    etat = _lire_etat(dossier / "etat.jsonl")
    nouveaux = {k: v for k, v in _lire_etat(autre).items() if k not in etat}
    with (dossier / "etat.jsonl").open("a", encoding="utf-8") as f:
        for v in nouveaux.values():
            f.write(json.dumps(v, ensure_ascii=False) + "\n")
    print(f"{len(nouveaux)} lieux ajoutés depuis {autre}")


def exporter(dossier: Path, pays: list[str]) -> Path:
    etat = _lire_etat(dossier / "etat.jsonl")
    lignes = []
    for l in _lieux(pays):
        e = etat.get(l["osm_id"])
        if e:
            lignes.append({"osm_id": l["osm_id"], "nom": l["nom"], "pays": l["pays"], "province": l["province"], "region": l["region"], "commune": l["commune"],
                           "adresse": l["adresse"], "latitude": l["latitude"], "longitude": l["longitude"], "site_web": e["site_web"],
                           "source_site": e["source_site"], "email": (e["emails"] or [None])[0], "telephone": (e["telephones"] or [None])[0],
                           "source_email": e["source_email"], "ror_id": e["ror_id"], "wikidata": e["wikidata"], "licence": hdx_osm.LICENCE})
    d = pd.DataFrame(lignes)
    sortie = dossier / f"collecte_osm_{datetime.now():%Y%m%d_%H%M}.xlsx"
    with pd.ExcelWriter(sortie) as w:
        d.to_excel(w, sheet_name="Tout", index=False)
        if len(d):
            d[d["site_web"].notna()].to_excel(w, sheet_name="Avec site", index=False)
    print(f"Export : {len(d)} lieux, {int(d['site_web'].notna().sum()) if len(d) else 0} avec site -> {sortie}")
    return sortie


def avancement(dossier: Path, pays: list[str]) -> None:
    ids = {l["osm_id"] for l in _lieux(pays)}
    etat = {k: v for k, v in _lire_etat(dossier / "etat.jsonl").items() if k in ids}          # seulement les pays demandés
    total = len(ids)
    sites = sum(1 for e in etat.values() if e["site_web"])
    print(f"{len(etat)}/{total} lieux traités ({len(etat) / max(total, 1):.0%}) · site trouvé : {sites} · "
          f"email : {sum(1 for e in etat.values() if e['emails'])} · téléphone : {sum(1 for e in etat.values() if e['telephones'])}")


def collecte(dossier: Path, pays: list[str], limite: int | None) -> None:
    dossier.mkdir(parents=True, exist_ok=True)
    fichier, stop = dossier / "etat.jsonl", dossier / "STOP"
    if stop.exists():
        stop.unlink()                                   # un STOP resté d'un arrêt précédent ne doit pas bloquer la reprise
    faits = _lire_etat(fichier)
    a_faire = [l for l in _lieux(pays) if l["osm_id"] not in faits]
    if limite:
        a_faire = a_faire[:limite]
    print(f"{len(faits)} déjà faits, {len(a_faire)} à traiter. Arrêt : Ctrl+C ou créer le fichier {stop}")
    n = 0
    try:
        with ThreadPoolExecutor(PARALLELE) as pool, fichier.open("a", encoding="utf-8") as f:
            for i in range(0, len(a_faire), LOT):
                if stop.exists():
                    print("Fichier STOP trouvé : arrêt propre.")
                    break
                for res in pool.map(traiter, a_faire[i:i + LOT]):
                    f.write(json.dumps(res, ensure_ascii=False) + "\n")
                    n += 1
                f.flush()
                print(f"  {n}/{len(a_faire)} traités", end="\r")
    except KeyboardInterrupt:
        print("\nArrêt demandé (Ctrl+C) : ce qui est traité est conservé.")
    print(f"\n{n} lieux traités dans ce passage.")
    avancement(dossier, pays)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Collecte reprenable des établissements OSM du Maroc et d'Égypte.")
    p.add_argument("--pays", nargs="+", choices=["MA", "EG"], default=["MA", "EG"])
    p.add_argument("--limite", type=int)
    p.add_argument("--dossier", type=Path, default=DOSSIER)
    p.add_argument("--export", action="store_true")
    p.add_argument("--etat", action="store_true")
    p.add_argument("--fusionner", type=Path)
    a = p.parse_args()
    if a.fusionner:
        fusionner(a.dossier, a.fusionner)
    elif a.etat:
        avancement(a.dossier, a.pays)
    elif a.export:
        exporter(a.dossier, a.pays)
    else:
        collecte(a.dossier, a.pays, a.limite)
        exporter(a.dossier, a.pays)
