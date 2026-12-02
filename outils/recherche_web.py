"""
Recherche web (Claude + outil de recherche web), utilisée pour VÉRIFIER et DÉCOUVRIR des établissements.

  rechercher(question, consignes, schema) -> (réponse validée, adresses réellement trouvées par la recherche)
  sources_valides(sources, trouvees)      -> ne garde que les sources citées qui viennent vraiment de la recherche
  site_confirme(url, valeur, champ)       -> vérification GRATUITE : la page du site contient-elle cette valeur ?
  personnes_de_la_page(url)               -> personnes écrites sur une page déjà lue (extraites une seule fois)

Mémoire : une même question ou une même page n'est ni repayée ni relue pendant memoire.duree_jours.

Coût maîtrisé : plafond de recherches par lancement (config recherche_web.plafond_par_lancement), chaque appel
noté dans le journal des appels LLM (tâche « recherche_web », avec le nombre de recherches).
"""
from __future__ import annotations

import re
import threading
import time

import httpx
from bs4 import BeautifulSoup
from pydantic import BaseModel

from config import CONFIG, RACINE
from outils import llm, memoire
from outils.texte import normaliser_libelle

RW = CONFIG["recherche_web"]
_verrou = threading.Lock()
_compteur = {"recherches": 0}


class PlafondAtteint(Exception):
    """Le nombre maximal de recherches web de ce lancement est atteint."""


def recherches_faites() -> int:
    return _compteur["recherches"]


def recherches_restantes() -> int:
    return RW["plafond_par_lancement"] - _compteur["recherches"]


def _adresse(url: str) -> str:
    return re.sub(r"^https?://(www\.)?|[/#?]+$", "", (url or "").strip().lower())


def sources_valides(sources: list[str], trouvees: set[str]) -> list[str]:
    """Anti-invention : une source citée doit être une page réellement renvoyée par la recherche."""
    connues = {_adresse(u) for u in trouvees}
    return [s for s in sources if _adresse(s) in connues]


_PAYS_REFUSES: set[str] = set()                    # codes pays que l'outil de recherche refuse (ex. EG : mesuré le 14/11)


def _creer(client, outils: list[dict], **arguments):
    """Certains codes pays ne sont pas acceptés par l'outil de recherche web : on réessaie une fois sans pays imposé
    (le nom du pays reste dans la question) et on retient le refus pour les recherches suivantes."""
    try:
        return client.messages.create(tools=outils, **arguments)
    except Exception as erreur:
        pays = outils[0].get("user_location", {}).get("country")
        if pays and "not supported" in str(erreur).lower():
            _PAYS_REFUSES.add(pays)
            outils[0].pop("user_location", None)
            return client.messages.create(tools=outils, **arguments)
        raise


def rechercher(question: str, consignes: str, schema: type[BaseModel],
               pays: str | None = "defaut") -> tuple[BaseModel, set[str]]:
    """pays : \"defaut\" = pays du config (France) ; un code ISO (EG, TN...) ; \"\" = aucun pays imposé."""
    if "claude" not in llm.FOURNISSEURS:
        raise llm.EchecLLM("recherche web impossible : clé Claude absente du .env")
    if recherches_restantes() <= 0:
        raise PlafondAtteint(f"plafond de {RW['plafond_par_lancement']} recherches web atteint pour ce lancement")

    code = RW["pays"] if pays == "defaut" else pays
    cle = f"{schema.__name__}|{consignes}|{question}" + ("" if pays == "defaut" else f"|pays={code}")   # clés France inchangées
    garde = memoire.lire("recherches", cle)
    if garde:                                                  # déjà cherché récemment : gratuit
        return llm._controler(garde["texte"], schema, None), set(garde["pages"])

    client = llm.FOURNISSEURS["claude"].client
    outil = {"type": RW["outil"], "name": "web_search", "max_uses": min(RW["recherches_par_question"], recherches_restantes())}
    if code and code not in _PAYS_REFUSES:
        outil["user_location"] = {"type": "approximate", "country": code}
    outils = [outil]
    messages = [{"role": "user", "content": question}]
    debut = time.perf_counter()
    trouvees, textes, nb, tokens_entree, tokens_sortie, arrets = set(), [], 0, 0, 0, []
    donnees, raison, choix_outil = None, "", {"type": "auto"}
    for _ in range(RW["relances_max"] + 1):
        reponse = _creer(client, outils, model=RW["modele"], max_tokens=RW["max_tokens"], system=consignes,
                         messages=messages, tool_choice=choix_outil)
        usage_outils = getattr(reponse.usage, "server_tool_use", None)
        nb += getattr(usage_outils, "web_search_requests", 0) or 0
        tokens_entree += reponse.usage.input_tokens
        tokens_sortie += reponse.usage.output_tokens
        arrets.append(reponse.stop_reason)
        trouvees |= {r.url for bloc in reponse.content if bloc.type == "web_search_tool_result"
                     and isinstance(bloc.content, list) for r in bloc.content}
        textes.append("".join(bloc.text for bloc in reponse.content if bloc.type == "text"))
        messages.append({"role": "assistant", "content": reponse.content})
        if reponse.stop_reason == "pause_turn":           # l'API a mis la réponse en pause : on demande la suite
            continue
        try:
            donnees = llm._controler(textes[-1], schema, None)
            break
        except llm.QualiteInsuffisante as erreur:
            raison = f"qualité : {erreur}"
            # pas de JSON exploitable : on demande la réponse finale, sans nouvelle recherche
            messages.append({"role": "user", "content": "Donne maintenant UNIQUEMENT l'objet JSON demandé, "
                                                        "à partir des pages déjà consultées, sans nouvelle recherche."})
            choix_outil = {"type": "none"}                 # interdit toute nouvelle recherche (donc tout coût)
    with _verrou:
        _compteur["recherches"] += nb
    llm._journaliser(tache="recherche_web", fournisseur="claude", modele=RW["modele"], succes=donnees is not None,
                     raison="" if donnees is not None else raison or f"arrêts : {arrets}", recherches_web=nb,
                     arrets=arrets, tokens_entree=tokens_entree, tokens_sortie=tokens_sortie,
                     duree_s=round(time.perf_counter() - debut, 2))
    if donnees is None:
        raise llm.EchecLLM(raison or f"réponse incomplète (arrêts : {arrets})")
    texte = textes[-1]
    memoire.ecrire("recherches", cle, {"question": question, "texte": texte, "pages": sorted(trouvees)})
    return donnees, trouvees


