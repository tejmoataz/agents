"""Les « mains » de l'agent principal : ce que l'on SAIT déjà d'un établissement, ce qui MANQUE, le plan de la chaîne d'agents, son exécution, et les garde-fous des grosses tâches.

Aucune IA ici : de simples lectures dans MongoDB et des appels aux fonctions des agents A1a, A1b, A2, A3, A4 (rien n'est réécrit).

  connaitre(col, base, uai)        -> tout ce que nos données disent de cet établissement (aucun nom de personne : seulement des totaux et des catégories)
  lacunes(info, but)               -> les étapes qui manquent, dans l'ordre : a2 (classement), a1b (décideurs), fiche, a4 (brouillon), a3 (Odoo)
  plan(col, base, uais, but)       -> la liste, établissement par établissement, de ce qui sera fait et de ce qui existe déjà (gratuit, ne fait que LIRE)
  executer(col, base, uais, but)   -> lance seulement les étapes manquantes, dans l'ordre, et dit ce que chaque agent a fait
  Garde                            -> une écriture au-delà du seuil exige d'avoir MONTRÉ le même lot avant (simulation), comme A3

But d'une chaîne : « verifier » (A2), « decideurs » (A2 puis A1b), « message » (A2, A1b, fiche, A4), « complet » (message + Odoo).
"""
from __future__ import annotations

import contextlib
import io
from datetime import date, datetime

from agents.commun import empreinte
from config import CONFIG
from outils import decideurs_mongo as mongo

R = CONFIG["principal"]
BUTS = ("verifier", "decideurs", "message", "complet")
ETAPES_PAR_BUT = {"verifier": ("a2",), "decideurs": ("a2", "a1b", "fiche"), "message": ("a2", "a1b", "fiche", "a4"), "complet": ("a2", "a1b", "fiche", "a4", "a3")}
NOM_AGENT = {"a2": "A2 (classement et nouveaux articles)", "a1b": "A1b (décideurs)", "fiche": "fiche de l'établissement (gratuit, sans IA)", "a4": "A4 (brouillon de message)", "a3": "A3 (Odoo)"}
COUT_ETAPE = {"a2": 1.0, "a1b": 1.0, "fiche": 0.0, "a4": 0.0, "a3": 0.0}          # part du coût estimé par établissement (les étapes gratuites ne comptent pas)


# ---------------------------------------------------------------------------
# Ce que l'on sait
# ---------------------------------------------------------------------------
def _jours_depuis(iso) -> int | None:
    try:
        return (date.today() - datetime.fromisoformat(str(iso)).date()).days
    except (TypeError, ValueError):
        return None


def connaitre(col, base, uai: str) -> dict:
    """Tout ce que nos données disent de cet établissement. Ne fait que LIRE. `connu` est faux si l'UAI n'est pas dans le référentiel."""
    uai = str(uai).strip().upper()
    etab = col.find_one({"_id": uai})
    if not etab:
        return {"uai": uai, "connu": False}
    c = etab.get("classification") or {}
    suivi = base[mongo.SUIVI].find_one({"uai": uai}, {"_id": 0})
    verifies = base[mongo.DECIDEURS].count_documents({"uai": uai})
    a_verifier = base[mongo.A_VERIFIER].count_documents({"uai": uai, "refuse": {"$ne": True}})
    fiche = base[mongo.FICHES].find_one({"uai": uai}, {"_id": 0, "odoo": 1, "a_synchroniser": 1, "fiche_a3_valide": 1, "mis_a_jour_le": 1, "resume": 1})
    message = base[mongo.MESSAGES].find_one({"uai": uai}, {"_id": 0, "statut": 1, "version": 1, "verrou_humain": 1})
    return {"uai": uai, "connu": True, "nom": etab.get("nom", ""), "ville": etab.get("ville", ""), "type": etab.get("type", ""), "dans_perimetre": bool(etab.get("dans_perimetre")),
            "site_web": bool(etab.get("site_web")), "statut": c.get("statut", "froid"), "score": c.get("score"), "justification": c.get("justification", ""),
            "justification_manuelle": bool(c.get("justification_manuelle")), "nb_cas": len(etab.get("cas_harcelement") or []), "a_valider": c.get("a_valider", 0),
            "derniere_verification": c.get("date_derniere_verification"), "jours_depuis_verification": _jours_depuis(c.get("date_derniere_verification")),
            "a1b": {"passe": bool(suivi), "statut": (suivi or {}).get("statut"), "dernier_passage": (suivi or {}).get("dernier_passage")}, "decideurs_verifies": verifies, "decideurs_a_verifier": a_verifier,
            "fiche": {"existe": bool(fiche), "a_synchroniser": bool((fiche or {}).get("a_synchroniser")), "valide_pour_odoo": bool((fiche or {}).get("fiche_a3_valide")),
                      "dans_odoo": bool(((fiche or {}).get("odoo") or {}).get("partner_id"))},
            "message": {"existe": bool(message), "statut": (message or {}).get("statut"), "version": (message or {}).get("version"), "verrou_humain": bool((message or {}).get("verrou_humain"))}}


