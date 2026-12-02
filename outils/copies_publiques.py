"""Lecture de SECOURS par copies publiques (Common Crawl) des sites d'établissements que ce poste n'arrive pas à ouvrir (leur serveur coupe la connexion). GRATUIT : aucune IA payante, aucun service payant.

Principe : on essaie d'abord le site normalement. Si la PREMIÈRE page d'un site échoue, on lit à la place la copie publique de ses pages (Common Crawl), à condition qu'elle date de moins d'un an. Ensuite le
traitement est EXACTEMENT le même : l'IA propose, le code vérifie que le nom et la fonction sont écrits sur la page. Une personne trouvée ainsi est marquée « copie publique », avec la DATE DE LA COPIE comme date
de la page : on sait de quand date l'information.

    python -m outils.copies_publiques                       SIMULATION : lit des sites, n'écrit rien
    python -m outils.copies_publiques --ecrire              écrit dans MongoDB (journal d'abord, annulable avec python -m outils.decideurs_mongo --annuler LOT --confirmer)
    python -m outils.copies_publiques --limite 40 --ecrire  par lots de 40 (chaque lot est écrit à sa fin : une panne ne perd qu'un lot)

Cible : les sites illisibles de la campagne (fichier d'état donnees/a1b/etat_chauds.jsonl). Un établissement lu n'est plus relu ; un site sans copie est retenté 2 fois au plus ; un index Common Crawl en panne ne
compte pas comme un essai. L'IA est limitée aux fournisseurs GRATUITS (groq, kaisens). Ne fait que LIRE la collection des établissements. Les sites et les archives sont lus poliment, une page à la fois."""
from __future__ import annotations

import argparse
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import httpx

from outils import affichage, contacts_site, decideurs, decouverte_sites, diagnostic_acces, referentiel
from outils import decideurs_mongo as mongo

AGE_MAX_JOURS = 365                   # une copie plus ancienne n'est pas utilisée : l'information pourrait être périmée
CRAWLS = 3                            # collectes Common Crawl consultées, de la plus récente à la plus ancienne
PARALLELES = 3
TENTATIVES_MAX = 2
GRATUITS = ["groq", "kaisens"]


def _cle_url(url: str) -> str:
    """Une page, quelle que soit son écriture : sans schéma, sans « www », sans barre finale, sans paramètres."""
    p = urlparse(str(url).strip())
    return f"{p.netloc.lower().removeprefix('www.')}{p.path.rstrip('/')}"


def _iso(horodatage: str) -> str:
    return f"{horodatage[:4]}-{horodatage[4:6]}-{horodatage[6:8]}"


class Collectes:
    """La liste des collectes Common Crawl, demandée une seule fois pour tous les établissements."""

    def __init__(self, client, combien: int = CRAWLS):
        self.client, self.combien, self._liste, self._verrou = client, combien, None, threading.Lock()

    def liste(self) -> list[tuple[str, str]]:
        with self._verrou:
            if self._liste is None:
                self._liste = diagnostic_acces.crawls_recents(self.client, self.combien)
            return self._liste


