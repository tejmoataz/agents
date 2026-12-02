"""
Listes OFFICIELLES d'établissements d'un pays étranger (Maroc en premier, les privés d'abord ; l'Égypte est préparée de la même façon).
Comme les sources de la France : tout est dans config.yaml (listes_officielles), la liste est lue, normalisée, puis fusionnée sans doublon
(outils/fusion_officielle.py).

    python -m outils.liste_officielle maroc --simulation            -> lit les listes actives, AFFICHE les colonnes et le nombre de lignes, n'écrit RIEN
    python -m outils.liste_officielle maroc --liste prives_2023     -> une seule liste
    python -m outils.liste_officielle maroc                         -> fusionne dans la base (priorité : liste officielle, site, OpenStreetMap, recherche web)

Le fichier est téléchargé si `url` est renseigné, sinon il doit être DÉPOSÉ dans donnees/sources/officielles sous le nom `fichier` de la configuration
(data.gov.ma refuse parfois les connexions venues de l'étranger : télécharger le fichier dans un navigateur, puis le déposer). XLSX, XLS ou CSV.
Colonnes reconnues par leur nom (français, anglais ou arabe, voir listes_officielles.colonnes) ; la ligne d'en-tête est cherchée automatiquement.
Les établissements préscolaires et primaires seuls sont écartés (hors périmètre NetEthic). L'adresse est écrite SANS code postal.
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

import httpx
import pandas as pd

from config import CONFIG, RACINE
from outils import controles, numeros
from outils.referentiel import cle_un

L = CONFIG["listes_officielles"]
_ARABE = re.compile(r"[؀-ۿ]")
_CODE_POSTAL = re.compile(r"(?<!\d)\d{5}(?!\d)")
_LIBELLE_CP = re.compile(r"(?:الرمز البريد[يى]|الكود البريد[يى]|postal code|post code|code postal|zip(?: code)?)\s*[:：]?", re.I)
_BP = re.compile(r"\b(?:B\.?\s?P\.?|boite postale|boîte postale)\s*:?\s*\d+\b", re.I)
_MOTIFS_NIVEAU = {
    "préscolaire": re.compile(r"pr[ée]scolaire|maternelle|cr[èe]che|kindergarten|nursery|روضة|تعليم أولي|الأولي|اولي", re.I),
    "primaire": re.compile(r"primaire|primary|elementary|ابتدائ", re.I),
    "collège": re.compile(r"coll[èe]ge|college|middle|إعداد|اعداد", re.I),
    "lycée": re.compile(r"lyc[ée]e|high school|secondaire|secondary|ثانو|تأهيل|تاهيل", re.I),
    "supérieur": re.compile(r"universit|facult|sup[ée]rieur|superieur|institut|grande [ée]cole|jami|جامع|كلية|معهد|تكوين|formation", re.I),
}


class ListeAbsente(Exception):
    """Le fichier de la liste n'est pas là et ne peut pas être téléchargé."""


def reglages(pays: str) -> dict:
    cle = cle_un(pays)
    for nom, r in L.items():
        if isinstance(r, dict) and "listes" in r and cle in (cle_un(nom), cle_un(r["pays"]), cle_un(r["code"])):
            return r
    raise ValueError(f"Pays inconnu : « {pays} ». Pays configurés : " + ", ".join(n for n, r in L.items() if isinstance(r, dict) and "listes" in r))


def chemin(nom_liste: dict) -> Path:
    return RACINE / L["dossier"] / nom_liste["fichier"]


def telecharger(liste: dict, telecharger_si_absent: bool = True) -> Path:
    """Chemin local de la liste. Télécharge si l'adresse est renseignée et que le fichier manque ; sinon explique où le déposer."""
    cible = chemin(liste)
    if cible.exists():
        return cible
    if telecharger_si_absent and liste.get("url"):
        cible.parent.mkdir(parents=True, exist_ok=True)
        r = httpx.get(liste["url"], timeout=120, follow_redirects=True, headers={"User-Agent": "NetEthic-prospection/1.0"})
        r.raise_for_status()
        cible.write_bytes(r.content)                                  # écrit seulement si le téléchargement a réussi
        return cible
    raise ListeAbsente(f"Fichier absent : déposez-le sous le nom « {liste['fichier']} » dans {L['dossier']}"
                       + ("" if liste.get("url") else " (aucune adresse de téléchargement n'est renseignée dans config.yaml)") + ".")