def texte_connaitre(i: dict) -> str:
    if not i["connu"]:
        return f"{i['uai']} : pas dans notre référentiel (A1a doit d'abord le vérifier)."
    j = i["jours_depuis_verification"]
    return "\n".join([
        f"{i['nom']} ({i['uai']}), {i['ville']} – {i['type']}" + ("" if i["dans_perimetre"] else " – HORS PÉRIMÈTRE"),
        f"A2 : statut {i['statut'].upper()}, score {i['score'] if i['score'] is not None else '?'}, {i['nb_cas']} cas, {i['a_valider']} à valider ; "
        + ("jamais vérifié pour les nouveaux articles" if j is None else f"dernière vérification il y a {j} jour(s)"),
        f"Justification : {i['justification'] or '(aucune)'}" + (" (modifiée à la main)" if i["justification_manuelle"] else ""),
        f"A1b : " + (f"passé le {i['a1b']['dernier_passage']} ({i['a1b']['statut']})" if i["a1b"]["passe"] else "pas encore passé") + f" · décideurs vérifiés : {i['decideurs_verifies']}, à vérifier : {i['decideurs_a_verifier']}",
        f"Fiche : " + ("oui" if i["fiche"]["existe"] else "non") + f" · dans Odoo : {'oui' if i['fiche']['dans_odoo'] else 'non'}" + (" (à synchroniser)" if i["fiche"]["a_synchroniser"] else ""),
        f"Message A4 : " + (f"{i['message']['statut']}, version {i['message']['version']}" if i["message"]["existe"] else "pas de brouillon")])


# ---------------------------------------------------------------------------
# Ce qui manque
# ---------------------------------------------------------------------------
def lacunes(info: dict, but: str) -> dict:
    """{'manque': [étapes à faire], 'deja': {étape: pourquoi on la saute}, 'bloque': raison ou None}. But : voir BUTS."""
    if but not in BUTS:
        raise ValueError(f"but inconnu : {but} (choisir parmi {', '.join(BUTS)})")
    if not info["connu"]:
        return {"manque": [], "deja": {}, "bloque": "absent du référentiel : il faut d'abord vérifier qu'il existe (outil verifier_etablissement ou verifier_liste)"}
    if not info["dans_perimetre"]:
        return {"manque": [], "deja": {}, "bloque": "hors périmètre (maternelle ou type exclu) : rien n'est lancé"}
    etapes, manque, deja = ETAPES_PAR_BUT[but], [], {}
    if "a2" in etapes:
        if info["derniere_verification"] is None:
            manque.append("a2")
        else:
            deja["a2"] = f"déjà classé ({info['statut']}), vérifié il y a {info['jours_depuis_verification']} jour(s)"
    if info["statut"] != "chaud" and manque == ["a2"]:                          # le statut peut changer avec A2 : la suite sera revue après
        return {"manque": manque, "deja": deja, "bloque": None, "suite_selon_statut": [e for e in etapes if e != "a2"]}
    if info["statut"] != "chaud":
        suite = [e for e in etapes if e != "a2"]
        return {"manque": manque, "deja": deja, "bloque": ("pas Chaud : " + ", ".join(NOM_AGENT[e] for e in suite) + " ne s'appliquent qu'aux Chauds") if suite else None}
    if "a1b" in etapes:
        if not info["a1b"]["passe"]:
            manque.append("a1b")
        else:
            deja["a1b"] = f"décideurs déjà cherchés le {info['a1b']['dernier_passage']} ({info['decideurs_verifies']} vérifié(s))"
    if "fiche" in etapes:
        if not info["fiche"]["existe"] or "a1b" in manque:
            manque.append("fiche")
        else:
            deja["fiche"] = "fiche déjà construite"
    if "a4" in etapes:
        if not info["message"]["existe"]:
            manque.append("a4")
        else:
            deja["a4"] = f"brouillon déjà là ({info['message']['statut']}, version {info['message']['version']}) : on le garde"
    if "a3" in etapes:
        if info["fiche"]["a_synchroniser"] or not info["fiche"]["dans_odoo"] or "fiche" in manque:
            manque.append("a3")
        else:
            deja["a3"] = "déjà dans Odoo et à jour"
    return {"manque": manque, "deja": deja, "bloque": None}