class LecteurCopies:
    """Se comporte comme la fonction de téléchargement d'une page : le site d'abord, sa copie publique si le site est inaccessible."""

    def __init__(self, direct=None, client=None, collectes: Collectes | None = None, pause: float = 1.0, aujourdhui: datetime | None = None, attentes: tuple = diagnostic_acces.ATTENTES):
        self.direct = direct or contacts_site._telecharger
        self.client = client or httpx.Client(follow_redirects=True)
        self.collectes = collectes or Collectes(self.client)
        self.pause, self.attentes, self.aujourdhui = pause, attentes, aujourdhui or datetime.now()
        self.bloques: set[str] = set()
        self.vus: set[str] = set()
        self.captures: dict[str, dict[str, dict]] = {}
        self.dates: dict[str, str] = {}
        self.pannes = self.trop_anciennes = self.sans_copie = 0

    def __call__(self, url: str) -> str | None:
        hote = urlparse(url).netloc.lower().removeprefix("www.")          # « www.site.fr » et « site.fr » sont le même site
        if hote not in self.bloques:
            html = self.direct(url)
            if html is not None:
                self.vus.add(hote)
                return html
            if hote in self.vus:                     # le site répond : cette page-ci est simplement absente, pas de copie à chercher
                return None
            self.bloques.add(hote)                   # la première page échoue : le site nous est fermé, on passe aux copies pour toutes ses pages
        return self._copie(url, hote)

    def _captures(self, hote: str) -> dict[str, dict]:
        racine = hote.removeprefix("www.")
        if racine in self.captures:
            return self.captures[racine]
        par_page: dict[str, dict] = {}
        try:
            for h in dict.fromkeys([hote, racine, "www." + racine]):
                trouve = False
                for _, api in self.collectes.liste():
                    captures = diagnostic_acces.captures_hote(h, api, self.client, attentes=self.attentes)
                    time.sleep(self.pause)
                    for c in captures:
                        cle = _cle_url(c["url"])
                        if cle not in par_page or c["timestamp"] > par_page[cle]["timestamp"]:
                            par_page[cle] = c
                    trouve = trouve or bool(captures)
                if trouve:
                    break
        except decouverte_sites.DecouverteErreur:
            self.pannes += 1                         # l'index ne répond pas : ce n'est pas la preuve qu'il n'y a pas de copie
            return {}
        self.captures[racine] = par_page
        return par_page

    def _copie(self, url: str, hote: str) -> str | None:
        capture = self._captures(hote).get(_cle_url(url))
        if capture is None:
            self.sans_copie += 1
            return None
        if (self.aujourdhui - datetime.strptime(capture["timestamp"][:8], "%Y%m%d")).days > AGE_MAX_JOURS:
            self.trop_anciennes += 1
            return None
        try:
            html = decouverte_sites.lire_capture(capture, self.client)
        except Exception:
            html = None
        time.sleep(self.pause)
        if html:
            self.dates[url] = capture["timestamp"][:8]
        return html or None


def usine(client=None, direct=None, pause: float = 1.0, aujourdhui: datetime | None = None, attentes: tuple = diagnostic_acces.ATTENTES):
    """Fabrique un lecteur par établissement, tous partageant le même client et la même liste de collectes."""
    client = client or httpx.Client(follow_redirects=True)
    collectes = Collectes(client)
    return lambda: LecteurCopies(direct, client, collectes, pause, aujourdhui, attentes)


def traiter(etab: dict, extraire=None, pause: float | None = None, lecteur: LecteurCopies | None = None) -> dict:
    """Comme decideurs.traiter, avec la lecture de secours. Les personnes trouvées sur une copie sont marquées « copie publique », datées de la copie."""
    lecteur = lecteur or LecteurCopies()
    r = decideurs.traiter(etab, lecteur, extraire, pause)
    copies = lecteur.dates
    r["copie_publique"] = {"utilisee": bool(copies), "pages": len(copies), "date_capture": _iso(max(copies.values())) if copies else "", "pannes_index": lecteur.pannes,
                           "sans_copie": lecteur.sans_copie, "trop_anciennes": lecteur.trop_anciennes}
    if copies:
        r["lecture"] = "copie publique"
        for p in r["personnes"]:
            datees = [copies[u] for u in {*(p.get("sources") or []), p.get("source")} if u in copies]
            if datees:
                p["origine"] = "copie publique"
                p["date_source"] = p.get("date_source") or _iso(max(datees))
    return r


def _gratuit(texte: str, superieur: bool, fournisseurs=None) -> list[dict]:
    return decideurs.extraire_ia(texte, superieur, GRATUITS)


