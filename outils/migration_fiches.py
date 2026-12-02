"""MIGRATION vers la fiche unique : rassemble, pour chaque établissement, ce qui est aujourd'hui dans 7 collections (fiches_etablissements, decideurs, decideurs_a_verifier, etablissements_complements,
a1b_suivi, accroches_etablissements, messages_a4) et dans le classement d'A2 (etablissements), au format de outils/schema_fiche.py.

ÉTAPE 1 (ce fichier) : SIMULATION SEULEMENT. Cette commande LIT la base et ne l'écrit jamais ; elle construit toutes les nouvelles fiches en mémoire, les vérifie avec le format unique, et dit :
  - combien de fiches, de personnes, de cas, d'articles, de messages seraient migrés ;
  - les doublons EXACTS de cas (même date, même classe, mêmes faits) qui seraient fusionnés, tous leurs articles conservés ;
  - ce qui est À EXAMINER sans être fusionné (cas proches, cas qui partagent un article) : seulement des totaux et des codes UAI, aucun nom ;
  - ce qui n'est PAS migré (personnes que vous aviez refusées à la main) ;
  - toute erreur de format (la migration ne se ferait pas).
Aucun nom de personne n'est affiché, sauf avec --apercu UAI (une seule fiche, pour la relire).

    python -m outils.migration_fiches                 simulation : totaux
    python -m outils.migration_fiches --apercu UAI    écrit à l'écran la fiche qui serait créée pour cet établissement

Les étapes suivantes (écriture, suppression des anciennes collections) sont séparées et demandent votre accord.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from datetime import date, datetime

from pydantic import ValidationError

from config import CONFIG
from outils import decideurs_mongo as mongo
from outils import numeros, referentiel
from outils.schema_fiche import SCHEMA_VERSION, valider

REGION = CONFIG["contrat"]["region_telephone"]


def _texte(x) -> str:
    if x is None:
        return ""
    return x.isoformat() if isinstance(x, (datetime, date)) else str(x)


def _liste(x) -> list:
    return list(x) if isinstance(x, (list, tuple, set)) else ([x] if x not in (None, "") else [])


def _valeur(x, source: str = "", date_lecture: str = "", telephone: bool = False) -> dict | None:
    """Une adresse, un numéro ou un lien -> une valeur sourcée. Un numéro est mis au format international s'il est valide (sinon gardé tel quel : rien n'est perdu)."""
    if isinstance(x, dict):
        valeur = str(x.get("adresse") or x.get("numero") or x.get("valeur") or x.get("url") or "").strip()
        d = x
    elif isinstance(x, str):
        valeur, d = x.strip(), {}
    else:
        return None
    if not valeur:
        return None
    if telephone:
        valeur = numeros.normaliser(valeur, REGION)[0] or valeur
    else:
        valeur = valeur.lower() if "@" in valeur else valeur
    return {"valeur": valeur, "type": _texte(d.get("type")), "libelle": _texte(d.get("libelle")), "source": _texte(d.get("source") or d.get("url") or source),
            "date_lecture": _texte(d.get("date") or d.get("date_lecture") or d.get("lu_le") or date_lecture)}


def _type_email(v: dict | None) -> dict | None:
    """Une adresse qui porte le code UAI de l'établissement (surveillant.0020050u@) est une boîte de service, jamais celle d'une personne : son type est corrigé pour que tout se lise de la même façon."""
    if v and mongo.est_generique({"type": v["type"], "adresse": v["valeur"]}):
        return {**v, "type": "générique ou fonction"}
    return v


def _sans_doublon(valeurs: list[dict | None]) -> list[dict]:
    vus, sortie = set(), []
    for v in valeurs:
        if v and v["valeur"] not in vus:
            vus.add(v["valeur"])
            sortie.append(v)
    return sortie


# ---------------------------------------------------------------------------
# Les cas : un format, les doublons exacts fusionnés
# ---------------------------------------------------------------------------
def _articles(c: dict) -> list[dict]:
    sources, titres, journaux = _liste(c.get("sources")), _liste(c.get("titres")), _liste(c.get("journaux"))
    alignes = len(titres) == len(sources)
    vus, sortie = set(), []
    for i, url in enumerate(sources):
        if url and url not in vus:
            vus.add(url)
            sortie.append({"url": str(url), "titre": _texte(titres[i]) if alignes else "", "journal": _texte(journaux[i]) if len(journaux) == len(sources) else ""})
    return sortie


def _cas(c: dict) -> dict:
    return {"categorie": _texte(c.get("categorie")), "classe": _texte(c.get("classe")), "date": _texte(c.get("date")), "date_premier": _texte(c.get("date_premier")),
            "date_collecte": _texte(c.get("date_collecte")), "faits": [str(f) for f in _liste(c.get("faits"))], "gravite": _texte(c.get("gravite")), "relation": _texte(c.get("relation")),
            "resume": _texte(c.get("resume")), "justification": _texte(c.get("justification")), "verification": _texte(c.get("verification")), "raison": _texte(c.get("raison")),
            "nb_journaux": int(c.get("nb_journaux") or 0), "journaux": [str(j) for j in _liste(c.get("journaux"))], "articles": _articles(c)}


def _cle_exacte(c: dict) -> tuple:
    return (c["categorie"], c["date"], c["classe"], tuple(sorted(c["faits"])))


def fusionner_cas(cas: list[dict]) -> tuple[list[dict], int]:
    """(les cas au format unique, nombre de doublons exacts fusionnés). Deux cas de même catégorie, date, classe et faits sont le même cas : leurs articles et leurs journaux sont réunis, rien n'est perdu."""
    groupes: dict[tuple, dict] = {}
    fusionnes = 0
    for brut in cas:
        c = _cas(brut)
        cle = _cle_exacte(c)
        if cle not in groupes:
            groupes[cle] = c
            continue
        fusionnes += 1
        g = groupes[cle]
        urls = {a["url"] for a in g["articles"]}
        g["articles"] += [a for a in c["articles"] if a["url"] not in urls]
        g["journaux"] = list(dict.fromkeys(g["journaux"] + c["journaux"]))
        g["nb_journaux"] = max(g["nb_journaux"], c["nb_journaux"], len(g["journaux"]))
        for champ in ("justification", "resume", "verification", "date_collecte"):
            g[champ] = g[champ] or c[champ]
    return sorted(groupes.values(), key=lambda c: c["date"], reverse=True), fusionnes