def plan(col, base, uais: list[str], but: str = "message") -> dict:
    """Le plan de la chaîne : pour chaque établissement ce qui manque et ce qui existe déjà. Gratuit : ne fait que LIRE."""
    lignes, nb_etapes_payantes = [], 0
    for u in dict.fromkeys(str(x).strip().upper() for x in uais if str(x).strip()):
        info = connaitre(col, base, u)
        l = lacunes(info, but)
        nb_etapes_payantes += sum(COUT_ETAPE[e] for e in l["manque"])
        lignes.append({"uai": u, "info": info, **l})
    return {"but": but, "lignes": lignes, "etablissements": len(lignes), "cout_estime_usd": round(nb_etapes_payantes * R["cout_estime_par_etablissement_usd"], 2)}


def grosse_tache(nb_etablissements: int, cout_usd: float = 0.0) -> bool:
    return nb_etablissements > R["grosse_tache_etablissements"] or cout_usd > R["grosse_tache_usd"]


def texte_plan(p: dict) -> str:
    t = [f"PLAN « {p['but']} » – {p['etablissements']} établissement(s), coût estimé {p['cout_estime_usd']} $ (estimation grossière)"]
    for l in p["lignes"][:25]:
        nom = l["info"].get("nom") or l["uai"]
        if l["bloque"]:
            t.append(f"- {nom} ({l['uai']}) : BLOQUÉ – {l['bloque']}")
            continue
        fait = " · ".join(f"{e.upper()} : {pourquoi}" for e, pourquoi in l["deja"].items())
        reste = ", ".join(NOM_AGENT[e] for e in l["manque"]) or "rien : tout existe déjà"
        t.append(f"- {nom} ({l['uai']}) : à faire → {reste}" + (f"  |  déjà là → {fait}" if fait else ""))
    if len(p["lignes"]) > 25:
        t.append(f"  … et {len(p['lignes']) - 25} autres")
    if grosse_tache(p["etablissements"], p["cout_estime_usd"]):
        t.append(f"GROSSE TÂCHE (plus de {R['grosse_tache_etablissements']} établissements ou plus de {R['grosse_tache_usd']} $) : il faut demander « Êtes-vous sûr ? » avant d'écrire.")
    return "\n".join(t)


# ---------------------------------------------------------------------------
# Exécution : seulement ce qui manque, dans l'ordre
# ---------------------------------------------------------------------------
def _reel_a2(doc: dict):
    from outils import fiche
    with contextlib.redirect_stdout(io.StringIO()):
        return fiche.nouveautes(doc, False)


def _reel_a1b(uais: list[str]) -> str:
    from agents import a1b
    from outils import referentiel
    return a1b.texte(a1b.executer(referentiel.collection(), referentiel._base(), uai=uais, simulation=False))


def _reel_fiches(uais: list[str]) -> str:
    from outils import fiches, referentiel
    return fiches.texte(fiches.construire(referentiel.collection(), referentiel._base(), ecrire=True, uais=uais))


def _reel_a4(uais: list[str], avec_odoo: bool) -> str:
    from agents import a4
    from outils import messages, referentiel
    r = messages.preparer(referentiel.collection(), referentiel._base(), uais, max(1, len(uais)), True, lire_accroches=a4._lire_accroches)
    return messages.texte_preparation(r) + (a4._deposer(r["uais"]) if avec_odoo and r["uais"] else "")


def _reel_a3(uais: list[str]) -> str:
    from outils import synchro_odoo
    return synchro_odoo.texte(synchro_odoo.synchroniser(None, uais, False))