# ---------------------------------------------------------------------------
# Lecture : la ligne d'en-tête est cherchée, jamais supposée
# ---------------------------------------------------------------------------
def _synonymes() -> dict[str, set[str]]:
    return {champ: {cle_un(s) for s in noms} for champ, noms in L["colonnes"].items()}


def _score_entete(ligne: list) -> int:
    syn = _synonymes()
    cles = {cle_un(c) for c in ligne if isinstance(c, str)}
    return sum(1 for noms in syn.values() if cles & noms)


def lire(fichier: Path) -> pd.DataFrame:
    """Toutes les feuilles (ou le CSV) en un seul tableau, avec la meilleure ligne d'en-tête trouvée parmi les 15 premières."""
    if fichier.suffix.lower() in (".csv", ".txt"):
        feuilles = {"csv": pd.read_csv(fichier, header=None, dtype=str, sep=None, engine="python", encoding="utf-8-sig")}
    else:
        feuilles = pd.read_excel(fichier, sheet_name=None, header=None, dtype=str)
    morceaux = []
    for nom, brut in feuilles.items():
        brut = brut.dropna(how="all").reset_index(drop=True)
        if brut.empty:
            continue
        debut = max(range(min(15, len(brut))), key=lambda i: _score_entete(brut.iloc[i].tolist()))
        if _score_entete(brut.iloc[debut].tolist()) == 0:
            continue
        tableau = brut.iloc[debut + 1:].copy()
        tableau.columns = [str(c).strip() if isinstance(c, str) else f"colonne_{i}" for i, c in enumerate(brut.iloc[debut])]
        tableau["feuille"] = nom
        morceaux.append(tableau)
    if not morceaux:
        raise ValueError("Aucune ligne d'en-tête reconnue : les colonnes du fichier ne ressemblent à aucune colonne configurée (listes_officielles.colonnes).")
    return pd.concat(morceaux, ignore_index=True)


def associer_colonnes(brut: pd.DataFrame) -> dict[str, str]:
    """{champ : colonne du fichier}. Une colonne n'est utilisée que pour un seul champ."""
    syn, pris, trouvees = _synonymes(), set(), {}
    for champ, noms in syn.items():
        for colonne in brut.columns:
            if colonne not in pris and cle_un(colonne) in noms:
                trouvees[champ] = colonne
                pris.add(colonne)
                break
    return trouvees


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------
def _s(v) -> str:
    return "" if v is None or (isinstance(v, float) and v != v) else re.sub(r"\s+", " ", str(v)).strip()


def sans_code_postal(adresse: str) -> str:
    """Adresse sans code postal ni boîte postale (« 12 rue X, 20000 Casablanca » -> « 12 rue X, Casablanca »)."""
    a = _CODE_POSTAL.sub("", _BP.sub("", _LIBELLE_CP.sub("", adresse)))
    return re.sub(r"\s+,", ",", re.sub(r"[,;\s-]+$|^[,;\s-]+", "", re.sub(r"\s{2,}", " ", a))).strip()


def niveaux(texte: str) -> list[str]:
    return [n for n, motif in _MOTIFS_NIVEAU.items() if motif.search(texte)]


def type_etablissement(nivs: list[str], texte: str) -> str:
    if "supérieur" in nivs:
        return "universités" if re.search(r"universit|جامع", texte, re.I) else "écoles supérieures et instituts"
    return "lycées et collèges"


