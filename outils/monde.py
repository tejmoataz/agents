"""
A1a dans le monde : liste des établissements d'un pays et/ou d'une ville.

  - France : lecture de la base officielle (gratuit, immédiat) ;
  - autre pays : recherche web par Claude (payante, plafonnée). Les coordonnées trouvées sont marquées
    « recherche web » : aucune source officielle n'est lue.
Rien n'est enregistré sauf demande explicite (enregistrer=True) ; un établissement étranger enregistré est
toujours HORS périmètre (la version 1 de NetEthic cible la France) : il n'est jamais prospecté automatiquement.
"""
from __future__ import annotations

import hashlib
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pandas as pd
from pydantic import BaseModel

from config import CONFIG, RACINE
from outils import contacts_site, controles, google_maps, llm, numeros, osm, recherche_web, referentiel
from outils.referentiel import CHAMPS, cle_un

M = CONFIG["monde"]
GM = CONFIG["google_maps"]
V1 = {cle_un(p) for p in M["pays_version_1"]}      # pays de la version 1 (France, Égypte, Maroc)
COLONNES_TOUTES = google_maps.COLONNES + ["osm_id", "licence", "nom_local"]      # toutes les colonnes possibles (Google, OpenStreetMap)
COLONNES_GOOGLE = google_maps.COLONNES          # COLONNES + place_id, coordonnées, source de l'email, date de suppression
COLONNES = ["uai", "pays", "ville", "type", "nom", "adresse", "telephone", "email", "site_web", "statut", "fiabilite", "source"]
PERSO = ("gmail.", "hotmail.", "yahoo.", "outlook.", "live.", "icloud.", "protonmail.")

_LISTE = [
    (("egypte", "egypt"), "Égypte", "EG"), (("tunisie", "tunisia"), "Tunisie", "TN"), (("maroc", "morocco"), "Maroc", "MA"),
    (("algerie", "algeria"), "Algérie", "DZ"), (("libye", "libya"), "Libye", "LY"), (("senegal",), "Sénégal", "SN"),
    (("cote d ivoire", "ivory coast"), "Côte d'Ivoire", "CI"), (("cameroun", "cameroon"), "Cameroun", "CM"),
    (("mali",), "Mali", "ML"), (("burkina faso",), "Burkina Faso", "BF"), (("madagascar",), "Madagascar", "MG"),
    (("liban", "lebanon"), "Liban", "LB"), (("jordanie", "jordan"), "Jordanie", "JO"),
    (("arabie saoudite", "saudi arabia"), "Arabie saoudite", "SA"),
    (("emirats arabes unis", "uae", "united arab emirates"), "Émirats arabes unis", "AE"), (("qatar",), "Qatar", "QA"),
    (("turquie", "turkey"), "Turquie", "TR"), (("belgique", "belgium"), "Belgique", "BE"),
    (("suisse", "switzerland"), "Suisse", "CH"), (("luxembourg",), "Luxembourg", "LU"), (("canada",), "Canada", "CA"),
    (("etats unis", "usa", "united states"), "États-Unis", "US"), (("royaume uni", "uk", "united kingdom"), "Royaume-Uni", "GB"),
    (("irlande", "ireland"), "Irlande", "IE"), (("espagne", "spain"), "Espagne", "ES"), (("portugal",), "Portugal", "PT"),
    (("italie", "italy"), "Italie", "IT"), (("allemagne", "germany"), "Allemagne", "DE"),
    (("pays bas", "netherlands"), "Pays-Bas", "NL"), (("grece", "greece"), "Grèce", "GR"),
]
PAYS = {cle_un(alias): (nom, code) for aliases, nom, code in _LISTE for alias in aliases}


class EtabMonde(BaseModel):
    nom: str
    ville: str | None = None
    type: str | None = None
    adresse: str | None = None
    telephone: str | None = None
    email: str | None = None
    site_web: str | None = None
    sources: list[str] = []


class ListeEtabMonde(BaseModel):
    etablissements: list[EtabMonde] = []


def est_france(pays: str) -> bool:
    cles = {cle_un(p) for p in CONFIG["a2"].get("etranger", {}).get("pays_france", [])} | {"france", "fr"}
    return cle_un(pays or "") in cles


def reconnaitre(pays: str) -> tuple[str, str | None]:
    """(nom affiché, code ISO) ; code None si le pays n'est pas dans la liste (la recherche reste possible)."""
    return PAYS.get(cle_un(pays or ""), ((pays or "").strip(), None))


