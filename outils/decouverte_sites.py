"""
Découverte de sites d'établissements SANS visiter les sites eux-mêmes, avec deux sources publiques et gratuites :

  - crt.sh (journaux publics des certificats web) : les noms d'hôtes d'un suffixe comme « edu.eg » ou « ac.ma » -> les sites d'universités
    et d'instituts. Une requête par suffixe, une seconde de pause ; les sites qui n'utilisent que des certificats « joker » n'y apparaissent pas.
  - Common Crawl (archive publique du web, sans clé) : les pages ARCHIVÉES d'un domaine, donc sa page d'accueil et ses pages de contact, d'où
    on lit emails et téléphones avec les mêmes règles que le reste du projet (contacts_site.extraire_des_pages). La couverture est large mais
    échantillonnée : un site peut ne pas y être.

Les conditions d'utilisation de Common Crawl doivent être respectées (requêtes espacées, pas de rafale). Ne modifie jamais la base : utilisé
pour l'instant par tests/diag_decouverte.py.
"""
from __future__ import annotations

import gzip
import json
import re
import time
import zlib
from urllib.parse import unquote, urlparse

import httpx
import pandas as pd
from bs4 import BeautifulSoup

from outils import contacts_site, controles
from outils.referentiel import cle_un

ENTETES = {"User-Agent": "NetEthic-A1a/1.0 (Data For Ethic; education institutions research)"}          # un en-tête HTTP doit être en ASCII (pas d'accent)
CRTSH = "https://crt.sh/"
INDEX = "https://index.commoncrawl.org/collinfo.json"
DONNEES = "https://data.commoncrawl.org/"
REGIONS = {"eg": "EG", "ma": "MA"}
URL_HIPO = "https://raw.githubusercontent.com/Hipo/university-domains-list/master/world_universities_and_domains.json"
_PAGE_CONTACT = re.compile(r"contact|about|a-propos|apropos|qui-sommes|اتصل|تواصل|عن[-_ ]?نا|من[-_ ]?نحن", re.I)
_ACCUEILS = ("", "/", "/index.html", "/index.php", "/ar", "/ar/", "/en", "/en/", "/fr", "/fr/")


class DecouverteErreur(Exception):
    """Une source publique n'a pas répondu."""


# ------------------------------------------------------------------ crt.sh
def domaine_enregistre(hote: str, suffixe: str) -> str | None:
    """'mail.cu.edu.eg' avec le suffixe 'edu.eg' -> 'cu.edu.eg'. None si l'hôte n'est pas sous ce suffixe."""
    hote = hote.strip().lower().removeprefix("*.")
    if not hote.endswith("." + suffixe):
        return None
    etiquette = hote[:-len(suffixe) - 1].split(".")[-1]
    return f"{etiquette}.{suffixe}" if etiquette else None


def domaines_crtsh(suffixe: str, client, tentatives: int = 3, attente: float = 10) -> pd.DataFrame:
    """Domaines (un par établissement probable) vus dans les certificats actifs sous ce suffixe : domaine, nb_hotes, exemples."""
    erreur = "aucune réponse"
    for essai in range(tentatives):
        try:
            reponse = client.get(CRTSH, params={"q": f"%.{suffixe}", "output": "json", "exclude": "expired"}, headers=ENTETES, timeout=180)
            if reponse.status_code == 200:
                break
            erreur = f"code {reponse.status_code}"
        except httpx.HTTPError as e:
            erreur = f"{type(e).__name__} : {str(e)[:120]}"
        if essai < tentatives - 1:
            time.sleep(attente)
    else:
        raise DecouverteErreur(f"crt.sh n'a pas répondu pour {suffixe} ({erreur}). Réessayez dans quelques minutes : le service est gratuit et parfois surchargé.")
    try:
        lignes = reponse.json()
    except ValueError:
        raise DecouverteErreur(f"crt.sh a renvoyé une réponse illisible pour {suffixe}.")
    hotes: dict[str, set] = {}
    for ligne in lignes:
        for nom in str(ligne.get("name_value", "")).split("\n") + [str(ligne.get("common_name", ""))]:
            nom = nom.strip().lower().removeprefix("*.")
            if not nom or "@" in nom or " " in nom:
                continue
            domaine = domaine_enregistre(nom, suffixe)
            if domaine:
                hotes.setdefault(domaine, set()).add(nom)
    tableau = pd.DataFrame([{"domaine": d, "nb_hotes": len(h), "exemples": ", ".join(sorted(h)[:3])} for d, h in hotes.items()],
                           columns=["domaine", "nb_hotes", "exemples"])
    return tableau.sort_values(["nb_hotes", "domaine"], ascending=[False, True]).reset_index(drop=True)