def a_examiner(cas: list[dict]) -> dict:
    """Ce qui peut être le même cas sans en être sûr : même mois et mêmes faits ; ou un article commun. Rien n'est fusionné, c'est à vous d'en décider."""
    par_mois = Counter((c["categorie"], c["date"][:7], tuple(sorted(c["faits"]))) for c in cas)
    proches = sum(1 for n in par_mois.values() if n > 1)
    partages = sum(1 for i in range(len(cas)) for j in range(i + 1, len(cas)) if {a["url"] for a in cas[i]["articles"]} & {a["url"] for a in cas[j]["articles"]})
    return {"proches": proches, "articles_partages": partages}


# ---------------------------------------------------------------------------
# Les personnes
# ---------------------------------------------------------------------------
def personne(d: dict) -> dict:
    sources = [{"url": _texte(s.get("url")), "date_lecture": _texte(s.get("date_lecture")), "date_page": _texte(s.get("date_page"))} for s in _liste(d.get("sources")) if isinstance(s, dict)]
    source, lu = (sources[0]["url"], sources[0]["date_lecture"]) if sources else ("", "")
    reseaux = {nom.lower(): v for nom, x in (d.get("reseaux") or {}).items() if (v := _valeur(x, source, lu))}
    return {"cle": d["cle"], "civilite": _texte(d.get("civilite")), "nom": _texte(d.get("nom")), "prenom": _texte(d.get("prenom")), "categorie": _texte(d.get("categorie")),
            "fonction": _texte(d.get("fonction_ecrite") or d.get("fonction")), "emails": _sans_doublon([_type_email(_valeur(x, source, lu)) for x in _liste(d.get("emails"))]),
            "telephones": _sans_doublon([_valeur(x, source, lu, True) for x in _liste(d.get("telephones"))]), "linkedin": _valeur(d.get("linkedin"), source, lu), "reseaux": reseaux,
            "sources": sources, "origine": _texte(d.get("origine")), "statut": _texte(d.get("statut")) or "actif", "verrouillee_a_la_main": bool(d.get("verrou_humain")),
            "premiere_vue": _texte(d.get("premier_passage")), "derniere_lecture": _texte(d.get("dernier_passage")), "passages_sans_trouver": int(d.get("passages_sans_trouver") or 0),
            "joignable": d.get("joignable") or {}, "historique": _liste(d.get("historique")), "odoo": {}}