def _email_pro(email: str | None) -> str:
    email = (email or "").strip()
    return "" if not email or any(p in email.lower() for p in PERSO) else email


# ---------------------------------------------------------------------------
# France : base officielle
# ---------------------------------------------------------------------------
def _depuis_la_base(villes: list[str] | None, types: list[str] | None, inclure_ecoles: bool) -> pd.DataFrame:
    filtre: dict = {"present_dans_sources": {"$ne": False}}
    if not inclure_ecoles:
        filtre["dans_perimetre"] = True
    if villes:
        filtre["$or"] = [{"cle_ville": {"$regex": f"^{re.escape(cle_un(v))}( |$)"}} for v in villes]
    if types:
        filtre["type"] = {"$regex": "|".join(re.escape(t) for t in types), "$options": "i"}
    lignes = []
    for d in referentiel.collection().find(filtre):
        lignes.append({"uai": d.get("uai", ""), "pays": "France", "ville": d.get("ville", ""), "type": d.get("type", ""),
                       "nom": d.get("nom", ""), "adresse": " ".join(x for x in [d.get("adresse", ""), d.get("code_postal", "")] if x),
                       "telephone": d.get("telephone", ""), "email": d.get("email", ""), "site_web": d.get("site_web", ""),
                       "statut": (d.get("classification") or {}).get("statut", "froid"),
                       "fiabilite": "officielle", "source": "annuaire officiel"})
    df = pd.DataFrame(lignes, columns=COLONNES)
    return df.sort_values(["type", "ville", "nom"]).reset_index(drop=True) if not df.empty else df


# ---------------------------------------------------------------------------
# Autres pays : recherche web
# ---------------------------------------------------------------------------
def _depuis_le_web(pays: str, villes: list[str], categories: list[str]) -> tuple[pd.DataFrame, str]:
    nom_pays, code = reconnaitre(pays)
    consignes = (RACINE / "prompts" / "monde.md").read_text(encoding="utf-8")
    recherche_web.RW["plafond_par_lancement"] = max(recherche_web.RW["plafond_par_lancement"], M["plafond_recherches"])
    prevues = len(villes) * len(categories)
    avertissements, lignes, vus = [], [], set()
    for ville in villes:
        for categorie in categories:
            try:
                reponse, trouvees = recherche_web.rechercher(f"Pays : {nom_pays}. Ville : {ville}. Catégorie : {categorie}.",
                                                             consignes, ListeEtabMonde, pays=code or "")
            except recherche_web.PlafondAtteint as erreur:
                avertissements.append(f"arrêt : {erreur}")
                break
            except llm.EchecLLM as erreur:
                avertissements.append(f"échec ({ville}, {categorie}) : {str(erreur)[:100]}")
                continue
            for e in reponse.etablissements:
                sources = recherche_web.sources_valides(e.sources, trouvees)
                cle = (cle_un(e.nom), cle_un(e.ville or ville))
                if not sources or cle in vus:                       # anti-invention : une source réellement trouvée
                    continue
                vus.add(cle)
                lignes.append({"uai": "", "pays": nom_pays, "ville": e.ville or ville, "type": e.type or categorie, "nom": e.nom,
                               "adresse": e.adresse or "", "telephone": e.telephone or "", "email": _email_pro(e.email),
                               "site_web": e.site_web or "", "statut": "", "fiabilite": "recherche web", "source": sources[0]})
        else:
            continue
        break
    df = pd.DataFrame(lignes, columns=COLONNES)
    if not df.empty:
        df = df.sort_values(["ville", "type", "nom"]).reset_index(drop=True)
    nb = recherche_web.recherches_faites()
    info = (f"Recherche web (non officielle) : {len(villes)} ville(s) × {len(categories)} catégories = {prevues} recherches prévues, "
            f"{nb} recherches utilisées au total (environ {nb * CONFIG['recherche_web']['prix_recherche_usd']:.2f} $ de recherches, "
            "plus les tokens). Source : recherche web, liste non exhaustive.")
    if avertissements:
        info += " Avertissements : " + " ; ".join(avertissements)
    return df, info