def executer(col, base, uais: list[str], but: str = "message", avec_odoo: bool = False, a2=None, a1b=None, fiches=None, a4=None, a3=None) -> dict:
    """Lance seulement les étapes qui manquent, DANS L'ORDRE, en revérifiant après chaque agent (A2 peut faire passer un établissement à Chaud). Une erreur arrête la chaîne de CET établissement
    (les autres continuent). Les fonctions a2, a1b, fiches, a4, a3 sont celles des agents ; on peut en donner d'autres pour les tests. Renvoie {'journal': [lignes], 'resultats': {uai: ...}}."""
    if CONFIG["agent"]["mode_simulation"]:
        raise ValueError("Mode démonstration (config agent.mode_simulation) : aucune écriture possible.")
    a2, a1b, fiches, a4, a3 = a2 or _reel_a2, a1b or _reel_a1b, fiches or _reel_fiches, a4 or (lambda u: _reel_a4(u, avec_odoo)), a3 or _reel_a3
    uais = list(dict.fromkeys(str(x).strip().upper() for x in uais if str(x).strip()))
    journal, resultats = [], {u: {"fait": [], "saute": {}, "bloque": None, "erreur": None} for u in uais}
    etapes = ETAPES_PAR_BUT[but]
    if "a2" in etapes:                                                          # 1. A2, un établissement à la fois (nouveaux articles) : le statut peut changer
        for u in uais:
            if "a2" not in lacunes(connaitre(col, base, u), but)["manque"]:
                continue
            try:
                r = a2(col.find_one({"_id": u}))
                resultats[u]["fait"].append("a2")
                journal.append(f"A2 – {u} : {r['articles']} article(s) nouveau(x), {r['pertinents']} pertinent(s), {len(r['episodes'])} cas." if isinstance(r, dict) else f"A2 – {u} : {r}")
            except Exception as e:
                resultats[u]["erreur"] = f"A2 : {type(e).__name__} : {str(e)[:120]}"
                journal.append(f"A2 – {u} : ERREUR, chaîne arrêtée pour cet établissement ({resultats[u]['erreur']})")
    for etape, fonction in (("a1b", a1b), ("fiche", fiches), ("a4", a4), ("a3", a3)):   # 2. puis, dans l'ordre, ce qui manque encore (revérifié à chaque étape)
        if etape not in etapes:
            continue
        cibles = [u for u in uais if resultats[u]["erreur"] is None and etape in lacunes(connaitre(col, base, u), but)["manque"]]
        if not cibles:
            continue
        try:
            sortie = fonction(cibles)
            for u in cibles:
                resultats[u]["fait"].append(etape)
            premiere = str(sortie).strip().splitlines()[0] if str(sortie).strip() else "fait"
            journal.append(f"{NOM_AGENT[etape]} – {len(cibles)} établissement(s) : {premiere}")
        except Exception as e:
            for u in cibles:
                resultats[u]["erreur"] = f"{etape.upper()} : {type(e).__name__} : {str(e)[:120]}"
            journal.append(f"{NOM_AGENT[etape]} – ERREUR : {type(e).__name__} : {str(e)[:160]} (la suite est arrêtée pour ces établissements)")
    for u in uais:                                                              # 3. état final : ce qui reste bloqué, ce qui existait déjà
        l = lacunes(connaitre(col, base, u), but)
        resultats[u]["saute"], resultats[u]["bloque"] = l["deja"], l["bloque"]
    return {"journal": journal, "resultats": resultats}


def texte_executer(r: dict) -> str:
    t = ["CHAÎNE TERMINÉE" if not any(x["erreur"] for x in r["resultats"].values()) else "CHAÎNE TERMINÉE AVEC DES ERREURS", *r["journal"]]
    for u, x in r["resultats"].items():
        fin = "fait : " + ", ".join(e.upper() for e in x["fait"]) if x["fait"] else "rien lancé"
        if x["bloque"]:
            fin += f" – BLOQUÉ : {x['bloque']}"
        if x["erreur"]:
            fin += f" – ERREUR : {x['erreur']}"
        if x["saute"]:
            fin += " – déjà là : " + " ; ".join(f"{e.upper()} ({p})" for e, p in x["saute"].items())
        t.append(f"- {u} : {fin}")
    return "\n".join(t)


# ---------------------------------------------------------------------------
# Garde-fou des grosses tâches
# ---------------------------------------------------------------------------
CLES_ECRITURE = {"simulation", "enregistrer", "ajouter", "ecrire", "forcer"}


