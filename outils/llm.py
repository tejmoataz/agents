"""
Module de relais LLM.

appeler_llm(tache, messages, ...) essaie les fournisseurs dans l'ordre défini dans
config.yaml (tâche par tâche), et pour chacun :
  1. réessaie automatiquement après une coupure réseau ou un délai dépassé ;
  2. contrôle la qualité de la réponse (non vide, JSON conforme au schéma, règles métier) ;
  3. passe au fournisseur suivant en cas de panne, de limite atteinte ou de mauvaise qualité ;
  4. note chaque essai dans le journal (fournisseur, modèle, tokens, durée, succès).
"""
from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

import anthropic
import openai
import pandas as pd
from pydantic import BaseModel, ValidationError
from tenacity import Retrying, retry_if_exception_type, stop_after_attempt, wait_exponential

from config import CONFIG, RACINE, variable_env

# Erreurs passagères : on réessaie le même fournisseur.
ERREURS_RESEAU = (
    openai.APIConnectionError, openai.APITimeoutError, openai.InternalServerError,
    anthropic.APIConnectionError, anthropic.APITimeoutError, anthropic.InternalServerError,
)
# Toutes les erreurs des fournisseurs (limite atteinte, clé refusée, panne...) : on passe au suivant.
ERREURS_FOURNISSEUR = (openai.OpenAIError, anthropic.AnthropicError)

# Signature d'un validateur métier : reçoit (texte, données validées), renvoie None si OK,
# sinon une phrase qui explique le problème.
Validateur = Callable[[str, Any], "str | None"]


class EchecLLM(Exception):
    """Aucun fournisseur n'a donné une réponse valide."""


class QualiteInsuffisante(Exception):
    """La réponse est arrivée mais ne passe pas le contrôle qualité."""


@dataclass
class Fournisseur:
    nom: str
    type: str
    modele: str
    client: Any


@dataclass
class ReponseLLM:
    texte: str
    donnees: Any          # objet validé par le schéma, ou None
    fournisseur: str
    modele: str
    tokens_entree: int
    tokens_sortie: int


# ---------------------------------------------------------------------------
# Création des fournisseurs (ceux sans clé dans .env sont ignorés)
# ---------------------------------------------------------------------------
def _creer_fournisseur(nom: str, reglages: dict) -> Fournisseur | None:
    cle = variable_env(reglages["cle_env"])
    if not cle:
        return None
    modele = variable_env(reglages["modele_env"]) if "modele_env" in reglages else reglages["modele"]
    requete, connexion = CONFIG["relais"]["delai_requete_s"], CONFIG["relais"]["delai_connexion_s"]

    # Chaque SDK a son propre objet de délai (le SDK Claude 2.x refuse celui de httpx)
    if reglages["type"] == "openai_compatible":
        url = variable_env(reglages["url_env"]) if "url_env" in reglages else reglages["url"]
        client = openai.OpenAI(base_url=url, api_key=cle, max_retries=0,
                               timeout=openai.Timeout(requete, connect=connexion))
    elif reglages["type"] == "anthropic":
        client = anthropic.Anthropic(api_key=cle, max_retries=0, timeout=anthropic.Timeout(requete, connect=connexion))
    else:
        raise ValueError(f"config.yaml : type de fournisseur inconnu '{reglages['type']}' pour '{nom}'")
    return Fournisseur(nom, reglages["type"], modele, client)


FOURNISSEURS: dict[str, Fournisseur] = {
    nom: fournisseur
    for nom, reglages in CONFIG["fournisseurs"].items()
    if (fournisseur := _creer_fournisseur(nom, reglages)) is not None
}


# ---------------------------------------------------------------------------
# Coupe-circuit : un fournisseur injoignable est mis hors service quelques minutes
# ---------------------------------------------------------------------------
ERREURS_CONNEXION = (openai.APIConnectionError, openai.APITimeoutError,
                     anthropic.APIConnectionError, anthropic.APITimeoutError)
_verrou = threading.Lock()
_echecs: dict[str, int] = {}
_hors_service_jusqua: dict[str, float] = {}


_depense = {"claude": 0.0}


def depense_claude() -> float:
    """Dépense Claude (en $) de ce lancement pour les appels faits par le relais."""
    return round(_depense["claude"], 4)


def _compter(f: "Fournisseur", tokens_entree: int, tokens_sortie: int) -> None:
    prix = CONFIG["relais"]["prix_par_million_usd"].get(f.modele)
    if f.type == "anthropic" and prix:
        with _verrou:
            _depense["claude"] += (tokens_entree * prix["entree"] + tokens_sortie * prix["sortie"]) / 1_000_000


