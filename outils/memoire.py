"""
Mémoire sur disque : une recherche web ou une page déjà consultée n'est ni repayée ni relue
pendant memoire.duree_jours (config.yaml).

  lire(type, cle) / ecrire(type, cle, contenu)   type : « recherches » ou « pages »
"""
import hashlib
from contextlib import contextmanager
import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import CONFIG, RACINE

M = CONFIG["memoire"]


def _chemin(type_: str, cle: str) -> Path:
    dossier = RACINE / M["dossier"] / type_
    dossier.mkdir(parents=True, exist_ok=True)
    return dossier / f"{hashlib.sha256(cle.encode()).hexdigest()[:24]}.json"


_SANS_LECTURE: set = set()


@contextmanager
def sans_lecture(*types: str):
    """Recherche « fraîche » : ces types de mémoire ne sont pas relus (les résultats sont quand même enregistrés)."""
    _SANS_LECTURE.update(types)
    try:
        yield
    finally:
        _SANS_LECTURE.difference_update(types)


def lire(type_: str, cle: str, duree: timedelta | None = None) -> dict | None:
    """Contenu gardé, ou None s'il n'existe pas ou s'il est plus vieux que la durée de validité
    (memoire.duree_jours par défaut, ou la durée donnée)."""
    if type_ in _SANS_LECTURE:
        return None
    chemin = _chemin(type_, cle)
    if not chemin.exists():
        return None
    try:
        contenu = json.loads(chemin.read_text(encoding="utf-8"))
        age = datetime.now(timezone.utc) - datetime.fromisoformat(contenu["date"])
    except (ValueError, KeyError, OSError):              # fichier abîmé (arrêt brutal) : on refera ce travail
        return None
    return contenu if age <= (duree or timedelta(days=M["duree_jours"])) else None


def ecrire(type_: str, cle: str, contenu: dict) -> dict:
    contenu = {**contenu, "date": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    chemin = _chemin(type_, cle)
    temporaire = chemin.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    temporaire.write_text(json.dumps(contenu, ensure_ascii=False), encoding="utf-8")
    os.replace(temporaire, chemin)                       # écriture d'un seul coup : jamais de fichier à moitié écrit
    return contenu
