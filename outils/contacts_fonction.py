"""Adresses de FONCTION des établissements qui ont déjà des décideurs en base (vie-scolaire@, direction@, secretariat@...), sans IA et sans aucune dépense.

Relit l'accueil et jusqu'à 3 pages de contact de leur site officiel, y repère les adresses génériques ou de fonction (jamais une adresse nominative ni une messagerie grand public), les enregistre dans
`etablissements_complements` (avec la page où chacune a été lue) et rafraîchit le bloc « joignable » des personnes concernées.

    python -m outils.contacts_fonction                  SIMULATION : lit les sites, n'écrit rien
    python -m outils.contacts_fonction --ecrire         écrit (journal d'abord, annulable avec python -m outils.decideurs_mongo --annuler LOT --confirmer)
    python -m outils.contacts_fonction --limite 20      seulement 20 établissements (pour essayer)
    python -m outils.contacts_fonction --refaire        relit aussi ceux déjà lus

Un établissement lu n'est plus relu ; un site illisible est retenté, 3 essais au plus. Ne fait que LIRE la collection des établissements. Les sites sont lus poliment (robots.txt, une page à la fois par site)."""
from __future__ import annotations

import argparse
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from outils import affichage, contacts_site, decideurs, referentiel
from outils import decideurs_mongo as mongo

PAGES_MAX = 4                         # l'accueil + 3 pages de contact au plus
TENTATIVES_MAX = 3
PARALLELES = 3


def lire_site(etab: dict, telecharger=None, pause: float | None = None, pages_max: int = PAGES_MAX) -> dict:
    """Les adresses de fonction du site d'un établissement. Aucune IA."""
    telecharger = telecharger or contacts_site._telecharger
    pause = decideurs.PAUSE_S if pause is None else pause
    url = contacts_site._normaliser(etab.get("site_web", ""))
    r = {"uai": str(etab.get("uai") or etab["_id"]), "site": url, "pages_lues": 0, "emails_etab": [], "motif": ""}
    if not url:
        r["motif"] = "pas de site web connu"
        return r
    hote = decideurs._hote(url)
    accueil = telecharger(url)
    if accueil is None and any(m in contacts_site.ECHECS.get(url, "") for m in decideurs.PANNES_PASSAGERES):          # panne passagère : une seconde tentative, pas plus
        time.sleep(pause * 2)
        accueil = telecharger(url)
    if accueil is None:
        r["motif"] = "site illisible : " + contacts_site.ECHECS.get(url, "page introuvable")
        return r
    pages, deja = [(url, accueil)], {url}
    scores = decideurs._scores_liens(url, accueil, deja, hote)
    candidats = list(dict.fromkeys(list(contacts_site._liens_contact(url, accueil)) + decideurs._classer(scores)))
    for lien in candidats:
        if len(pages) >= pages_max:
            break
        if lien in deja:
            continue
        deja.add(lien)
        time.sleep(pause)
        html = telecharger(lien)
        if html is not None:
            pages.append((lien, html))
    r["pages_lues"] = len(pages)
    r["emails_etab"] = decideurs.emails_etablissement(pages, [], hote, etab.get("email") or "")
    return r


def _a_lire(existants: dict[str, dict[str, dict]], refaire: bool) -> list[str]:
    uais = sorted({d["uai"] for c in (mongo.DECIDEURS, mongo.A_VERIFIER) for d in existants[c].values()})
    if refaire:
        return uais
    sortie = []
    for u in uais:
        comp = existants[mongo.COMPLEMENTS].get(u) or {}
        if comp.get("emails_lus_le"):
            continue
        if int(comp.get("emails_tentatives", 0)) >= TENTATIVES_MAX:
            continue
        sortie.append(u)
    return sortie


