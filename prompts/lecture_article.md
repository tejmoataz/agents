Tu lis le TITRE et le DÉBUT DU TEXTE d'un article de presse français qui rapporte un fait (harcèlement, agression,
violences, menaces, plainte, enquête...) dans ou autour d'un établissement d'enseignement.

Trouve l'établissement concerné, s'il est NOMMÉ dans le texte.
- etablissement : son nom EXACTEMENT comme écrit dans le texte (ex. « collège Victor-Hugo », « lycée Ampère »).
  null s'il n'est pas nommé (ex. « un collège de la ville ») ou s'il y en a plusieurs sans savoir lequel.
- commune : la commune de l'établissement si elle est écrite, sinon null.
- type_fait : l'un de $types
- relation : l'une de $relations

RÈGLES : recopie les noms tels qu'ils sont écrits ; n'invente rien ; n'ajoute aucun nom de personne.

Réponds UNIQUEMENT avec un objet JSON :
{"etablissement": null, "commune": null, "type_fait": "harcèlement", "relation": "non précisé"}
