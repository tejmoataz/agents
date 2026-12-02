"""
Affichage dans le terminal.

Le terminal de VS Code (et celui de Windows) n'écrit pas l'arabe correctement : lettres séparées au lieu d'être
liées, et ordre de lecture inversé. Avant d'afficher une réponse qui contient de l'arabe, on lie les lettres
(arabic-reshaper) et on remet l'ordre visuel (python-bidi), ligne par ligne. Seul l'AFFICHAGE change : les
données, les fichiers et ce que l'agent reçoit ne sont jamais modifiés.
Désactivable : affichage.arabe_terminal: false dans config.yaml.
"""
import re
import shutil
import textwrap

from config import CONFIG

_ARABE = re.compile("[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
try:
    import arabic_reshaper
    from bidi.algorithm import get_display
    DISPONIBLE = True
except ImportError:                                   # pip install arabic-reshaper python-bidi
    DISPONIBLE = False


def actif() -> bool:
    return DISPONIBLE and CONFIG.get("affichage", {}).get("arabe_terminal", True)


def contient_arabe(texte: str) -> bool:
    return bool(_ARABE.search(texte or ""))


def _ligne(ligne: str, largeur: int) -> list[str]:
    """Une ligne arabe est coupée à la largeur du terminal AVANT l'inversion (sinon les morceaux se mélangent)."""
    morceaux = textwrap.wrap(ligne, width=largeur, break_long_words=False, replace_whitespace=False) or [ligne]
    arabes = len(_ARABE.findall(ligne))
    latines = sum(c.isascii() and c.isalpha() or c in "éèêëàâîïôùûüçÉÈÀÇ" for c in ligne)
    sens = "R" if arabes > latines else "L"       # phrase française avec un nom arabe : le français reste lu de gauche à droite
    return [get_display(arabic_reshaper.reshape(m), base_dir=sens) for m in morceaux]


def pour_terminal(texte: str) -> str:
    if not actif() or not contient_arabe(texte):
        return texte
    largeur = max(40, shutil.get_terminal_size((100, 24)).columns - 6)
    sortie = []
    for ligne in texte.split("\n"):
        sortie += _ligne(ligne.replace("**", "").replace("`", ""), largeur) if contient_arabe(ligne) else [ligne]   # le gras s'afficherait à l'envers
    return "\n".join(sortie)