def executer(col=None, base=None, limite: int | None = None, ecrire: bool = False, paralleles: int = PARALLELES, telecharger=None, pause: float | None = None,
             aujourdhui: str | None = None, dossier: Path | None = None, refaire: bool = False) -> dict:
    col = col if col is not None else referentiel.collection()
    base = base if base is not None else referentiel._base()
    aujourdhui = aujourdhui or datetime.now().strftime("%Y-%m-%d")
    existants = mongo._lire_base(base)
    uais = _a_lire(existants, refaire)
    reste = max(0, len(uais) - limite) if limite else 0
    uais = uais[:limite] if limite else uais
    etabs = {str(x["_id"]): x for x in col.find({"_id": {"$in": uais}}, {"nom": 1, "ville": 1, "departement": 1, "type": 1, "site_web": 1, "email": 1, "telephone": 1})} if uais else {}
    bilan = {"a_lire": len(uais), "reste": reste, "introuvables": sum(1 for u in uais if u not in etabs), "lus": 0, "illisibles": 0, "sans_site": 0, "avec_adresse": 0, "erreurs": 0, "adresses": 0,
             "nouvelles": 0, "par_fonction": Counter(), "canaux_ameliores": 0, "simulation": not ecrire, "lot": None}

    def lire(u: str) -> dict | None:
        try:
            return lire_site(etabs[u], telecharger, pause)
        except Exception:
            return None
    cibles = [u for u in uais if u in etabs]
    with ThreadPoolExecutor(max(1, paralleles)) as pool:
        lus = dict(zip(cibles, pool.map(lire, cibles)))
    ops: list[tuple[str, str, dict | None, dict | None]] = []
    nouveaux_emails: dict[str, list[dict]] = {}
    for u, r in lus.items():
        if r is None:
            bilan["erreurs"] += 1
            continue
        ancien = existants[mongo.COMPLEMENTS].get(u)
        e = etabs[u]
        comp = dict(ancien) if ancien else {"cle": u, "uai": u, "nom": e.get("nom", ""), "ville": e.get("ville", ""), "departement": str(e.get("departement", "")), "type": e.get("type", ""),
                                            "site": r["site"], "telephones": [], "emails": [], "reseaux": {}, "derniere_lecture": aujourdhui}
        lisible = r["pages_lues"] > 0
        bilan["lus"] += int(lisible)
        bilan["illisibles"] += int(r["motif"].startswith("site illisible"))
        bilan["sans_site"] += int(r["motif"] == "pas de site web connu")
        deja = {x["adresse"]: x for x in comp.get("emails") or []}
        for x in r["emails_etab"]:
            deja[x["adresse"]] = {"adresse": x["adresse"], "fonction": x["fonction"], "type": x["type"], "partagee": bool(x.get("partagee")) or deja.get(x["adresse"], {}).get("partagee", False),
                                  "source": x["source"], "date": x["date"], "nouveau": bool(x["nouveau"])}
        bilan["adresses"] += len(r["emails_etab"])
        bilan["avec_adresse"] += int(bool(r["emails_etab"]))
        bilan["nouvelles"] += sum(1 for x in r["emails_etab"] if x["nouveau"])
        bilan["par_fonction"].update(x["fonction"] for x in r["emails_etab"])
        comp["emails"] = list(deja.values())
        comp.pop("emails_motif", None)
        if lisible or r["motif"] == "pas de site web connu":                         # lu, ou rien à lire : inutile d'y revenir
            comp["emails_lus_le"] = aujourdhui
        else:
            comp["emails_tentatives"] = int((ancien or {}).get("emails_tentatives", 0)) + 1
            comp["emails_motif"] = r["motif"]
        if comp != ancien:
            ops.append((mongo.COMPLEMENTS, u, comp, ancien))
        nouveaux_emails[u] = comp["emails"]
    for collection in (mongo.DECIDEURS, mongo.A_VERIFIER):
        for doc in existants[collection].values():
            if doc["uai"] not in nouveaux_emails:
                continue
            e = etabs[doc["uai"]]
            nouveau = mongo.joignable(doc, {"email": e.get("email"), "telephone": e.get("telephone"), "site": e.get("site_web")}, nouveaux_emails[doc["uai"]])
            if nouveau != doc.get("joignable"):
                bilan["canaux_ameliores"] += int((doc.get("joignable") or {}).get("canal") != nouveau["canal"])
                ops.append((collection, doc["cle"], {**doc, "joignable": nouveau}, doc))
    if ecrire and ops:
        bilan["lot"] = mongo.appliquer(base, ops, dossier, sauvegarde_complete=False)
    return bilan


def texte(b: dict) -> str:
    lignes = ["ADRESSES DE FONCTION DES ÉTABLISSEMENTS" + (" – SIMULATION : rien n'a été écrit (ajoutez --ecrire)" if b["simulation"] else f" – ÉCRIT (lot {b['lot'] or 'aucun : rien à changer'})")
              + " · gratuit, sans IA · totaux seulement, aucun nom",
              f"  Établissements à lire : {b['a_lire']} (reste pour un prochain passage : {b['reste']}) · introuvables dans la base : {b['introuvables']}",
              f"  Sites lus : {b['lus']} · illisibles : {b['illisibles']} · sans site : {b['sans_site']} · erreurs : {b['erreurs']}",
              f"  Établissements avec au moins une adresse de fonction : {b['avec_adresse']} · adresses trouvées : {b['adresses']} (dont différentes de l'email déjà en base : {b['nouvelles']})"]
    if b["par_fonction"]:
        lignes.append("  Par fonction : " + " · ".join(f"{n} × {f}" for f, n in b["par_fonction"].most_common()))
    lignes.append(f"  Personnes dont le moyen de contact devient plus direct ou change : {b['canaux_ameliores']}")
    if b["lot"]:
        lignes.append(f"  Pour annuler : python -m outils.decideurs_mongo --annuler {b['lot']} --confirmer")
    return "\n".join(lignes)


def main() -> None:
    parser = argparse.ArgumentParser(description="Adresses de fonction des établissements qui ont des décideurs en base (gratuit, sans IA).")
    parser.add_argument("--ecrire", action="store_true", help="écrit dans la base (SIMULATION sans cette option)")
    parser.add_argument("--limite", type=int, default=None, help="nombre d'établissements lus (essai)")
    parser.add_argument("--refaire", action="store_true", help="relit aussi les établissements déjà lus")
    parser.add_argument("--paralleles", type=int, default=PARALLELES, help=f"sites lus en même temps (défaut {PARALLELES})")
    a = parser.parse_args()
    try:
        print(affichage.pour_terminal(texte(executer(limite=a.limite, ecrire=a.ecrire, paralleles=a.paralleles, refaire=a.refaire))))
    except ValueError as erreur:
        raise SystemExit(f"Refusé : {erreur}")


if __name__ == "__main__":
    main()
