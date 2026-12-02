"""Petites fonctions de texte réutilisées par plusieurs agents."""
import unicodedata


def normaliser_libelle(valeur):
    """'  Tiède ' -> 'tiede' : minuscules, sans accents, sans espaces autour.
    Les valeurs qui ne sont pas du texte sont rendues telles quelles (le schéma les refusera)."""
    if not isinstance(valeur, str):
        return valeur
    decompose = unicodedata.normalize("NFKD", valeur.strip().lower())
    return "".join(c for c in decompose if not unicodedata.combining(c))