def executer(col=None, base=None, fichier_etat: Path | None = None, limite: int | None = None, ecrire: bool = False, paralleles: int = PARALLELES, client=None, direct=None, extraire=None,
             pause: float = 1.0, aujourdhui: str | None = None, dossier: Path | None = None, attentes: tuple = diagnostic_acces.ATTENTES) -> dict:
    fichier_etat = Path(fichier_etat) if fichier_etat else decideurs.ETAT
    if not fichier_etat.exists():
        raise ValueError(f"Fichier d'état introuvable : {fichier_etat} (il est écrit par python -m outils.decideurs --tous)")
    etat = decideurs.lire_etat(fichier_etat)
    col = col if col is not None else referentiel.collection()
    base = base if base is not None else referentiel._base()
    aujourdhui = aujourdhui or datetime.now().strftime("%Y-%m-%d")
    existants = mongo._lire_base(base)
    deja = existants[mongo.COMPLEMENTS]
    illisibles = sorted(u for u, r in etat.items() if diagnostic_acces.illisible(r))
    a_lire = [u for u in illisibles if not (deja.get(u) or {}).get("copies_lues_le") and int((deja.get(u) or {}).get("copies_tentatives", 0)) < TENTATIVES_MAX]
    reste = max(0, len(a_lire) - limite) if limite else 0
    cibles_uai = a_lire[:limite] if limite else a_lire
    etabs = {str(x["_id"]): x for x in col.find({"_id": {"$in": cibles_uai}}, {"nom": 1, "ville": 1, "departement": 1, "type": 1, "site_web": 1, "email": 1, "telephone": 1})} if cibles_uai else {}
    fabrique = usine(client, direct, pause, datetime.strptime(aujourdhui, "%Y-%m-%d"), attentes)
    extraire = extraire or _gratuit
    bilan = {"illisibles_campagne": len(illisibles), "a_lire": len(cibles_uai), "reste": reste, "introuvables": sum(1 for u in cibles_uai if u not in etabs), "lus_par_copie": 0, "lus_en_direct": 0,
             "toujours_illisibles": 0, "index_indisponible": 0, "pas_de_copie": 0, "copie_trop_ancienne": 0, "erreurs": 0, "pages_copiees": 0, "personnes": 0, "simulation": not ecrire, "lot": None}
    cibles = [u for u in cibles_uai if u in etabs]

    def lire(u: str) -> tuple[dict, LecteurCopies] | None:
        lecteur = fabrique()
        try:
            return traiter(etabs[u], extraire, None, lecteur), lecteur
        except Exception:
            return None
    with ThreadPoolExecutor(max(1, paralleles)) as pool:
        lus = dict(zip(cibles, pool.map(lire, cibles)))
    resultats, drapeaux = {}, {}
    for u, sortie in lus.items():
        if sortie is None:
            bilan["erreurs"] += 1
            continue
        r, lecteur = sortie
        lu = r["pages_lues"] > 0
        if lu:
            resultats[u] = r
            bilan["lus_par_copie" if r["copie_publique"]["utilisee"] else "lus_en_direct"] += 1
            bilan["pages_copiees"] += r["copie_publique"]["pages"]
            bilan["personnes"] += len(r["personnes"])
            drapeaux[u] = {"copies_lues_le": aujourdhui}
        else:
            bilan["toujours_illisibles"] += 1
            if lecteur.pannes:
                bilan["index_indisponible"] += 1                                      # pas un essai : on réessaiera
                continue
            bilan["copie_trop_ancienne" if lecteur.trop_anciennes else "pas_de_copie"] += 1
            drapeaux[u] = {"copies_tentatives": int((deja.get(u) or {}).get("copies_tentatives", 0)) + 1}
    contacts = {u: {"email": etabs[u].get("email"), "telephone": etabs[u].get("telephone"), "site": etabs[u].get("site_web")} for u in resultats}
    plan = mongo.planifier(resultats, existants, aujourdhui, aujourdhui, contacts) if resultats else {"ops": [], "stats": Counter(), "pourquoi": Counter()}
    comps = {op[1]: op[2] for op in plan["ops"] if op[0] == mongo.COMPLEMENTS}
    ops = [op for op in plan["ops"] if op[0] != mongo.COMPLEMENTS]
    for u, marque in drapeaux.items():
        ancien = deja.get(u)
        comp = dict(comps.get(u) or ancien or {"cle": u, "uai": u, "nom": etabs[u].get("nom", ""), "ville": etabs[u].get("ville", ""), "departement": str(etabs[u].get("departement", "")),
                                               "type": etabs[u].get("type", ""), "site": etabs[u].get("site_web", ""), "telephones": [], "emails": [], "reseaux": {}, "derniere_lecture": aujourdhui})
        comp.update(marque)
        if comp != ancien:
            ops.append((mongo.COMPLEMENTS, u, comp, ancien))
    bilan["stats"], bilan["pourquoi"] = plan["stats"], plan["pourquoi"]
    if ecrire and ops:
        bilan["lot"] = mongo.appliquer(base, ops, dossier, sauvegarde_complete=False)
    return bilan


