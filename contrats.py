"""
Contrat JSON entre les agents (cahier des charges : « contrat d'entrée/sortie en JSON »).

FicheEtablissement = ce que A1 + A2 produisent et ce que A3 reçoit.
Toute fiche est vérifiée à l'entrée : une fiche mal formée est refusée avant d'atteindre Odoo.
Les listes de valeurs autorisées (statuts, types, format UAI...) viennent de config.yaml.
"""
import re
from typing import Literal

import phonenumbers
from pydantic import BaseModel, EmailStr, Field, ValidationError, field_validator, model_validator

from config import CONFIG
from outils.texte import normaliser_libelle

STATUTS = tuple(CONFIG["classification"]["statuts"])
TYPES = tuple(CONFIG["perimetre"]["secondaire"]["types"] + CONFIG["perimetre"]["superieur"]["types"])
_TYPE_PAR_CLE = {normaliser_libelle(t): t for t in TYPES}
_MOTIF_UAI = re.compile(CONFIG["contrat"]["motif_uai"])
_MOTIF_INTERNE = re.compile(r"NE-[0-9A-F]{8}")        # identifiant interne (préfixe NE-) d'un établissement qui n'a pas de code UAI officiel : accepté, mais seulement sous cette forme exacte


def _telephone_e164(valeur):
    """'04 72 00 00 01' -> '+33472000001'. Un numéro illisible ou invalide devient None
    (on ne bloque pas une fiche entière pour un téléphone)."""
    if valeur is None or not str(valeur).strip():
        return None
    try:
        numero = phonenumbers.parse(str(valeur), CONFIG["contrat"]["region_telephone"])
    except phonenumbers.NumberParseException:
        return None
    if not phonenumbers.is_valid_number(numero):
        return None
    return phonenumbers.format_number(numero, phonenumbers.PhoneNumberFormat.E164)


RESEAUX_CONNUS = ("linkedin", "facebook", "instagram", "youtube", "x", "tiktok")
_EMAIL_SIMPLE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def _adresse_web(valeur):
    """Une adresse web http(s) ou rien : une valeur invalide est écartée, jamais un motif de refus de toute la fiche."""
    texte = str(valeur or "").strip()
    return texte if re.match(r"^https?://\S+$", texte, re.I) else None


def _emails_propres(valeurs) -> list[str]:
    sortie: list[str] = []
    for brut in valeurs or []:
        email = str(brut).strip().lower()
        if _EMAIL_SIMPLE.fullmatch(email) and email not in sortie:
            sortie.append(email)
    return sortie


class AdresseFonction(BaseModel):
    """Une adresse faite pour qu'on lui écrive (direction@, vie-scolaire@...), rattachée à une FONCTION et non à une personne."""
    adresse: str = Field(min_length=3)
    fonction: str = ""
    partagee: bool = False
    source: str | None = None

    @field_validator("adresse", mode="before")
    @classmethod
    def _adresse(cls, valeur):
        propres = _emails_propres([valeur])
        if not propres:
            raise ValueError("adresse email invalide")
        return propres[0]


class NumeroEtablissement(BaseModel):
    """Un numéro de l'établissement avec son libellé (« Scolarité », « Vie scolaire »...)."""
    numero: str
    libelle: str = ""
    source: str | None = None

    @field_validator("numero", mode="before")
    @classmethod
    def _numero(cls, valeur):
        numero = _telephone_e164(valeur)
        if not numero:
            raise ValueError("numéro invalide")
        return numero


class Contact(BaseModel):
    nom: str = Field(min_length=1)
    prenom: str | None = None
    fonction: str = Field(min_length=1)
    email: EmailStr | None = None
    telephone_fixe: str | None = None
    mobile: str | None = None
    source: str | None = None          # URL où l'information a été trouvée
    # Facultatifs : ce que A1b a trouvé en plus (une valeur invalide est écartée, elle ne fait pas refuser la fiche)
    linkedin: str | None = None
    categorie: str | None = None       # Direction, Adjoint(e), CPE, Vie scolaire / vie étudiante...
    moyen_de_joindre: str | None = None
    emails_autres: list[str] = []
    telephones_autres: list[str] = []
    adresses_fonction: list[str] = []  # les adresses de SA fonction (vie-scolaire@...)
    date_source: str | None = None

    @field_validator("linkedin", mode="before")
    @classmethod
    def _linkedin(cls, valeur):
        adresse = _adresse_web(valeur)
        return adresse if adresse and "linkedin.com/" in adresse.lower() else None

    @field_validator("emails_autres", "adresses_fonction", mode="before")
    @classmethod
    def _emails_liste(cls, valeur):
        return _emails_propres(valeur)

    @field_validator("telephones_autres", mode="before")
    @classmethod
    def _telephones_liste(cls, valeur):
        sortie: list[str] = []
        for brut in valeur or []:
            numero = _telephone_e164(brut)
            if numero and numero not in sortie:
                sortie.append(numero)
        return sortie

    @field_validator("email", mode="before")
    @classmethod
    def _email(cls, valeur):
        return valeur.strip().lower() if isinstance(valeur, str) and valeur.strip() else None

    @field_validator("telephone_fixe", "mobile", mode="before")
    @classmethod
    def _telephone(cls, valeur):
        return _telephone_e164(valeur)

    @property
    def nom_complet(self) -> str:
        return " ".join(partie for partie in (self.prenom, self.nom) if partie)