# ---------------------------------------------------------------------------
# La fiche
# ---------------------------------------------------------------------------
def construire(uai: str, etab: dict, ancienne: dict | None, personnes: list[dict], comp: dict | None, suivi: dict | None, accroche: dict | None, message: dict | None, aujourdhui: str) -> tuple[dict, int]:
    """(la fiche au format unique, nombre de doublons de cas fusionnés). Lève ValidationError si un champ n'a pas le bon format."""
    ancienne = ancienne or {}
    ident = ancienne.get("etablissement") or {}
    c = etab.get("classification") or {}
    cas, fusionnes = fusionner_cas(etab.get("cas_harcelement") or [])
    lu = _texte((comp or {}).get("derniere_lecture"))
    officiel_email = _valeur({"valeur": ident.get("email_officiel") or etab.get("email"), "type": "officiel", "source": "liste officielle"})
    officiel_tel = _valeur({"valeur": ident.get("telephone_officiel") or etab.get("telephone"), "type": "officiel", "source": "liste officielle"}, telephone=True)
    brut = {}
    for nom, x in [*(ancienne.get("reseaux_sociaux") or {}).items(), *((comp or {}).get("reseaux") or {}).items()]:            # « Facebook » et « facebook » : un seul réseau, en minuscules
        if (v := _valeur(x, (comp or {}).get("site", ""), lu)):
            brut[str(nom).lower()] = v
    reseaux = brut
    adresses = [{"fonction": _texte(a.get("fonction")), "adresse": _texte(a.get("adresse")).lower(), "source": _texte(a.get("source")), "date_lecture": _texte(a.get("date") or a.get("date_lecture"))}
                for a in _liste(ancienne.get("adresses_fonction")) if isinstance(a, dict) and a.get("adresse")]
    odoo = ancienne.get("odoo") or {}
    fiche = {
        "uai": uai, "schema_version": SCHEMA_VERSION,
        "etablissement": {"nom": _texte(ident.get("nom") or etab.get("nom")), "type": _texte(ident.get("type") or etab.get("type")), "adresse": _texte(ident.get("adresse") or etab.get("adresse")),
                          "code_postal": _texte(ident.get("code_postal") or etab.get("code_postal")), "ville": _texte(ident.get("ville") or etab.get("ville")),
                          "departement": _texte(ident.get("departement") or etab.get("departement")), "code_pays": _texte(ident.get("code_pays")) or "FR",
                          "site_web": _texte(ident.get("site_web") or etab.get("site_web")),
                          "emails": _sans_doublon([officiel_email, *[_valeur(x, (comp or {}).get("site", ""), lu) for x in _liste((comp or {}).get("emails"))]]),
                          "telephones": _sans_doublon([officiel_tel, *[_valeur(x, (comp or {}).get("site", ""), lu, True) for x in _liste((comp or {}).get("telephones"))]]),
                          "reseaux": reseaux, "adresses_fonction": adresses},
        "classement": {"statut": _texte(c.get("statut")) or "froid", "classe": _texte(c.get("classe")), "score": c.get("score"), "justification": _texte(c.get("justification")),
                       "date_fait": _texte(c.get("date_fait")), "sources": [str(s) for s in _liste(c.get("sources"))], "cas": cas},
        "a1b": ({k: suivi.get(k, d) for k, d in (("statut", ""), ("premier_passage", ""), ("dernier_passage", ""), ("tentatives", 0), ("prochain_essai", ""), ("site_lu", False), ("recherche_web", False),
                                                ("motif", ""))} if suivi else None),
        "accroche": ({"classe": accroche.get("classe"), "preuve": _texte(accroche.get("preuve")), "page": _texte(accroche.get("page")), "pages_lues": int(accroche.get("pages_lues") or 0),
                      "motif": _texte(accroche.get("motif")), "tentatives": int(accroche.get("tentatives") or 0), "lu_le": _texte(accroche.get("lu_le"))} if accroche else None),
        "personnes": personnes,
        "message": ({"statut": message["statut"], "version": message["version"], "destinataire": message.get("destinataire") or {}, "objet": message.get("objet", ""), "corps": message.get("corps", ""),
                     "mention_incident": bool(message.get("mention_incident")), "motif_incident": _texte(message.get("motif_incident")), "accroche": message.get("accroche"),
                     "controle": message.get("controle") or {}, "verrouille_a_la_main": bool(message.get("verrou_humain")), "a_revoir": bool(message.get("a_revoir")),
                     "motif_revision": _texte(message.get("motif_revision")), "entrees": message.get("entrees") or {}, "entrees_hash": _texte(message.get("entrees_hash")),
                     "historique": _liste(message.get("historique")), "cree_le": _texte(message.get("cree_le")), "modifie_le": _texte(message.get("modifie_le")),
                     "valide_le": _texte(message.get("valide_le")) or None, "odoo": message.get("odoo") or {}} if message else None),
        "odoo": {"synchronise": bool(odoo.get("synchronise")), "synchronise_le": _texte(odoo.get("synchronise_le")) or None, "empreinte_synchronisee": odoo.get("empreinte_synchronisee"),
                 "partner_id": odoo.get("partner_id"), "a_synchroniser": bool(ancienne.get("a_synchroniser"))},
        "mis_a_jour_le": aujourdhui}
    return valider(fiche), fusionnes