# ------------------------------------------------------------------ Common Crawl
def dernier_crawl(client) -> tuple[str, str]:
    """(identifiant, adresse de l'index) de la collecte Common Crawl la plus récente."""
    reponse = client.get(INDEX, headers=ENTETES, timeout=60)
    if reponse.status_code != 200:
        raise DecouverteErreur(f"Common Crawl n'a pas répondu (code {reponse.status_code}).")
    plus_recente = reponse.json()[0]
    return plus_recente["id"], plus_recente["cdx-api"]


def captures(domaine: str, cdx_api: str, client, limite: int = 300) -> list[dict]:
    """Pages HTML archivées (code 200) du domaine et de ses sous-domaines : url, filename, offset, length, timestamp."""
    reponse = client.get(cdx_api, params={"url": domaine, "matchType": "domain", "output": "json", "limit": limite,
                                          "filter": ["status:200", "mime:text/html"], "fl": "url,filename,offset,length,timestamp"},
                         headers=ENTETES, timeout=120)
    if reponse.status_code == 404:
        return []
    if reponse.status_code != 200:
        raise DecouverteErreur(f"index Common Crawl : code {reponse.status_code}")
    resultat = []
    for ligne in reponse.text.splitlines():
        try:
            capture = json.loads(ligne)
        except ValueError:
            continue
        if isinstance(capture, dict) and "filename" in capture:             # une ligne « No Captures found » n'a pas de fichier
            resultat.append(capture)
    return resultat


def choisir_pages(caps: list[dict], maximum: int = 3) -> list[dict]:
    """La page d'accueil (la plus courte) puis les pages de contact ou « à propos », au plus `maximum` pages en tout."""
    uniques: dict[str, dict] = {}
    for c in caps:
        if c["url"] not in uniques or c["timestamp"] > uniques[c["url"]]["timestamp"]:
            uniques[c["url"]] = c
    accueils = [c for c in uniques.values() if urlparse(c["url"]).path in _ACCUEILS]
    accueil = min(accueils, key=lambda c: (len(urlparse(c["url"]).netloc), len(c["url"])), default=None)
    contacts = sorted((c for c in uniques.values() if _PAGE_CONTACT.search(unquote(c["url"])) and c is not accueil), key=lambda c: len(c["url"]))
    return ([accueil] if accueil else []) + contacts[:maximum - (1 if accueil else 0)]


def _dechunker(corps: bytes) -> bytes:
    sortie = bytearray()
    while corps:
        taille_hex, _, reste = corps.partition(b"\r\n")
        try:
            taille = int(taille_hex.split(b";")[0].strip() or b"0", 16)
        except ValueError:
            break
        if taille == 0:
            break
        sortie += reste[:taille]
        corps = reste[taille + 2:]
    return bytes(sortie)