def budget_atteint(f: "Fournisseur") -> bool:
    return f.type == "anthropic" and _depense["claude"] >= CONFIG["relais"]["budget_claude_usd"]


def hors_service(nom: str) -> bool:
    return time.monotonic() < _hors_service_jusqua.get(nom, 0.0)


def _noter_connexion(nom: str, reussie: bool) -> None:
    reglages = CONFIG["relais"]
    with _verrou:
        if reussie:
            _echecs[nom] = 0
            return
        _echecs[nom] = _echecs.get(nom, 0) + 1
        if _echecs[nom] >= reglages["coupure_apres_echecs"]:
            _hors_service_jusqua[nom] = time.monotonic() + reglages["duree_coupure_s"]
            _echecs[nom] = 0


# ---------------------------------------------------------------------------
# Appel d'un fournisseur
# ---------------------------------------------------------------------------
def _appel_brut(f: Fournisseur, systeme: str | None, messages: list[dict],
                temperature: float, max_tokens: int) -> tuple[str, int, int, bool]:
    """Un seul appel. Renvoie (texte, tokens_entree, tokens_sortie, coupée par la limite de tokens)."""
    if f.type == "anthropic":
        # Le SDK Claude 2.x n'accepte plus 'temperature' : on ne l'envoie qu'aux fournisseurs compatibles OpenAI.
        options = {"system": systeme} if systeme else {}
        reponse = f.client.messages.create(model=f.modele, max_tokens=max_tokens,
                                           messages=messages, **options)
        texte = "".join(bloc.text for bloc in reponse.content if bloc.type == "text")
        return texte, reponse.usage.input_tokens, reponse.usage.output_tokens, reponse.stop_reason == "max_tokens"

    complets = ([{"role": "system", "content": systeme}] if systeme else []) + messages
    reponse = f.client.chat.completions.create(model=f.modele, messages=complets,
                                               temperature=temperature, max_tokens=max_tokens)
    usage = reponse.usage
    texte = reponse.choices[0].message.content or ""
    coupee = reponse.choices[0].finish_reason == "length"
    return texte, (usage.prompt_tokens if usage else 0), (usage.completion_tokens if usage else 0), coupee


def _appel_avec_reprises(f: Fournisseur, **arguments) -> tuple[str, int, int, bool]:
    reglages = CONFIG["relais"]
    for essai in Retrying(
        stop=stop_after_attempt(reglages["tentatives_reseau"]),
        wait=wait_exponential(multiplier=reglages["attente_initiale_s"], max=reglages["attente_max_s"]),
        retry=retry_if_exception_type(ERREURS_RESEAU),
        reraise=True,
    ):
        with essai:
            return _appel_brut(f, **arguments)


# ---------------------------------------------------------------------------
# Contrôle qualité
# ---------------------------------------------------------------------------
def _extraire_json(texte: str) -> Any:
    """Récupère l'objet JSON même s'il est entouré de ```json ... ``` ou de texte."""
    nettoye = re.sub(r"```(?:json)?", "", texte).strip()
    debut, fin = nettoye.find("{"), nettoye.rfind("}")
    if debut == -1 or fin <= debut:
        raise QualiteInsuffisante("aucun objet JSON dans la réponse")
    try:
        return json.loads(nettoye[debut:fin + 1])
    except json.JSONDecodeError as erreur:
        raise QualiteInsuffisante(f"JSON invalide ({erreur.msg})") from erreur


def _controler(texte: str, schema: type[BaseModel] | None, validateur: Validateur | None) -> Any:
    if len(texte.strip()) < CONFIG["qualite"]["longueur_min_caracteres"]:
        raise QualiteInsuffisante("réponse vide ou trop courte")
    donnees = None
    if schema is not None:
        try:
            donnees = schema.model_validate(_extraire_json(texte))
        except ValidationError as erreur:
            champs = sorted({".".join(map(str, e["loc"])) for e in erreur.errors()})
            raise QualiteInsuffisante(f"format incorrect, champs : {champs}") from erreur
    if validateur is not None:
        probleme = validateur(texte, donnees)
        if probleme:
            raise QualiteInsuffisante(probleme)
    return donnees


# ---------------------------------------------------------------------------
# Journal
# ---------------------------------------------------------------------------
def _fichier_journal():
    dossier = RACINE / CONFIG["journal"]["dossier"]
    dossier.mkdir(exist_ok=True)
    return dossier / CONFIG["journal"]["fichier_llm"]


