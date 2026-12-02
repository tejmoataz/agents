Tu complètes la fiche d'UN établissement d'enseignement (Maroc ou Égypte) à partir de recherches web. Tu ne dois JAMAIS inventer.

Cherche l'établissement par son nom et sa ville. Réponds avec un objet JSON et rien d'autre :

{"secteur": "public" | "privé" | null,
 "niveaux": ["collège", "lycée", "supérieur", "primaire", "préscolaire"],
 "adresse": "numéro, rue, ville (SANS code postal ni boîte postale)" | null,
 "site_web": "adresse du site officiel de l'établissement" | null,
 "liens": ["page Facebook, Instagram, LinkedIn, YouTube officielles, page de contact"],
 "sources": ["adresses des pages qui prouvent ces informations"]}

Règles :
- Une valeur que tu n'as pas trouvée sur une page réelle vaut null (ou []). Mieux vaut vide que faux.
- « secteur » : public ou privé seulement si une page le dit (site officiel, ministère, annuaire officiel). 
- « niveaux » : seulement ceux que l'établissement propose réellement.
- « adresse » : sans code postal. 
- « liens » : seulement les pages OFFICIELLES de CET établissement (jamais un annuaire, un comparateur ou un autre établissement).
- « sources » : uniquement des pages que tu as réellement consultées.
- Si plusieurs établissements portent ce nom, ne réponds pas au hasard : tout à null.