def html_depuis_warc(octets: bytes) -> str | None:
    """Le HTML d'un enregistrement WARC (un seul bloc gzip, tel que renvoyé par Common Crawl). None si illisible (par exemple compression « br »)."""
    try:
        brut = gzip.decompress(octets)
    except (OSError, EOFError, zlib.error):
        return None
    _, _, reste = brut.partition(b"\r\n\r\n")                               # fin de l'en-tête WARC
    entete_http, _, corps = reste.partition(b"\r\n\r\n")                    # fin de l'en-tête HTTP
    entetes = {}
    for ligne in entete_http.decode("latin-1").split("\r\n")[1:]:
        cle, _, valeur = ligne.partition(":")
        entetes[cle.strip().lower()] = valeur.strip()
    if "chunked" in entetes.get("transfer-encoding", "").lower():
        corps = _dechunker(corps)
    codage = entetes.get("content-encoding", "").lower()
    try:
        if "gzip" in codage:
            corps = zlib.decompress(corps, 16 + zlib.MAX_WBITS)
        elif "deflate" in codage:
            corps = zlib.decompress(corps)
        elif codage and codage != "identity":
            return None
    except zlib.error:
        return None
    jeu = re.search(r"charset=([\w-]+)", entetes.get("content-type", ""), re.I)
    for codec in ([jeu.group(1)] if jeu else []) + ["utf-8", "cp1256", "latin-1"]:
        try:
            return corps.decode(codec)
        except (UnicodeDecodeError, LookupError):
            continue
    return None


def lire_capture(capture: dict, client) -> str | None:
    debut = int(capture["offset"])
    reponse = client.get(DONNEES + capture["filename"], headers={**ENTETES, "Range": f"bytes={debut}-{debut + int(capture['length']) - 1}"}, timeout=120)
    return html_depuis_warc(reponse.content) if reponse.status_code in (200, 206) else None


# ------------------------------------------------------------------ identité d'un site : nom, type, contacts
_ARABE = re.compile(r"[\u0600-\u06FF]")
_LATIN = re.compile(r"[A-Za-zÀ-ÿ]{3,}")
_FORT = re.compile(r"school|college|universit|acad[ée]m|institut|faculty|facult|[ée]cole|lyc[ée]e|campus|scolaire|higher|polytechni|ensa\b|encg\b|enset|ensam|مدرس|جامع|معهد|معاهد|كلي|أكاديمي|اكاديمي", re.I)
_MOTS_ENSEIGNEMENT = _FORT
_FAIBLE = re.compile(r"scien|technolog|medic|engineer|nursing|pharm|training|learning|educat|city of|arts\b|law\b|business|management|طب|علوم|هندس|تكنولوج|تمريض|صيدل|تدريب|تعليم|فنون|حقوق|إدارة|ادارة", re.I)
_PERSONNE = re.compile(r"\b(?:dr|prof|professor|chairman|mr|mrs|eng|ceo|founder|president|dean|director)\b\.?|\bms\.|د\.|أ\.د|م\.|المهندس|الدكتور|الأستاذ|الاستاذ", re.I)
_ORGANISME = re.compile(r"\bsociety\b|association|syndic|federation|fédération|\bunion\b|ministry|ministère|council|conseil|authority|\bfund\b|foundation|charity|\bbank\b|جمعية|نقابة|اتحاد|وزارة|مجلس|هيئة|الهيئة|صندوق|مؤسسة|المؤسسة|بنك", re.I)
_ERREUR = re.compile(r"access (?:restricted|denied)|maintenance|web ?site|site web|espace clients?|accès (?:restreint|refusé)", re.I)
_SLOGAN_FAIBLE = re.compile(r"\b(?:votre|vos|notre|nos|your|our|ensemble|avenir|future|glimpse|life at|façonn\w*|construis\w*|shaping|découvr\w*|discover|welcome|bienvenue|why|pourquoi|main)\b|كل ما|تعلم|تعلّم|تطور|تطوُر|ابدأ|اكتشف|مرحبا|نحن", re.I)
_SIGLE_COMPOSE = re.compile(r"(?:^|\s)#?[A-Z]{2,6}(?=\s|$)")
_GENERIQUE = re.compile(r"^(home|homepages?|home pages?|welcome|accueil|bienvenue|index|main( page)?|default|site officiel|official (web)?site|website|page d.accueil|"
                        r"login|log in|sign in|connexion|الرئيسية|الصفحة الرئيسية|الموقع الرسمي|الموقع الإلكتروني|البوابة الإلكترونية|مرحبا.*|"
                        r"account suspended|request rejected|forbidden|not found|just a moment.*|under construction|coming soon|default web site.*|"
                        r"welcome to nginx.*|apache2.*|test page.*|(www\.)?[\w.-]+\.(eg|ma|com|org|net))$", re.I)