def planifier(col, base, aujourdhui: str | None = None) -> dict:
    """Construit TOUTES les fiches en mémoire (lecture seule). {fiches: {uai: fiche}, stats, a_examiner: {uai: {...}}, erreurs: {uai: message}}."""
    aujourdhui = aujourdhui or date.today().isoformat()
    anciennes = {d["uai"]: d for d in base[mongo.FICHES].find({}, {"_id": 0})}
    chauds = {d["_id"]: d for d in col.find({"classification.statut": "chaud"})}
    uais = sorted(set(chauds) | set(anciennes))
    par_uai: dict[str, list[dict]] = defaultdict(list)
    stats = Counter()
    deja = set()
    for d in base[mongo.DECIDEURS].find({}, {"_id": 0}):
        par_uai[d["uai"]].append(personne(d))
        deja.add(d["cle"])
        stats["personnes_decideurs"] += 1
    for d in base[mongo.A_VERIFIER].find({}, {"_id": 0}):
        if d.get("refuse"):
            stats["personnes_refusees_non_migrees"] += 1
        elif d["cle"] not in deja:
            par_uai[d["uai"]].append(personne(d))
            stats["personnes_a_verifier"] += 1
    comp = {d["uai"]: d for d in base[mongo.COMPLEMENTS].find({}, {"_id": 0})}
    suivi = {d["uai"]: d for d in base[mongo.SUIVI].find({}, {"_id": 0})}
    accroches = {d["uai"]: d for d in base[mongo.ACCROCHES].find({}, {"_id": 0})}
    messages = {d["uai"]: d for d in base[mongo.MESSAGES].find({}, {"_id": 0})}
    fiches, erreurs, examiner = {}, {}, {}
    for uai in uais:
        etab = chauds.get(uai) or col.find_one({"_id": uai}) or {}
        try:
            fiche, fusionnes = construire(uai, etab, anciennes.get(uai), par_uai.get(uai, []), comp.get(uai), suivi.get(uai), accroches.get(uai), messages.get(uai), aujourdhui)
        except ValidationError as e:
            erreurs[uai] = f"{e.error_count()} erreur(s) de format : " + "; ".join(f"{'.'.join(map(str, err['loc']))} ({err['type']})" for err in e.errors()[:3])
            continue
        fiches[uai] = fiche
        stats["doublons_fusionnes"] += fusionnes
        stats["cas"] += len(fiche["classement"]["cas"])
        stats["articles"] += sum(len(c["articles"]) for c in fiche["classement"]["cas"])
        stats["personnes"] += len(fiche["personnes"])
        stats["messages"] += int(fiche["message"] is not None)
        stats["accroches"] += int(fiche["accroche"] is not None)
        stats["suivis_a1b"] += int(fiche["a1b"] is not None)
        stats["avec_email_etablissement"] += int(bool(fiche["etablissement"]["emails"]))
        stats["avec_telephone_etablissement"] += int(bool(fiche["etablissement"]["telephones"]))
        autres = a_examiner(fiche["classement"]["cas"])
        if autres["proches"] or autres["articles_partages"]:
            examiner[uai] = autres
    stats["personnes_sans_fiche"] = sum(len(v) for u, v in par_uai.items() if u not in fiches)
    stats["chauds_sans_fiche_avant"] = sum(1 for u in chauds if u not in anciennes)
    return {"fiches": fiches, "stats": stats, "a_examiner": examiner, "erreurs": erreurs, "anciennes": len(anciennes)}