def _depuis_google(pays: str, villes: list[str], categories: list[str]) -> tuple[pd.DataFrame, str, list[str]]:
    """Google Maps (Places API) : (tableau, information, avertissements)."""
    nom_pays, code = reconnaitre(pays)
    avant, morceaux, fermes, primaires, avertissements = google_maps.requetes_faites(), [], 0, 0, []
    for ville in villes:
        df_ville, c = google_maps.chercher(nom_pays, code, ville, categories)
        morceaux.append(df_ville)
        fermes, primaires, avertissements = fermes + c["fermes"], primaires + c["primaires"], avertissements + c["avertissements"]
    df = pd.concat(morceaux, ignore_index=True).drop_duplicates("place_id") if morceaux else pd.DataFrame(columns=COLONNES_GOOGLE)
    if not df.empty:
        df = df.sort_values(["ville", "type", "nom"]).reset_index(drop=True)
    requetes = google_maps.requetes_faites() - avant
    info = (f"Google Maps (Places API) : {len(villes)} ville(s) × {len(categories)} catégories, {requetes} requête(s) Google "
            f"(environ {requetes * GM['prix_requete_usd']:.2f} $ ; 1 000 requêtes gratuites par mois). Source : Google Maps. "
            "Google ne donne pas l'email (contacts = true le cherche sur le site officiel). Contenu de travail : à supprimer "
            f"avant la date de la colonne a_supprimer_avant ({GM['jours_conservation']} jours, conditions de Google).")
    if fermes or primaires:
        info += f" Écartés : {fermes} fermé(s) définitivement, {primaires} école(s) primaire(s) (hors périmètre)."
    if avertissements:
        info += " Avertissements : " + " ; ".join(avertissements)
    return df, info, avertissements


def _depuis_osm(pays: str, villes: list[str], categories: list[str]) -> tuple[pd.DataFrame, str, list[str]]:
    """OpenStreetMap (gratuit, sans clé) : (tableau, information, avertissements)."""
    nom_pays, code = reconnaitre(pays)
    morceaux, primaires, avertissements, zones, fusionnes = [], 0, [], [], 0
    for ville in villes:
        df_ville, c = osm.chercher(nom_pays, code, ville, categories)
        morceaux.append(df_ville)
        primaires, avertissements, fusionnes = primaires + c["primaires"], avertissements + c["avertissements"], fusionnes + c.get("fusionnes", 0)
        if c.get("zone"):
            zones.append(f"{ville} → {c['zone']}")
    df = pd.concat(morceaux, ignore_index=True).drop_duplicates("osm_id") if morceaux else pd.DataFrame(columns=osm.COLONNES)
    if not df.empty:
        df = df.sort_values(["ville", "type", "nom"]).reset_index(drop=True)
    info = (f"OpenStreetMap (gratuit, sans clé) : {len(villes)} ville(s). Données © les contributeurs d'OpenStreetMap (licence ODbL, "
            "à citer). Liste souvent PARTIELLE : la couverture dépend des bénévoles, téléphone, site et email sont rarement renseignés "
            "(contacts = true complète l'email depuis le site officiel). Pour compléter : source = web (payant).")
    if zones:
        info += " Zone(s) reconnue(s) : " + " ; ".join(zones) + "."
    if fusionnes:
        info += f" {fusionnes} doublon(s) fusionné(s) (même établissement cartographié plusieurs fois, noms arabe et anglais regroupés)."
    if primaires:
        info += f" {primaires} école(s) primaire(s) ou maternelle(s) écartée(s) (hors périmètre)."
    if avertissements:
        info += " Avertissements : " + " ; ".join(avertissements)
    return df, info, avertissements


def _enrichir_contacts(df: pd.DataFrame, region: str | None) -> tuple[pd.DataFrame, str]:
    """Email professionnel et téléphone lus sur le site officiel de chaque établissement (règles RGPD : contacts_site.py)."""
    df = df.copy()
    for colonne in ("email", "source_email", "telephone"):
        if colonne not in df.columns:
            df[colonne] = ""
    avec_site = [i for i, site in df["site_web"].items() if isinstance(site, str) and site]

    def un(i):
        try:
            return i, contacts_site.contacts(df.at[i, "site_web"], region)
        except Exception:                                  # la lecture d'un site ne doit jamais arrêter toute la liste
            return i, None
    trouves = ecartees = 0
    with ThreadPoolExecutor(max_workers=GM["contacts"]["paralleles"]) as groupe:
        for i, r in groupe.map(un, avec_site):
            if not r:
                continue
            ecartees += r["nominatives"] + r["personnels"]
            if r["emails"]:
                df.at[i, "email"], df.at[i, "source_email"], trouves = r["emails"][0], r["source_email"], trouves + 1
            if not df.at[i, "telephone"] and r["telephones"]:
                df.at[i, "telephone"] = r["telephones"][0]
    return df, (f"Contacts lus sur les sites officiels : {trouves} email(s) professionnel(s) trouvé(s) sur {len(avec_site)} site(s) lu(s) ; "
                f"{len(df) - len(avec_site)} établissement(s) sans site web ; {ecartees} adresse(s) nominative(s) ou personnelle(s) NON "
                "retenue(s) (règle RGPD : contacts professionnels seulement).")