_SERVICE = re.compile(r"webmail|se connecter|connexion|log ?in\b|sign in|e-?learning|moodle|plateforme|portail|portal|account suspended|request rejected|"
                      r"403|404|forbidden|index of|default web site|domain for sale|parked|coming soon|under construction|en construction|تسجيل الدخول", re.I)
_ANNONCE = re.compile(r"\bis now\b|\bhas moved\b|\bhas become\b|\bhas changed\b|est devenu|devient|nouveau nom|new name|نحن الآن", re.I)
_PREFIXE = re.compile(r"^(?:(?:البوابة الإلكترونية|البوابة الالكترونية|بوابة|الموقع الرسمي|الموقع الإلكتروني|الموقع الالكتروني|موقع)\s+(?:ل|لـ)?\s*|"
                      r"(?:official (?:web)?site of|website of|portal of|welcome to)\s+)", re.I)
_SLOGAN = re.compile(r"\b(best|your path|leading|the best|excellence in|welcome to|bienvenue|premier|meilleur)\b", re.I)
_MATERNELLE = re.compile(r"maternelle|nursery|kindergarten|cr[èe]che|pr[ée]scolaire|حضانة|روضة|رياض الأطفال", re.I)
_PRIMAIRE = re.compile(r"\bprimaire\b|\bprimary\b|ابتدائ", re.I)
_SECONDAIRE = re.compile(r"secondary|preparatory|middle school|high school|lyc[ée]e|coll[èe]ge|[ée]cole secondaire|igcse|\bib\b|baccalaur|إعدادي|ثانوي|k-?12|international school|language school", re.I)
_UNIVERSITE = re.compile(r"universit|جامعة", re.I)
_SUPERIEUR = re.compile(r"institut|institute|faculty|facult[ée]|[ée]cole sup[ée]rieure|[ée]cole nationale|[ée]cole d.ing[ée]nieur|[ée]cole de commerce|business school|higher|hautes? [ée]tudes|"
                        r"polytechni|ensa\b|encg\b|enset|ensam|\bfst\b|\bfsjes\b|academy of|college of|معهد|كلية|أكاديمية|اكاديمية|1[èe]re [ée]cole|\bhem\b|\best\b|\bisga\b", re.I)
_SCOLAIRE = re.compile(r"school|schools|lyc[ée]e|coll[èe]ge|college|groupe scolaire|\bgs\b|[ée]cole|مدرسة|مدارس", re.I)
_TYPES_LD = ("EducationalOrganization", "CollegeOrUniversity", "School", "HighSchool", "MiddleSchool", "ElementarySchool", "Preschool", "Organization", "LocalBusiness")
_MOTS_NEUTRES = {"edu", "ac", "ma", "eg", "com", "org", "net", "co", "gov", "www", "sch"}


def _aplatir(donnees):
    if isinstance(donnees, list):
        for element in donnees:
            yield from _aplatir(element)
    elif isinstance(donnees, dict):
        yield donnees
        yield from _aplatir(donnees.get("@graph", []))


def _json_ld(soupe) -> dict:
    """Le premier objet « organisation » des données structurées de la page (EducationalOrganization de préférence), ou {}."""
    trouves = []
    for balise in soupe.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            donnees = json.loads(balise.string or balise.get_text() or "")
        except ValueError:
            continue
        for objet in _aplatir(donnees):
            types = objet.get("@type")
            types = types if isinstance(types, list) else [types]
            rang = min((_TYPES_LD.index(x) for x in types if x in _TYPES_LD), default=None)
            if rang is not None:
                trouves.append((rang, objet))
    return min(trouves, key=lambda x: x[0])[1] if trouves else {}


