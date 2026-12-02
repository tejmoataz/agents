"""
Choix des IA dans config.yaml, en une commande (les commentaires et les autres réglages ne bougent pas) :

    python -m outils.mode_ia complet   # Claude (Haiku) d'abord, puis Groq en secours, puis Kaisens : le mode par défaut du travail déployé
    python -m outils.mode_ia claude    # Claude seulement : veille quotidienne, recherches supplémentaires, nouvelles extractions
    python -m outils.mode_ia           # affiche le mode actuel
"""
import re
import sys
from pathlib import Path

CONFIG = Path(__file__).resolve().parent.parent / "config.yaml"
ORDRE_COMPLET = "[claude, groq, kaisens]"          # décision du 2026-12-01 : Claude d'abord, Groq en secours, puis Kaisens, pour toutes les tâches
BUDGET = {"complet": "5.00", "claude": "10.00"}


def lire_mode() -> str:
    texte = CONFIG.read_text(encoding="utf-8")
    return "complet" if re.search(r"^\s+fournisseurs: \[[^\]]*groq", texte, re.M) else "claude"


def appliquer(mode: str) -> int:
    lignes, dans_taches, tache, changees = CONFIG.read_text(encoding="utf-8").splitlines(), False, None, 0
    for i, ligne in enumerate(lignes):
        if ligne.startswith("taches:"):
            dans_taches = True
            continue
        if dans_taches and ligne and not ligne.startswith((" ", "#")):
            dans_taches = False
        if dans_taches:
            if m := re.match(r"^  (\w+):", ligne):
                tache = m.group(1)
            if (m := re.match(r"^(\s+fournisseurs: )\[[^\]]*\]", ligne)) and tache:
                valeur = "[claude]" if mode == "claude" else ORDRE_COMPLET
                lignes[i] = f"{m.group(1)}{valeur}   # mode IA : {mode}"
                changees += 1
        if m := re.match(r"^(  budget_claude_usd: )[\d.]+(.*)$", ligne):
            lignes[i] = f"{m.group(1)}{BUDGET[mode]}{m.group(2)}"
    CONFIG.write_text("\n".join(lignes) + "\n", encoding="utf-8")
    return changees


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] in BUDGET:
        print(f"Mode IA « {sys.argv[1]} » : {appliquer(sys.argv[1])} tâches réglées, plafond Claude {BUDGET[sys.argv[1]]} $ par lancement.")
    else:
        print(f"Mode IA actuel : {lire_mode()}   (python -m outils.mode_ia complet | claude)")