def contacts_un(nom: str, ville: str | None, pays: str) -> tuple[pd.DataFrame, str]:
    """Coordonnées d'UN établissement hors de France : Google Maps (1 requête) puis son site officiel pour l'email."""
    if est_france(pays):
        raise ValueError("France : les coordonnées sont dans la base officielle (outil verifier_etablissement).")
    if not google_maps.disponible():
        raise ValueError("Clé Google Maps absente : renseigner GOOGLE_MAPS_API_KEY dans le fichier .env (voir README).")
    nom_pays, code = reconnaitre(pays)
    try:
        ligne = google_maps.un_etablissement(nom, ville or "", nom_pays, code)
    except google_maps.GoogleMapsErreur as erreur:
        raise ValueError(str(erreur)) from None
    if not ligne:
        return pd.DataFrame(columns=COLONNES_GOOGLE), f"Aucun établissement trouvé sur Google Maps pour « {nom} »."
    df, info = _enrichir_contacts(pd.DataFrame([ligne], columns=COLONNES_GOOGLE), code)
    df, rejets = numeros.controler(df, code)
    df, rejets_contacts = controles.controler(df)
    return df, (f"Google Maps (1 requête, environ {GM['prix_requete_usd']:.2f} $) puis site officiel. {info} {numeros.resume(rejets)} "
                f"{controles.resume(rejets_contacts)}").rstrip()


def _repartition(df: pd.DataFrame) -> str:
    """Répartition par type et nombre de villes : l'agent peut la résumer sans ouvrir le fichier."""
    if df.empty:
        return ""
    par_type = ", ".join(f"{t or 'type inconnu'} {n}" for t, n in df["type"].value_counts().head(8).items())
    villes = df["ville"].nunique()
    return f" Répartition par type : {par_type}." + (f" {villes} villes ou arrondissements." if villes > 1 else "")


def lister(pays: str, ville: str | None = None, villes: list[str] | None = None, types: list[str] | None = None,
           inclure_ecoles: bool = False, source: str | None = None, avec_contacts: bool = False) -> tuple[pd.DataFrame, str]:
    """(tableau, texte d'information). France : base officielle ; ailleurs : Google Maps si la clé est configurée (source = auto),
    sinon recherche web. source = google | web | auto. avec_contacts = true : email et téléphone lus sur le site officiel."""
    toutes = [v for v in ([ville] if ville else []) + list(villes or []) if v]
    if est_france(pays):
        df = _depuis_la_base(toutes or None, types, inclure_ecoles)
        return df, "Base NetEthic (données officielles françaises)." + _repartition(df)
    if not toutes:
        raise ValueError("Pays hors de France : indiquer la ville (ou la liste des villes à couvrir, par exemple les 5 plus "
                         "grandes) : chaque ville coûte une recherche web par catégorie.")
    categories = types or M["categories"]
    source = (source or "auto").lower()
    if source not in ("auto", "google", "osm", "web"):
        raise ValueError("source : google, osm, web ou auto.")
    if source == "google" and not google_maps.disponible():
        raise ValueError("Clé Google Maps absente : renseigner GOOGLE_MAPS_API_KEY dans le fichier .env (voir README).")
    # auto : Google Maps si la clé est configurée, sinon OpenStreetMap (gratuit), sinon recherche web ; une source demandée n'a pas de repli
    chaine = [source] if source != "auto" else (["google"] if google_maps.disponible() else []) + ["osm", "web"]
    essais = []
    for nom in chaine:
        if nom == "google":
            df, info, avertissements = _depuis_google(pays, toutes, categories)
        elif nom == "osm":
            df, info, avertissements = _depuis_osm(pays, toutes, categories)
        else:
            (df, info), avertissements = _depuis_le_web(pays, toutes, categories), []
        if not df.empty or nom == chaine[-1]:
            break
        essais.append(f"{nom} ({avertissements[0][:100] if avertissements else 'aucun résultat'})")
    if essais:
        info = f"Sources essayées sans résultat : {' ; '.join(essais)}. {info}"
    if avec_contacts and not df.empty:
        df, info_contacts = _enrichir_contacts(df, reconnaitre(pays)[1])
        info += " " + info_contacts
    if not df.empty:
        df, rejets = numeros.controler(df, reconnaitre(pays)[1])             # faux numéros et numéros partagés retirés
        if rejets:
            info += " " + numeros.resume(rejets)
        df, rejets_contacts = controles.controler(df)                          # emails et sites web faux, personnels ou partagés retirés
        if rejets_contacts:
            info += " " + controles.resume(rejets_contacts)
    return df, info + _repartition(df)