def identite_html(pages: list[tuple[str, str]]) -> dict:
    """Ce que la page d'accueil dit de l'établissement : données structurées, nom du site, titre, premier titre de page."""
    identite = {"json_ld": {}, "og_site_name": "", "application_name": "", "titre": "", "h1": ""}
    for i, (_, html) in enumerate(pages):
        soupe = BeautifulSoup(html, "html.parser")
        if i == 0:
            meta = lambda **attrs: (soupe.find("meta", attrs=attrs) or {}).get("content", "").strip()
            identite.update({"og_site_name": meta(property="og:site_name"), "application_name": meta(name="application-name"),
                             "titre": soupe.title.get_text(" ", strip=True) if soupe.title else "",
                             "h1": (soupe.find("h1").get_text(" ", strip=True) if soupe.find("h1") else "")[:120]})
        if not identite["json_ld"]:
            identite["json_ld"] = _json_ld(soupe)
    return identite


def _morceaux(texte: str) -> list[str]:
    """Un titre -> ses parties : « Home - EUA ( Egyptian University in Alamein ) » donne EUA et Egyptian University in Alamein."""
    parties = []
    for segment in re.split(r"\s*(?:\|\||\||\s[-–—]\s|:|·|•)\s*", texte or ""):
        parties += [re.sub(r"\s*\b(?:official\s+)?web\s?site\s*$", "", _PREFIXE.sub("", p.strip(" -–—|:·•")), flags=re.I).strip(" -–—|:·•")        # « Mastery School Website » -> « Mastery School »
                    for p in re.split(r"[()]", segment)]
    return [p for p in parties if p]


def qualite_nom(texte: str) -> str:
    """« fort » (mot d'enseignement), « faible » (mot proche : sciences, médecine…), « organisme » (société, fondation, fonds), « personne » (titre de personne), « aucun »."""
    if _FORT.search(texte):
        return "fort"
    if _PERSONNE.search(texte):
        return "personne"
    if _ORGANISME.search(texte):
        return "organisme"
    return "faible" if _FAIBLE.search(texte) else "aucun"


def _lie_au_domaine(nom: str, domaine: str) -> bool:
    """Un nom de marque sans mot d'enseignement (« Alhorya », « Sacré-Cœur ») est crédible s'il correspond au domaine du site."""
    compact = re.sub(r"[^a-z0-9\u0600-\u06FF]", "", cle_un(nom))
    etiquette = _etiquette(domaine) if domaine else ""
    label = re.sub(r"[^a-z0-9]", "", etiquette)
    jetons = [j for j in re.split(r"[-_]", etiquette) if len(j) >= 4]
    return bool(compact) and ((len(label) >= 4 and (label in compact or compact in label)) or any(j in compact for j in jetons))


def verdict_nom(nom: str, nom_local: str = "", domaine: str = "", souple: bool = False) -> str:
    """
    'ok', 'organisme' (société, fondation, fonds : pas un établissement) ou 'inexploitable' (personne, slogan, page d'erreur, titre de navigation, mot seul).
    « souple » : pour le nom secondaire (la traduction arabe d'un nom latin déjà valable), qui n'a pas besoin d'un mot d'enseignement.
    """
    texte = re.sub(r"[\u064B-\u065F\u0670]", "", f"{nom} {nom_local}").strip()
    if not texte or _ERREUR.search(texte):
        return "inexploitable"
    qualite = qualite_nom(texte)
    if qualite == "fort":
        return "ok"
    if qualite == "personne" or _SLOGAN_FAIBLE.search(texte):
        return "inexploitable"
    if qualite == "organisme":
        return "organisme"
    if qualite == "faible" or souple:
        return "ok"
    return "ok" if (len(texte.split()) >= 2 and _SIGLE_COMPOSE.search(texte)) or _lie_au_domaine(texte, domaine) else "inexploitable"


