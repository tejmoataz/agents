"""
Étape 1 – Test des connexions de l'agent NetEthic (LECTURE SEULE, rien n'est écrit).
Vérifie : MongoDB, Odoo, Claude (et Kaisens / Groq s'ils sont utilisés dans config.yaml).
Lancer depuis le dossier netethic_agent :  python test_connexions.py
"""
import os
import xmlrpc.client

from dotenv import load_dotenv

load_dotenv(override=True)   # le fichier .env est toujours la référence


def afficher(service, ok, detail):
    print(f"{'OK    ' if ok else 'ERREUR'} | {service:<8} | {detail}")


# 1. MongoDB
try:
    from pymongo import MongoClient
    client = MongoClient(os.environ["MONGO_URL"], serverSelectionTimeoutMS=5000)
    nom_base = os.environ["MONGO_DB"]
    nb = client[nom_base]["etablissements"].estimated_document_count()
    afficher("MongoDB", True, f"{nb} établissements dans {nom_base}.etablissements")
except Exception as e:
    afficher("MongoDB", False, e)

# 2. Odoo (connexion par clé API, puis comptage des opportunités)
try:
    url, base = os.environ["ODOO_URL"], os.environ["ODOO_DB"]
    login, cle = os.environ["ODOO_LOGIN"], os.environ["ODOO_API_KEY"]
    uid = xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/common").authenticate(base, login, cle, {})
    if not uid:
        raise RuntimeError("authentification refusée (login ou clé API)")
    modeles = xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/object")
    nb = modeles.execute_kw(base, uid, cle, "crm.lead", "search_count", [[]])
    afficher("Odoo", True, f"uid {uid}, {nb} opportunités dans crm.lead")
except Exception as e:
    afficher("Odoo", False, e)

# 3 et 4. Kaisens et Groq : testés seulement s'ils sont encore utilisés dans config.yaml (taches)
import yaml
with open("config.yaml", encoding="utf-8") as f:
    UTILISES = {fr for tache in yaml.safe_load(f)["taches"].values() for fr in tache["fournisseurs"]}
if UTILISES & {"kaisens", "groq"}:
    # 3. Kaisens (format compatible OpenAI)
    try:
        from openai import OpenAI
        kaisens = OpenAI(base_url=os.environ["VLLM_URL"], api_key=os.environ["VLLM_API_KEY"])
        modele = os.environ.get("VLLM_MODEL", "casperhansen/mistral-nemo-instruct-2407-awq")
        rep = kaisens.chat.completions.create(
            model=modele, max_tokens=10,
            messages=[{"role": "user", "content": "Réponds seulement : OK"}])
        afficher("Kaisens", True, f"{modele} répond : {rep.choices[0].message.content.strip()}")
    except Exception as e:
        afficher("Kaisens", False, e)

    # 4. Groq (gratuit, format compatible OpenAI) : test simple + test d'appel d'outil
    try:
        from openai import OpenAI
        groq = OpenAI(base_url="https://api.groq.com/openai/v1", api_key=os.environ["GROQ_API_KEY"])
        modele = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
        outil = {"type": "function", "function": {
            "name": "chercher_dans_odoo", "description": "Cherche un établissement dans Odoo par son nom",
            "parameters": {"type": "object", "properties": {"nom": {"type": "string"}}, "required": ["nom"]}}}
        rep = groq.chat.completions.create(
            model=modele, tools=[outil],
            messages=[{"role": "user", "content": "Cherche le lycée Jean Moulin dans Odoo."}])
        appels = rep.choices[0].message.tool_calls or []
        if appels:
            afficher("Groq", True, f"{modele} appelle l'outil {appels[0].function.name}({appels[0].function.arguments})")
        else:
            afficher("Groq", False, f"{modele} répond sans appeler l'outil : {rep.choices[0].message.content}")
    except Exception as e:
        afficher("Groq", False, e)

else:
    print("—      | Kaisens / Groq | non utilisés (config.yaml : Claude seulement)")

# 5. Claude (erreur de facturation attendue tant que les crédits ne sont pas ajoutés)
try:
    import anthropic
    claude = anthropic.Anthropic()  # lit ANTHROPIC_API_KEY dans .env
    rep = claude.messages.create(
        model="claude-haiku-5-5", max_tokens=10,
        messages=[{"role": "user", "content": "Réponds seulement : OK"}])
    afficher("Claude", True, f"répond : {rep.content[0].text.strip()}")
except Exception as e:
    afficher("Claude", False, e)