class Garde:
    """Une écriture au-delà du seuil n'est faite que si le MÊME lot a été montré avant (appel sans écriture), comme A3. L'agent doit entre les deux demander « Êtes-vous sûr ? » à la personne."""

    def __init__(self):
        self.montres: set[str] = set()

    @staticmethod
    def taille(arguments: dict) -> int:
        return max([len(v) for v in arguments.values() if isinstance(v, list)] or [1])

    @staticmethod
    def ecrit(nom: str, arguments: dict) -> bool:
        if "simulation" in arguments:
            return arguments["simulation"] is False
        return bool(arguments.get("enregistrer") or arguments.get("ajouter") or arguments.get("ecrire"))

    def cle(self, nom: str, arguments: dict) -> str:
        return empreinte([nom, {k: v for k, v in arguments.items() if k not in CLES_ECRITURE}])

    def controler(self, nom: str, arguments: dict, ecrit: bool | None = None, taille: int | None = None) -> str | None:
        """None = autorisé ; sinon le message de refus. Un appel sans écriture est toujours autorisé et mémorisé comme « montré »."""
        ecrit = self.ecrit(nom, arguments) if ecrit is None else ecrit
        taille = self.taille(arguments) if taille is None else taille
        cle = self.cle(nom, arguments)
        if not ecrit:
            self.montres.add(cle)
            return None
        if taille > R["grosse_tache_etablissements"] and cle not in self.montres:
            return (f"ÉCRITURE NON EFFECTUÉE : {taille} établissements, au-delà de {R['grosse_tache_etablissements']}. Montrer d'abord le plan ou la simulation de CE lot, dire clairement à la personne ce qui va changer, "
                    "lui demander « Êtes-vous sûr ? » et attendre son « oui » avant de recommencer.")
        return None


def apercu_d_abord(garde: Garde, nom: str, arguments: dict) -> str | None:
    """Pour les actions coûteuses même en simulation (veille du jour...) : le premier appel ne fait que montrer le plan ; le second, identique, l'exécute."""
    cle = empreinte(["apercu", nom, arguments])
    if cle in garde.montres:
        return None
    garde.montres.add(cle)
    return "APERÇU SEULEMENT : rien n'a été lancé. Dire à la personne ce que cela va faire et coûter, demander « Êtes-vous sûr ? », puis rappeler le même outil avec les mêmes arguments."


# ---------------------------------------------------------------------------
# Articles du jour
# ---------------------------------------------------------------------------
def articles_du_jour(base, aujourdhui: str | None = None) -> str:
    """Le rapport du matin d'aujourd'hui (veille A2), s'il existe : gratuit. Sinon dit qu'elle n'a pas encore tourné aujourd'hui."""
    jour = aujourdhui or date.today().isoformat()
    rapport = base["rapports_a2"].find_one({"_id": jour})
    if not rapport:
        dernier = base["rapports_a2"].find_one(sort=[("_id", -1)])
        return (f"La veille d'A2 n'a pas encore tourné aujourd'hui ({jour})." + (f" Le dernier rapport date du {dernier['_id']}." if dernier else " Aucun rapport n'existe."))
    from outils import veille
    return veille.texte(rapport)


# ---------------------------------------------------------------------------
# Situation générale (lecture seule, totaux seulement)
# ---------------------------------------------------------------------------
def etat(col, base) -> str:
    """Où en est le travail : référentiel, Chauds, décideurs, fiches, Odoo, brouillons. Totaux seulement, aucun nom."""
    par_statut = {s: col.count_documents({"dans_perimetre": True, "classification.statut": s}) for s in ("chaud", "tiede")}
    chauds = {d["uai"] for d in base[mongo.FICHES].find({"classification.statut": "chaud"}, {"uai": 1})}
    chauds_col = {d["_id"] for d in col.find({"classification.statut": "chaud"}, {"_id": 1})}
    suivis = {d["uai"] for d in base[mongo.SUIVI].find({}, {"uai": 1})}
    messages = {}
    for d in base[mongo.MESSAGES].find({}, {"statut": 1}):
        messages[d.get("statut")] = messages.get(d.get("statut"), 0) + 1
    return "\n".join([
        f"Référentiel : {col.count_documents({})} établissements, dont {col.count_documents({'dans_perimetre': True})} dans le périmètre.",
        f"A2 : {par_statut['chaud']} Chauds, {par_statut['tiede']} Tièdes (dans le périmètre).",
        f"A1b : {len(chauds_col & suivis)} Chauds déjà passés sur {len(chauds_col)} · décideurs vérifiés : {base[mongo.DECIDEURS].count_documents({})}, à vérifier : {base[mongo.A_VERIFIER].count_documents({'refuse': {'$ne': True}})}.",
        f"Fiches : {base[mongo.FICHES].count_documents({})} (dont {len(chauds)} Chauds) · à synchroniser avec Odoo : {base[mongo.FICHES].count_documents({'a_synchroniser': True})} · déjà dans Odoo : {base[mongo.FICHES].count_documents({'odoo.partner_id': {'$nin': [None, False]}})}.",
        "A4 : " + (" · ".join(f"{n} {s}" for s, n in sorted(messages.items(), key=lambda x: str(x[0]))) if messages else "aucun brouillon") + "."])