def _note(texte: str) -> int:
    """Combien ce morceau ressemble à un NOM d'établissement."""
    if _GENERIQUE.match(texte.strip()) or _ANNONCE.search(texte) or not re.search(r"[A-Za-zÀ-ÿ\u0600-\u06FF]", texte):
        return -100
    note = 5 if _FORT.search(texte) else 0
    note += 2 if 6 <= len(texte) <= 70 else 0
    note -= 3 if _SLOGAN.search(texte) else 0
    note -= 5 if re.fullmatch(r"[A-Za-z0-9#&.\- ]{1,5}", texte) else 0                 # un sigle seul (« ERU », « EUA ») n'est pas un nom exploitable
    return note


def choisir_noms(identite: dict, domaine: str = "") -> tuple[str, str]:
    """(nom, nom_local) : le meilleur nom en lettres latines et le meilleur en arabe. Comme dans le reste d'A1a, « nom » est le latin s'il existe."""
    candidats = []
    ld = identite.get("json_ld") or {}
    for bonus, source in ((4, ld.get("name")), (3, identite.get("og_site_name")), (2, identite.get("application_name"))):
        candidats += [(m, bonus) for m in _morceaux(str(source))] if source else []
    candidats += [(m, 1 if i == 0 else 0) for i, m in enumerate(_morceaux(identite.get("titre", "")))]
    candidats += [(m, 0) for m in _morceaux(identite.get("h1", ""))]
    notes = [(n, m) for m, b in candidats if verdict_nom(m, "", domaine) != "inexploitable" and (n := _note(m) + b) > 0]
    latins = [(n, m) for n, m in notes if not _ARABE.search(m)]
    latin = max(latins, key=lambda x: x[0])[1] if latins else ""
    pool = [(n, m) for m, b in candidats if verdict_nom(m, "", domaine, souple=True) != "inexploitable" and (n := _note(m) + b) > 0] if latin else notes
    arabes = [(n, m) for n, m in pool if _ARABE.search(m) and not _LATIN.search(m)]
    arabe = max(arabes, key=lambda x: x[0])[1] if arabes else ""
    return (latin or arabe), (arabe if latin else "")


def classer(nom: str, nom_local: str, titre: str, suffixe: str) -> tuple[str, str]:
    """
    (type, origine du type). Types d'A1a : « universités », « écoles supérieures et instituts », « lycées et collèges ».
    « hors périmètre » = maternelle ou primaire seulement. Sans mot reconnu, le suffixe de l'adresse (edu.eg, ac.ma) donne l'enseignement supérieur.
    """
    texte = f"{nom} {nom_local} {titre}"
    if (_MATERNELLE.search(texte) or _PRIMAIRE.search(texte)) and not _SECONDAIRE.search(texte):
        return "hors périmètre", "nom"
    if _UNIVERSITE.search(nom + " " + nom_local):
        return "universités", "nom"
    if _SUPERIEUR.search(nom + " " + nom_local):
        return "écoles supérieures et instituts", "nom"
    if _SCOLAIRE.search(nom + " " + nom_local):
        return "lycées et collèges", "nom"
    return "écoles supérieures et instituts", "suffixe"


def _etiquette(domaine: str) -> str:
    parties = [p for p in domaine.lower().split(".") if p not in _MOTS_NEUTRES]
    return parties[-1] if parties else domaine.lower()


def meme_famille(domaine_mail: str, domaine_site: str) -> bool:
    """L'adresse email appartient-elle au même établissement que le site ? (samacollege.com et samacollege.edu.eg : oui ; une agence web : non)"""
    a, b = _etiquette(domaine_mail), _etiquette(domaine_site)
    if a == b:
        return True
    ja, jb = {x for x in re.split(r"[-_]", a) if len(x) >= 4}, {x for x in re.split(r"[-_]", b) if len(x) >= 4}
    return bool(ja & jb) or (len(a) >= 5 and len(b) >= 5 and (a in b or b in a))