def _url_valide(url) -> str | None:
    """Adresse utilisable, ou None (valeur vide, NaN de pandas, texte sans point...)."""
    if not isinstance(url, str) or "." not in url.strip():
        return None
    url = url.strip()
    return url if url.startswith("http") else f"https://{url}"


def lire_page(url: str) -> str:
    """Texte d'une page web, lu une seule fois (gardé en mémoire sur disque)."""
    url = _url_valide(url)
    if url is None:
        return ""
    garde = memoire.lire("pages", url)
    if garde is not None:
        return garde["texte"]
    try:
        page = httpx.get(url, timeout=RW["delai_site_s"], follow_redirects=True,
                         headers={"User-Agent": "Mozilla/5.0 (verification NetEthic)"})
        page.raise_for_status()
        texte = " ".join(BeautifulSoup(page.text, "html.parser").get_text(" ").split())
    except httpx.HTTPError:
        texte = ""
    memoire.ecrire("pages", url, {"url": url, "texte": texte[:CONFIG["memoire"]["longueur_page_max"]]})
    return texte


def _texte_site(url: str) -> tuple[set[str], str]:
    texte = lire_page(url)
    return set(normaliser_libelle(re.sub(r"[^\w\s]", " ", texte)).split()), re.sub(r"\D", "", texte)


def site_confirme(url: str | None, valeur: str, champ: str = "texte") -> bool:
    """Vérification gratuite : la page du site contient-elle cette valeur ?
    Téléphone : comparaison des 9 derniers chiffres (04 74 38 17 24 = 04.74.38.17.24 = +33474381724)."""
    if _url_valide(url) is None or not isinstance(valeur, str) or not valeur.strip():
        return False
    mots, chiffres = _texte_site(_url_valide(url))
    if champ in {"telephone", "telephone_fixe", "mobile"}:
        numero = re.sub(r"\D", "", valeur)[-9:]
        return len(numero) == 9 and numero in chiffres
    attendus = set(normaliser_libelle(re.sub(r"[^\w\s]", " ", valeur)).split())
    return bool(attendus) and attendus <= mots


class _Personne(BaseModel):
    civilite: str | None = None
    nom: str
    prenom: str | None = None
    fonction: str


class _Personnes(BaseModel):
    personnes: list[_Personne] = []


def personnes_de_la_page(url: str | None) -> list[dict]:
    """Personnes (nom, prénom, fonction) écrites sur une page déjà consultée. Extraction faite une seule fois
    (Kaisens d'abord) ; chaque nom doit être écrit sur la page (anti-invention)."""
    url = _url_valide(url)
    if url is None or not CONFIG["memoire"]["personnes_des_pages"]:
        return []
    texte = lire_page(url)
    garde = memoire.lire("pages", url) or {}
    if "personnes" in garde:
        return garde["personnes"]
    personnes = []
    if texte:
        consignes = (RACINE / "prompts" / "extraction_personnes.md").read_text(encoding="utf-8")
        extrait = texte[:CONFIG["import_fichier"]["taille_morceau_caracteres"]]
        try:
            reponse = llm.appeler_llm("extraction", [{"role": "user", "content": extrait}],
                                      systeme=consignes, schema=_Personnes)
            mots = set(normaliser_libelle(re.sub(r"[^\w\s]", " ", extrait)).split())
            personnes = [{**p.model_dump(), "source": url} for p in reponse.donnees.personnes
                         if set(normaliser_libelle(re.sub(r"[^\w\s]", " ", f"{p.prenom or ''} {p.nom}")).split()) <= mots]
        except llm.EchecLLM:
            return []                                     # pas gardé : on réessaiera la prochaine fois
    memoire.ecrire("pages", url, {**garde, "url": url, "texte": texte, "personnes": personnes})
    return personnes