class FicheEtablissement(BaseModel):
    uai: str
    etablissement: str = Field(min_length=1)
    type: str
    ville: str = Field(min_length=1)
    code_pays: str = CONFIG["contrat"]["code_pays_defaut"]
    statut: Literal[STATUTS]
    score: float = Field(ge=0, le=1)
    justification: str = ""
    sources: list[str] = []
    contacts: list[Contact] = []
    secteur: str | None = None                       # « Privé » ou « Public » (inconnu : rien n'est écrit)
    nature: str | None = None                       # « Catholique », « Privé sous contrat », « Privé hors contrat », « Privé » ou « Public » (inconnue : rien n'est écrit)
    # Facultatifs : tout ce qu'A1b a trouvé sur l'établissement
    adresse: str | None = None
    code_postal: str | None = None
    site_web: str | None = None
    email_officiel: str | None = None
    telephone_officiel: str | None = None
    reseaux: dict[str, str] = {}                     # linkedin, facebook, instagram, youtube, x, tiktok
    adresses_fonction: list[AdresseFonction] = []
    telephones: list[NumeroEtablissement] = []

    @field_validator("site_web", mode="before")
    @classmethod
    def _site(cls, valeur):
        return _adresse_web(valeur)

    @field_validator("email_officiel", mode="before")
    @classmethod
    def _email_officiel(cls, valeur):
        propres = _emails_propres([valeur])
        return propres[0] if propres else None

    @field_validator("telephone_officiel", mode="before")
    @classmethod
    def _telephone_officiel(cls, valeur):
        return _telephone_e164(valeur)

    @field_validator("reseaux", mode="before")
    @classmethod
    def _reseaux(cls, valeur):
        return {str(cle).strip().lower(): adresse for cle, brut in (valeur or {}).items() if str(cle).strip().lower() in RESEAUX_CONNUS and (adresse := _adresse_web(brut))}

    @field_validator("adresses_fonction", "telephones", mode="before")
    @classmethod
    def _listes_tolerantes(cls, valeur, info):
        modele = AdresseFonction if info.field_name == "adresses_fonction" else NumeroEtablissement
        sortie = []
        for brut in valeur or []:
            try:
                sortie.append(modele.model_validate(brut))
            except ValidationError:
                continue                              # une adresse ou un numéro invalide est écarté : la fiche reste acceptée
        return sortie

    @field_validator("uai", mode="before")
    @classmethod
    def _uai(cls, valeur):
        uai = str(valeur).strip().upper()
        if not (_MOTIF_UAI.fullmatch(uai) or _MOTIF_INTERNE.fullmatch(uai)):
            raise ValueError(f"code UAI invalide : '{valeur}'")
        return uai

    @field_validator("type", mode="before")
    @classmethod
    def _type(cls, valeur):
        cle = normaliser_libelle(valeur)
        if cle not in _TYPE_PAR_CLE:
            raise ValueError(f"type inconnu : '{valeur}' (autorisés : {', '.join(TYPES)})")
        return _TYPE_PAR_CLE[cle]

    @field_validator("statut", mode="before")
    @classmethod
    def _statut(cls, valeur):
        return normaliser_libelle(valeur)

    @field_validator("code_pays", mode="before")
    @classmethod
    def _pays(cls, valeur):
        return str(valeur).strip().upper()

    @model_validator(mode="after")
    def _coherence(self):
        if CONFIG["classification"]["regles"]["justification_obligatoire"] and not self.justification.strip():
            raise ValueError("justification obligatoire")
        # un même email ne doit apparaître qu'une fois dans la fiche (on garde la première occurrence)
        vus, uniques = set(), []
        for contact in self.contacts:
            if contact.email and contact.email in vus:
                continue
            vus.add(contact.email)
            uniques.append(contact)
        self.contacts = uniques
        return self