def noms_hipo(client) -> dict[str, str]:
    """{domaine: nom} des universités d'Égypte et du Maroc d'après la liste ouverte Hipo (licence MIT) : sert à NOMMER un domaine dont le site ne donne pas de nom."""
    reponse = client.get(URL_HIPO, headers=ENTETES, timeout=120)
    if reponse.status_code != 200:
        raise DecouverteErreur(f"liste Hipo indisponible (code {reponse.status_code}) : les noms de secours ne sont pas utilisés ce mois-ci")
    try:
        universites = reponse.json()
    except ValueError:
        raise DecouverteErreur("liste Hipo illisible : les noms de secours ne sont pas utilisés ce mois-ci")
    return {d.lower(): u["name"] for u in universites if u.get("country") in ("Egypt", "Morocco") and u.get("name") for d in u.get("domains", [])}


def lire_site_vivant(domaine: str, region: str | None = None, strict_region: bool = False) -> dict:
    """
    Identité, emails professionnels et téléphones lus sur le site officiel d'un domaine (accueil et pages de contact, robots.txt respecté, mêmes
    règles que contacts=true d'A1a). Essaie « domaine » puis « www.domaine ».
    """
    resultat = {"domaine": domaine, "captures": 0, "pages": [], "titre": "", "emails": [], "telephones": [], "nominatives": 0, "personnels": 0,
                "telephones_etrangers": 0, "identite": {}, "hote": "", "echec": ""}
    for hote in (domaine, "www." + domaine):
        pages = contacts_site.pages_du_site("https://" + hote)
        if pages:
            break
    else:
        resultat["echec"] = contacts_site.ECHECS.get("https://" + domaine) or contacts_site.ECHECS.get("https://www." + domaine) or "raison inconnue"
        return resultat
    identite = identite_html(pages)
    resultat.update({"hote": hote, "identite": identite, "titre": identite["titre"][:120]})
    lu = contacts_site.extraire_des_pages(pages, domaine, region, strict_region)
    resultat.update({k: lu[k] for k in ("pages", "emails", "telephones", "nominatives", "personnels", "telephones_etrangers")})
    return resultat


def _contacts(fiche: dict, lu: dict, ld: dict, domaine: str, region: str | None) -> None:
    """Emails de la même famille que le site, premier téléphone du bon pays : écrits dans la fiche."""
    emails = list(lu["emails"])
    if isinstance(ld.get("email"), str) and contacts_site._nature(ld["email"].strip().lower(), domaine) == "retenu":
        emails.append(ld["email"].strip().lower())
    gardes = [e for e in dict.fromkeys(emails) if meme_famille(e.partition("@")[2], domaine) and not controles.controler_email(e, "https://" + domaine)[1]]
    telephones = list(lu["telephones"])
    if isinstance(ld.get("telephone"), str):
        for numero in contacts_site._telephones(ld["telephone"], region, []):
            if numero not in telephones:
                telephones.append(numero)
    fiche.update({"telephone": telephones[0] if telephones else "", "email": gardes[0] if gardes else "", "source_email": lu["pages"][0] if gardes and lu["pages"] else "",
                  "emails_ecartes": len(set(emails)) - len(gardes)})


def _depuis_secours(fiche: dict, nom: str, suffixe: str, lu: dict, domaine: str, region: str | None) -> dict:
    """Établissement nommé par la liste de secours (le site ne donne pas de nom, ou ne répond pas) : le site et ses contacts, s'ils ont été lus, sont gardés."""
    type_, _ = classer(nom, "", "", suffixe)
    if type_ == "hors périmètre":
        return {**fiche, "nom": nom, "statut": "hors_perimetre", "raison": "maternelle ou primaire"}
    lu_ok = bool(lu["pages"])
    fiche.update({"statut": "etablissement", "nom": nom, "type": type_, "type_origine": "nom", "site_web": "https://" + (lu["hote"] or domaine),
                  "source_nom": "liste Hipo", "sources": "crt.sh + site officiel + liste Hipo" if lu_ok else "crt.sh + liste Hipo"})
    if lu_ok:
        _contacts(fiche, lu, lu["identite"].get("json_ld") or {}, domaine, region)
    return fiche