def texte(b: dict) -> str:
    s = b["stats"]
    lignes = ["LECTURE DE SECOURS PAR COPIES PUBLIQUES" + (" – SIMULATION : rien n'a été écrit (ajoutez --ecrire)" if b["simulation"] else f" – ÉCRIT (lot {b['lot'] or 'aucun : rien à changer'})")
              + " · gratuit (IA gratuite seulement) · totaux seulement, aucun nom",
              f"  Sites illisibles de la campagne : {b['illisibles_campagne']} · à lire maintenant : {b['a_lire']} (reste pour un prochain passage : {b['reste']}) · introuvables dans la base : {b['introuvables']}",
              f"  Lus grâce à une copie publique : {b['lus_par_copie']} ({b['pages_copiees']} pages) · lus en direct (le site s'est ouvert) : {b['lus_en_direct']} · toujours illisibles : {b['toujours_illisibles']} · erreurs : {b['erreurs']}",
              f"  Sites toujours illisibles, pourquoi : pas de copie publique {b['pas_de_copie']} · copie trop ancienne (plus d'un an) {b['copie_trop_ancienne']} · index Common Crawl indisponible {b['index_indisponible']} (à réessayer)",
              f"  Personnes lues : {b['personnes']} · vérifiées nouvelles : {s['verifiees_nouvelles']} · devenues vérifiées (étaient « à vérifier ») : {s['sorties_de_a_verifier']} · restent à vérifier : {s['a_verifier_nouvelles']} · "
              f"vérifiées déjà connues : {s['verifiees_inchangees'] + s['verifiees_mises_a_jour']}"]
    if b["pourquoi"]:
        lignes.append("  À vérifier parce que : " + " · ".join(f"{n} × {m}" for m, n in b["pourquoi"].most_common()))
    if b["lot"]:
        lignes.append(f"  Pour annuler : python -m outils.decideurs_mongo --annuler {b['lot']} --confirmer")
    return "\n".join(lignes)


def main() -> None:
    parser = argparse.ArgumentParser(description="Lecture de secours, par copies publiques, des sites d'établissements inaccessibles (gratuit).")
    parser.add_argument("--ecrire", action="store_true", help="écrit dans MongoDB (SIMULATION sans cette option)")
    parser.add_argument("--limite", type=int, default=None, help="nombre d'établissements par lot")
    parser.add_argument("--paralleles", type=int, default=PARALLELES, help=f"sites lus en même temps (défaut {PARALLELES})")
    parser.add_argument("--fichier-etat", default=None, help="fichier d'état de la campagne (défaut : donnees/a1b/etat_chauds.jsonl)")
    a = parser.parse_args()
    try:
        print(affichage.pour_terminal(texte(executer(fichier_etat=a.fichier_etat, limite=a.limite, ecrire=a.ecrire, paralleles=a.paralleles))))
    except (ValueError, decouverte_sites.DecouverteErreur) as erreur:
        raise SystemExit(f"Refusé : {erreur}")


if __name__ == "__main__":
    main()