# ---------------------------------------------------------------------------
# Enregistrement (sur demande) : toujours hors périmètre
# ---------------------------------------------------------------------------
def enregistrer(df: pd.DataFrame) -> dict:
    from outils import verification_etab
    col, ajoutes, connus = referentiel.collection(), 0, 0
    maintenant = datetime.now(timezone.utc).isoformat(timespec="seconds")
    refuses_google = 0
    for _, e in df[df["fiabilite"].ne("officielle")].iterrows():
        pid = e.get("place_id")
        pid = pid if isinstance(pid, str) else ""
        if pid and not GM["conserver_contenu"]:               # conditions de Google : seul le place_id est conservable
            refuses_google += 1
            continue
        oid = e.get("osm_id")
        oid = oid if isinstance(oid, str) else ""
        origine = "Google Maps (monde)" if pid else "OpenStreetMap (monde)" if oid else "recherche web (monde)"
        cle_nom, cle_ville = cle_un(e["nom"]), cle_un(e["ville"])
        identifiant = CONFIG["decouverte"]["prefixe_identifiant"] + hashlib.sha1(
            f"{cle_nom}|{cle_ville}|{cle_un(e['pays'])}".encode()).hexdigest()[:8].upper()
        if col.find_one({"_id": identifiant}, {"_id": 1}) or verification_etab._deja_connu(e["nom"], e["ville"]):
            connus += 1
            continue
        col.insert_one({"_id": identifiant, "uai": identifiant, **{c: "" for c in CHAMPS},
                        "nom": e["nom"], "ville": e["ville"], "pays": e["pays"], "type": e["type"], "adresse": e["adresse"], "google_place_id": pid, "osm_id": oid,
                        "licence": "ODbL © les contributeurs d'OpenStreetMap" if oid else "",
                        "telephone": e["telephone"], "email": e["email"], "site_web": e["site_web"],
                        "sources": origine, "dans_perimetre": False, "perimetre_v1": cle_un(e["pays"]) in V1, "present_dans_sources": True,
                        "cle_nom": cle_nom, "cle_ville": cle_ville, "origine": origine,
                        "verification": {"par": [e["source"]], "date": maintenant, "origine": origine},
                        "date_creation": maintenant, "date_mise_a_jour": maintenant})
        ajoutes += 1
    dans_v1, hors_v1 = sorted({p for p in df["pays"] if cle_un(p) in V1}), sorted({p for p in df["pays"] if cle_un(p) not in V1})
    morceaux = ([f"{', '.join(dans_v1)} : dans la version 1, enregistrés à part (séparés de la collecte France)"] if dans_v1 else []) + \
               ([f"{', '.join(hors_v1)} : hors version 1 ({', '.join(M['pays_version_1'])}), enregistrés à part"] if hors_v1 else [])
    resultat = {"ajoutes": ajoutes, "deja_connus": connus, "note": "enregistrés - " + " ; ".join(morceaux) if morceaux else "rien à enregistrer"}
    if refuses_google:
        resultat["refuses_google"] = (f"{refuses_google} établissement(s) trouvé(s) par Google Maps NON enregistré(s) : les conditions de Google "
                                      "ne permettent de conserver que le place_id et les coordonnées 30 jours. Activer "
                                      "google_maps.conserver_contenu dans config.yaml après validation juridique.")
    return resultat
