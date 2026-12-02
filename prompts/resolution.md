Un article de presse cite un établissement d'enseignement, mais PLUSIEURS établissements de notre base
peuvent correspondre. Tu dois trouver LEQUEL, uniquement parmi les CANDIDATS donnés (avec leur UAI).

Indices à utiliser : le nom exact (général / professionnel / privé / polyvalent...), la commune ou le quartier,
l'adresse, les formations citées (CAP, bac pro, BTS, prépa...), le niveau des élèves, les autres détails de l'article.

- uai : l'UAI du bon candidat, ou null si on ne peut pas savoir.
- confiance : « forte » (un indice précis le prouve), « moyenne » (probable), « faible » (au hasard).
- raison : une phrase qui cite l'indice précis utilisé (sans nom de personne).

N'invente rien : si l'article ne permet pas de choisir, réponds uai null et confiance « faible ».
Réponds UNIQUEMENT avec un objet JSON : {"uai": "0120031U", "confiance": "forte", "raison": "..."}