def _journaliser(**entree) -> None:
    entree["horodatage"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _fichier_journal().open("a", encoding="utf-8") as fichier:
        fichier.write(json.dumps(entree, ensure_ascii=False) + "\n")


def resume_consommation() -> pd.DataFrame:
    """Appels, réussites et tokens par fournisseur, à partir du journal."""
    fichier = _fichier_journal()
    if not fichier.exists() or fichier.stat().st_size == 0:
        return pd.DataFrame()
    journal = pd.read_json(fichier, lines=True)
    if "recherches_web" not in journal:
        journal["recherches_web"] = 0
    return (journal.groupby(["fournisseur", "modele"])
            .agg(appels=("succes", "size"), reussis=("succes", "sum"),
                 tokens_entree=("tokens_entree", "sum"), tokens_sortie=("tokens_sortie", "sum"),
                 recherches_web=("recherches_web", "sum"), duree_moyenne_s=("duree_s", "mean"))
            .round(2))


# ---------------------------------------------------------------------------
# Point d'entrée
# ---------------------------------------------------------------------------
def appeler_llm(tache: str, messages: list[dict], systeme: str | None = None,
                schema: type[BaseModel] | None = None, validateur: Validateur | None = None,
                fournisseurs: list[str] | None = None) -> ReponseLLM:
    """
    tache        : nom d'une tâche de config.yaml (classement, extraction, redaction...)
    messages     : [{"role": "user", "content": "..."}, ...]
    systeme      : consignes générales (facultatif)
    schema       : modèle pydantic que la réponse JSON doit respecter (facultatif)
    validateur   : règle métier supplémentaire (facultatif)
    fournisseurs : pour forcer un ordre précis (facultatif, sinon celui de config.yaml)
    """
    reglages = CONFIG["taches"][tache]
    ordre = fournisseurs or reglages["fournisseurs"]
    disponibles = [FOURNISSEURS[nom] for nom in ordre if nom in FOURNISSEURS]
    if not disponibles:
        raise EchecLLM(f"aucun fournisseur disponible pour '{tache}' (clés manquantes dans .env ?)")

    raisons: dict[str, str] = {}
    for f in disponibles:
        if hors_service(f.nom):                       # injoignable récemment : on passe directement au suivant
            raisons[f.nom] = "hors service (coupe-circuit)"
            continue
        if budget_atteint(f):                         # plafond de dépense Claude atteint pour ce lancement
            raisons[f.nom] = f"budget Claude atteint ({CONFIG['relais']['budget_claude_usd']} $ par lancement)"
            continue
        debut = time.perf_counter()
        tokens_entree = tokens_sortie = 0
        texte = ""
        try:
            texte, tokens_entree, tokens_sortie, coupee = _appel_avec_reprises(
                f, systeme=systeme, messages=messages,
                temperature=reglages["temperature"], max_tokens=reglages["max_tokens"])
            _compter(f, tokens_entree, tokens_sortie)
            if coupee:
                raise QualiteInsuffisante(f"réponse coupée (limite de {reglages['max_tokens']} tokens atteinte)")
            donnees = _controler(texte, schema, validateur)
        except QualiteInsuffisante as erreur:
            raisons[f.nom] = f"qualité : {erreur}"
        except ERREURS_FOURNISSEUR as erreur:
            raisons[f.nom] = f"{type(erreur).__name__} : {erreur}"
            if isinstance(erreur, ERREURS_CONNEXION):
                _noter_connexion(f.nom, reussie=False)
        else:
            _noter_connexion(f.nom, reussie=True)
            _journaliser(tache=tache, fournisseur=f.nom, modele=f.modele, succes=True, raison="",
                         tokens_entree=tokens_entree, tokens_sortie=tokens_sortie,
                         duree_s=round(time.perf_counter() - debut, 2))
            return ReponseLLM(texte, donnees, f.nom, f.modele, tokens_entree, tokens_sortie)

        _journaliser(tache=tache, fournisseur=f.nom, modele=f.modele, succes=False, raison=raisons[f.nom],
                     extrait_reponse=texte[:CONFIG["journal"]["longueur_extrait"]],
                     tokens_entree=tokens_entree, tokens_sortie=tokens_sortie,
                     duree_s=round(time.perf_counter() - debut, 2))

    raise EchecLLM(f"tous les fournisseurs ont échoué pour '{tache}' : {raisons}")
