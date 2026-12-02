"""Le FORMAT UNIQUE de la fiche d'un établissement (collection `fiches_etablissements`, une fiche par Chaud) : tout y est, rangé de la même façon, pour l'interface, Odoo et les agents.

Règles de format (les mêmes partout) :
  - une information de contact est toujours une « valeur sourcée » : {valeur, type, libelle, source, date_lecture} ;
  - toutes les dates sont des textes AAAA-MM-JJ (ou AAAA-MM-JJTHH:MM:SS pour un instant) ; jamais d'objet date mêlé à du texte ;
  - un numéro de téléphone est au format international (+33 ...), un email en minuscules, un code UAI en majuscules ;
  - les noms de champs sont en français, sans accent ni espace ; un champ absent a toujours la même valeur par défaut (liste vide, texte vide, None) ;
  - `schema_version` dit dans quel format est écrite la fiche (pour les migrations futures) ;
  - il n'y a PAS de champ « vérifié » : toute personne trouvée est enregistrée de la même façon. `verrouillee_a_la_main` est une protection (un passage automatique n'écrase jamais ce qu'une personne a corrigé), pas un contrôle.

Chaque écriture passe par `valider(fiche)` : un champ inconnu ou d'un mauvais type est refusé au lieu d'être enregistré en silence.
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

SCHEMA_VERSION = 2


class _Modele(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ValeurSourcee(_Modele):
    valeur: str
    type: str = ""
    libelle: str = ""
    source: str = ""
    date_lecture: str = ""


class AdresseFonction(_Modele):
    fonction: str = ""
    adresse: str
    source: str = ""
    date_lecture: str = ""


class Etablissement(_Modele):
    nom: str = ""
    type: str = ""
    adresse: str = ""
    code_postal: str = ""
    ville: str = ""
    departement: str = ""
    code_pays: str = "FR"
    site_web: str = ""
    emails: list[ValeurSourcee] = Field(default_factory=list)          # l'email officiel d'abord, puis ceux trouvés par A1b
    telephones: list[ValeurSourcee] = Field(default_factory=list)
    reseaux: dict[str, ValeurSourcee] = Field(default_factory=dict)    # linkedin, facebook, instagram, youtube, x, tiktok
    adresses_fonction: list[AdresseFonction] = Field(default_factory=list)


class Article(_Modele):
    url: str
    titre: str = ""
    journal: str = ""


class Cas(_Modele):
    categorie: str = ""                 # chaud, tiede, a_valider
    classe: str = ""
    date: str = ""
    date_premier: str = ""
    date_collecte: str = ""             # le jour où A2 l'a extrait : sert à la fenêtre « cas du jour »
    faits: list[str] = Field(default_factory=list)
    gravite: str = ""
    relation: str = ""
    resume: str = ""
    justification: str = ""
    verification: str = ""
    raison: str = ""
    nb_journaux: int = 0
    journaux: list[str] = Field(default_factory=list)
    articles: list[Article] = Field(default_factory=list)


class Classement(_Modele):
    statut: str = "froid"
    classe: str = ""
    score: float | None = None
    justification: str = ""
    date_fait: str = ""
    sources: list[str] = Field(default_factory=list)
    cas: list[Cas] = Field(default_factory=list)


class SuiviA1b(_Modele):
    statut: str = ""
    premier_passage: str = ""
    dernier_passage: str = ""
    tentatives: int = 0
    prochain_essai: str = ""
    site_lu: bool = False
    recherche_web: bool = False
    motif: str = ""


class Accroche(_Modele):
    classe: str | None = None
    preuve: str = ""
    page: str = ""
    pages_lues: int = 0
    motif: str = ""
    tentatives: int = 0
    lu_le: str = ""


class Personne(_Modele):
    cle: str
    civilite: str = ""
    nom: str = ""
    prenom: str = ""
    categorie: str = ""
    fonction: str = ""
    emails: list[ValeurSourcee] = Field(default_factory=list)
    telephones: list[ValeurSourcee] = Field(default_factory=list)
    linkedin: ValeurSourcee | None = None
    reseaux: dict[str, ValeurSourcee] = Field(default_factory=dict)
    sources: list[dict[str, Any]] = Field(default_factory=list)       # pages où la personne a été lue : url, date_lecture, date_page
    origine: str = ""
    statut: str = "actif"             # actif, ancien
    verrouillee_a_la_main: bool = False
    premiere_vue: str = ""
    derniere_lecture: str = ""
    passages_sans_trouver: int = 0
    joignable: dict[str, Any] = Field(default_factory=dict)
    historique: list[dict[str, Any]] = Field(default_factory=list)
    odoo: dict[str, Any] = Field(default_factory=dict)


class Message(_Modele):
    statut: str = "a_valider"         # a_valider, valide, refuse
    version: int = 1
    destinataire: dict[str, Any] = Field(default_factory=dict)
    objet: str = ""
    corps: str = ""
    mention_incident: bool = False
    motif_incident: str = ""
    accroche: dict[str, Any] | None = None
    controle: dict[str, Any] = Field(default_factory=dict)
    verrouille_a_la_main: bool = False
    a_revoir: bool = False
    motif_revision: str = ""
    entrees: dict[str, Any] = Field(default_factory=dict)
    entrees_hash: str = ""
    historique: list[dict[str, Any]] = Field(default_factory=list)
    cree_le: str = ""
    modifie_le: str = ""
    valide_le: str | None = None
    odoo: dict[str, Any] = Field(default_factory=dict)       # version_deposee, statut_depose, date


class EtatOdoo(_Modele):
    synchronise: bool = False
    synchronise_le: str | None = None
    empreinte_synchronisee: str | None = None
    partner_id: int | None = None
    a_synchroniser: bool = False


class Fiche(_Modele):
    uai: str
    schema_version: int = SCHEMA_VERSION
    etablissement: Etablissement = Field(default_factory=Etablissement)
    classement: Classement = Field(default_factory=Classement)
    a1b: SuiviA1b | None = None
    accroche: Accroche | None = None
    personnes: list[Personne] = Field(default_factory=list)
    message: Message | None = None
    odoo: EtatOdoo = Field(default_factory=EtatOdoo)
    mis_a_jour_le: str = ""


def valider(fiche: dict) -> dict:
    """La fiche vérifiée et complète (valeurs par défaut comprises), prête à être écrite. Lève ValidationError pour un champ inconnu ou d'un mauvais type."""
    return Fiche.model_validate(fiche).model_dump(mode="json")