def normaliser(brut: pd.DataFrame, liste: dict, pays: dict) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """(établissements retenus, écartés avec raison, colonnes associées). Une ligne = un établissement."""
    col = associer_colonnes(brut)
    if "nom" not in col:
        raise ValueError("Aucune colonne de nom d'établissement reconnue. Colonnes du fichier : " + " | ".join(map(str, brut.columns)))
    region = pays["code"]
    retenus, ecartes = [], []
    for _, r in brut.iterrows():
        nom = _s(r.get(col["nom"]))
        if not nom:
            continue
        cycle = _s(r.get(col.get("cycle", ""), ""))
        nivs = niveaux(f"{cycle} {nom}")
        if nivs and set(nivs) <= {"préscolaire", "primaire"}:
            ecartes.append({"nom": nom, "raison": "préscolaire ou primaire seulement"})
            continue
        site, _ = controles.normaliser_site(_s(r.get(col.get("site_web", ""), ""))) if "site_web" in col else ("", "")
        tel, _ = numeros.normaliser(_s(r.get(col.get("telephone", ""), "")), region) if "telephone" in col else ("", "")
        mail = _s(r.get(col.get("email", ""), "")).lower() if "email" in col else ""
        retenus.append({
            "nom": nom if not _ARABE.search(nom) else "", "nom_local": nom if _ARABE.search(nom) else "",
            "type": type_etablissement(nivs, f"{cycle} {nom}"), "niveaux": nivs, "niveau_source": cycle, "secteur": liste.get("secteur", ""),
            "adresse": sans_code_postal(_s(r.get(col.get("adresse", ""), ""))), "ville": _s(r.get(col.get("ville", ""), "")),
            "province": _s(r.get(col.get("province", ""), "")), "region": _s(r.get(col.get("region", ""), "")),
            "telephone": tel or "", "email": mail if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", mail) else "", "site_web": site or "",
            "code_officiel": _s(r.get(col.get("code_officiel", ""), "")), "pays": pays["pays"], "liste": liste.get("_nom", "")})
    ret = pd.DataFrame(retenus)
    if len(ret):
        ret["nom"] = ret["nom"].where(ret["nom"] != "", ret["nom_local"])
        ret = ret.drop_duplicates(subset=["nom", "ville", "adresse"]).reset_index(drop=True)
    return ret, pd.DataFrame(ecartes, columns=["nom", "raison"]), col


def charger(pays: str, noms: list[str] | None = None, telecharger_si_absent: bool = True) -> list[dict]:
    """Pour chaque liste active : {nom, fichier, brut, retenus, ecartes, colonnes} ou {nom, erreur}."""
    p, sorties = reglages(pays), []
    for nom, liste in p["listes"].items():
        if (noms and nom not in noms) or (not noms and not liste.get("actif")):
            continue
        liste = {**liste, "_nom": nom}
        try:
            fichier = telecharger(liste, telecharger_si_absent)
            brut = lire(fichier)
            retenus, ecartes, col = normaliser(brut, liste, p)
            sorties.append({"nom": nom, "fichier": fichier, "brut": brut, "retenus": retenus, "ecartes": ecartes, "colonnes": col})
        except (ListeAbsente, ValueError, httpx.HTTPError, OSError) as e:
            sorties.append({"nom": nom, "erreur": str(e)[:300]})
    return sorties


def resume(sorties: list[dict]) -> str:
    """Texte de la simulation : colonnes du fichier, colonnes reconnues, nombre de lignes, exemples."""
    lignes = []
    for s in sorties:
        if "erreur" in s:
            lignes.append(f"LISTE {s['nom']} : INDISPONIBLE – {s['erreur']}")
            continue
        brut, col = s["brut"], s["colonnes"]
        lignes += [f"LISTE {s['nom']} ({Path(s['fichier']).name})",
                   f"  Colonnes du fichier ({len(brut.columns) - 1}) : " + " | ".join(c for c in brut.columns if c != "feuille"),
                   f"  Colonnes reconnues : " + " · ".join(f"{k} <- {v}" for k, v in col.items()),
                   f"  Non reconnues : " + (" | ".join(c for c in brut.columns if c not in col.values() and c != "feuille") or "aucune"),
                   f"  Lignes lues : {len(brut)} · retenues : {len(s['retenus'])} · écartées : {len(s['ecartes'])} (préscolaire ou primaire seulement)"]
        if len(s["retenus"]):
            lignes.append("  Exemples : " + " ; ".join(f"{r.nom} ({r.ville or '?'})" for r in s["retenus"].head(3).itertuples()))
            lignes.append("  Remplissage : " + " · ".join(f"{c} {int((s['retenus'][c].astype(str) != '').sum())}" for c in ("adresse", "ville", "province", "telephone", "email", "site_web")))
    return "\n".join(lignes) or "Aucune liste active."


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Importe les listes officielles d'un pays et les fusionne sans doublon.")
    parser.add_argument("pays", help="maroc ou egypte")
    parser.add_argument("--liste", nargs="+", help="une ou plusieurs listes de la configuration (même inactives)")
    parser.add_argument("--simulation", action="store_true", help="afficher les colonnes et le nombre de lignes, ne rien écrire")
    args = parser.parse_args()
    from outils import affichage
    sorties = charger(args.pays, args.liste)
    print(affichage.pour_terminal(resume(sorties)))
    if not args.simulation:
        from outils import fusion_officielle
        print(affichage.pour_terminal(fusion_officielle.texte(fusion_officielle.fusionner(sorties, reglages(args.pays), simulation=False))))