def texte(plan: dict) -> str:
    s = plan["stats"]
    lignes = ["MIGRATION VERS LA FICHE UNIQUE – SIMULATION : rien n'a été écrit · totaux seulement, aucun nom",
              f"  Fiches qui seraient créées ou refaites : {len(plan['fiches'])} (dont {s['chauds_sans_fiche_avant']} Chauds qui n'avaient pas encore de fiche)",
              f"  Personnes : {s['personnes']} (venues de decideurs : {s['personnes_decideurs']} · de decideurs_a_verifier : {s['personnes_a_verifier']}) · "
              f"refusées à la main, NON migrées : {s['personnes_refusees_non_migrees']} · sans fiche d'établissement : {s['personnes_sans_fiche']}",
              f"  Cas : {s['cas']} · articles : {s['articles']} · doublons exacts de cas fusionnés (tous les articles gardés) : {s['doublons_fusionnes']}",
              f"  Messages : {s['messages']} · accroches : {s['accroches']} · suivis A1b : {s['suivis_a1b']}",
              f"  Établissements avec un email : {s['avec_email_etablissement']} · avec un téléphone : {s['avec_telephone_etablissement']}",
              f"  À EXAMINER (non fusionnés) : {len(plan['a_examiner'])} établissement(s) avec des cas proches ou des cas qui partagent un article : "
              f"{sum(v['proches'] for v in plan['a_examiner'].values())} groupe(s) de cas proches, {sum(v['articles_partages'] for v in plan['a_examiner'].values())} paire(s) à article commun"]
    if plan["erreurs"]:
        lignes.append(f"  ERREURS DE FORMAT : {len(plan['erreurs'])} fiche(s) refusée(s) : " + " | ".join(f"{u} : {m}" for u, m in list(plan["erreurs"].items())[:5]))
    else:
        lignes.append("  Format : toutes les fiches respectent le format unique.")
    lignes.append("  Prochaine étape (avec votre accord) : sauvegarde complète, puis écriture des fiches ; les anciennes collections ne sont pas touchées.")
    return "\n".join(lignes)


def main() -> None:
    p = argparse.ArgumentParser(description="Simulation de la migration vers la fiche unique (lecture seule).")
    p.add_argument("--apercu", metavar="UAI", help="écrit à l'écran la fiche qui serait créée (contient des noms)")
    a = p.parse_args()
    plan = planifier(referentiel.collection(), referentiel._base())
    if a.apercu:
        fiche = plan["fiches"].get(a.apercu.strip().upper())
        print(json.dumps(fiche, ensure_ascii=False, indent=2) if fiche else f"Aucune fiche pour {a.apercu} ({plan['erreurs'].get(a.apercu.strip().upper(), 'pas un Chaud et pas de fiche')}).")
        return
    print(texte(plan))


if __name__ == "__main__":
    main()
