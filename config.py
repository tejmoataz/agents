"""Chargement unique de la configuration : .env (secrets) + config.yaml (décisions)."""
import math
import os
from pathlib import Path

import pandas as pd
import yaml
from dotenv import load_dotenv

# Sans la ligne « string_storage » ci-dessous, installer pyarrow (par exemple avec « pip install overturemaps ») fait passer pandas aux chaînes
# Arrow : leur moteur d'expressions régulières (RE2) refuse les « (?<=…) » et les « \\uXXXX » du code. Le stockage « python » garde le comportement habituel.
pd.options.mode.string_storage = "python"

RACINE = Path(__file__).resolve().parent
# Le fichier .env est la référence (override=True), SAUF dans Docker : là, les variables données par
# docker-compose.yml (adresses mongo, host.docker.internal...) doivent garder la priorité.
load_dotenv(RACINE / ".env", override=os.environ.get("NETETHIC_DOCKER") != "1")

with (RACINE / "config.yaml").open(encoding="utf-8") as fichier:
    CONFIG = yaml.safe_load(fichier)


def variable_env(nom: str) -> str:
    """Valeur d'une variable de .env, sans espaces parasites ('' si absente)."""
    return os.environ.get(nom, "").strip()


def _verifier_config() -> None:
    """Arrête le programme dès le démarrage si la configuration est incohérente."""
    poids = CONFIG["score_pertinence"]["poids"]
    if not math.isclose(sum(poids.values()), 1.0):
        raise ValueError(f"config.yaml : les poids du score doivent totaliser 1, total = {sum(poids.values())}")

    score_a2 = CONFIG["a2"]["score"]
    if not math.isclose(sum(score_a2["poids"].values()), 1.0):
        raise ValueError(f"config.yaml : les poids du score d'A2 doivent totaliser 1, total = {sum(score_a2['poids'].values())}")
    if any(not 0 <= v <= 1 for v in score_a2["type_etablissement"].values()):
        raise ValueError("config.yaml : les valeurs de type_etablissement doivent être comprises entre 0 et 1")

    connus = set(CONFIG["fournisseurs"])
    for tache, reglages in CONFIG["taches"].items():
        inconnus = set(reglages["fournisseurs"]) - connus
        if inconnus:
            raise ValueError(f"config.yaml : tâche '{tache}', fournisseurs inconnus : {sorted(inconnus)}")


_verifier_config()