def fiche_domaine(domaine: str, pays: str, region: str | None, suffixe: str = "", noms_secours: dict | None = None) -> dict:
    """
    Lit le site d'un domaine et rend une fiche complète avec un STATUT : « etablissement » (à enregistrer), « illisible », « non_etablissement » (page de
    connexion ou de service), « sans_nom » (aucun nom exploitable, par exemple un sigle seul), « hors_perimetre » (maternelle ou primaire).
    Si le site est illisible ou sans nom, la liste de secours (noms d'universités par domaine) peut nommer l'établissement.
    """
    fiche = {"domaine": domaine, "pays": pays, "statut": "", "raison": "", "nom": "", "nom_local": "", "type": "", "type_origine": "", "ville": "", "adresse": "",
             "telephone": "", "email": "", "site_web": "", "latitude": "", "longitude": "", "source_email": "", "titre": "", "emails_ecartes": 0, "telephones_etrangers": 0,
             "sources": "crt.sh + site officiel", "source_nom": "site officiel"}
    secours = (noms_secours or {}).get(domaine.lower(), "")
    lu = lire_site_vivant(domaine, region, strict_region=True)
    fiche["titre"], fiche["telephones_etrangers"] = lu["titre"], lu["telephones_etrangers"]
    if not lu["pages"]:
        if secours:
            return _depuis_secours(fiche, secours, suffixe, lu, domaine, region)
        return {**fiche, "statut": "illisible", "raison": f"site illisible : {lu['echec']}"}
    identite = lu["identite"]
    if _SERVICE.search(identite["titre"]):
        return {**fiche, "statut": "non_etablissement", "raison": "page de connexion, de service ou d'erreur"}
    nom, nom_local = choisir_noms(identite, domaine)
    if not nom:
        if secours:
            return _depuis_secours(fiche, secours, suffixe, lu, domaine, region)
        return {**fiche, "statut": "sans_nom", "raison": "aucun nom exploitable (sigle seul ou titre générique)"}
    if verdict_nom(nom, nom_local, domaine) == "organisme":
        return {**fiche, "nom": nom, "nom_local": nom_local, "statut": "non_etablissement", "raison": "organisme (société, fondation, fonds…), pas un établissement"}
    type_, origine = classer(nom, nom_local, identite["titre"], suffixe)
    if type_ == "hors périmètre":
        return {**fiche, "nom": nom, "nom_local": nom_local, "statut": "hors_perimetre", "raison": "maternelle ou primaire"}
    ld = identite.get("json_ld") or {}
    adresse = ld.get("address") if isinstance(ld.get("address"), dict) else {}
    geo = ld.get("geo") if isinstance(ld.get("geo"), dict) else {}
    fiche.update({"statut": "etablissement", "nom": nom, "nom_local": nom_local, "type": type_, "type_origine": origine,
                  "ville": str(adresse.get("addressLocality", "")).strip(), "adresse": str(adresse.get("streetAddress", "")).strip(),
                  "site_web": "https://" + lu["hote"], "latitude": geo.get("latitude", ""), "longitude": geo.get("longitude", "")})
    _contacts(fiche, lu, ld, domaine, region)
    return fiche


def contacts_archives(domaine: str, cdx_api: str, client, region: str | None = None, pause: float = 0.5) -> dict:
    """Titre, emails professionnels et téléphones lus dans les pages archivées d'un domaine."""
    resultat = {"domaine": domaine, "captures": 0, "pages": [], "titre": "", "emails": [], "telephones": [], "nominatives": 0, "personnels": 0}
    caps = captures(domaine, cdx_api, client)
    resultat["captures"] = len(caps)
    pages = []
    for capture in choisir_pages(caps):
        time.sleep(pause)
        html = lire_capture(capture, client)
        if html:
            pages.append((capture["url"], html))
    if not pages:
        return resultat
    titre = BeautifulSoup(pages[0][1], "html.parser").title
    resultat["titre"] = titre.get_text(" ", strip=True)[:120] if titre else ""
    lu = contacts_site.extraire_des_pages(pages, domaine, region)
    resultat.update({"pages": lu["pages"], "emails": lu["emails"], "telephones": lu["telephones"], "nominatives": lu["nominatives"], "personnels": lu["personnels"]})
    return resultat
