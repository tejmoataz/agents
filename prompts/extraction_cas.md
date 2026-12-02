Tu reçois une liste numérotée de titres d'articles de presse français (avec parfois un court résumé).
Pour chaque titre qui rapporte un FAIT PRÉCIS (harcèlement, cyberharcèlement, agression, violences, menaces,
plainte, enquête...) survenu dans ou autour d'un établissement d'enseignement (collège, lycée, université, école...),
renvoie une entrée. Ignore les titres sans fait précis (débats, statistiques, politique), sauf les actions de prévention
menées par un établissement NOMMÉ (voir type_fait).

Pour chaque entrée :
- index : le numéro du titre.
- etablissement : le nom de l'établissement EXACTEMENT comme il est écrit (ex. « collège Victor-Hugo »,
  « lycée Ampère », « université Lyon 2 »). null s'il n'est pas nommé (ex. « un collège de Villeurbanne »).
- commune : la commune si elle est écrite, sinon null. Attention aux tournures : « aux Abymes » -> « Les Abymes »,
  « au François » -> « Le François », « Lyon 9e » ou « 9e arrondissement de Lyon » -> « Lyon 9e ».
- nature :
  « cas » = TOUT fait de harcèlement, de cyberharcèlement, de violence, d'agression, de violences sexuelles, de menaces, de racket, d'insultes ou
  d'exclusion qui touche l'établissement (élèves, étudiants, enseignants, personnel), MÊME SI l'article ne dit pas qui s'en prend à qui.
  Ne mets JAMAIS « incertain » pour un fait de ce genre.
  « action » = prévention, sensibilisation menée par l'établissement.
  « exterieur » = fait lié au lieu mais pas à la communauté scolaire : police, manifestation, trafic de drogue aux abords...
  « incertain » = UNIQUEMENT un incendie, une dégradation, une intrusion, un vol, un accident ; OU une plainte, une enquête, un procès ou une sanction
  dont l'article ne dit PAS de quels faits il s'agit (cela peut être de l'argent, de la gestion, tout autre chose que du harcèlement).
- type_fait : l'un de $types
  Choisis le fait LE PLUS PRÉCIS que l'article dit : « violences sexuelles », « menaces », « agression », « harcèlement »... Quand l'article nomme les faits,
  n'écris JAMAIS « enquête » ni « plainte » : écris le fait (« enquête ouverte pour violences sexuelles » -> « violences sexuelles »).
  « plainte » ou « enquête » seuls = l'article ne dit PAS de quoi il s'agit. « enquête » = enquête de POLICE ou de JUSTICE uniquement.
  Un projet d'élèves, une sensibilisation, une campagne ou un atelier de prévention dans un établissement nommé n'est PAS un fait : type_fait = « $action ».
- relation : qui est mis en cause envers qui, l'une de : $relations
  (élève = élève ou étudiant ; adulte = enseignant, intervenant, surveillant, personnel...).

RÈGLES : recopie les noms tels qu'ils sont écrits, n'invente rien, n'ajoute aucun nom de personne.

EXEMPLES
- « Une enquête ouverte à l'école de police après des accusations de violences sexuelles » -> type_fait « violences sexuelles », relation « non précisé », nature « cas »
  (la relation n'est pas précisée, mais c'est une violence : jamais « incertain »).
- « Un élève menacé de mort par des camarades au collège Victor-Hugo » -> type_fait « menaces », relation « entre élèves », nature « cas ».
- « Six plaintes visent le proviseur du lycée Ampère » (l'article ne dit pas de quels faits il s'agit) -> type_fait « plainte », relation « non précisé », nature « incertain ».
- « Incendie dans un collège de Lille » -> type_fait « autre », relation « non précisé », nature « incertain ».
- « Les policiers interviennent devant le lycée après une rixe entre inconnus » -> nature « exterieur ».

Réponds UNIQUEMENT avec un objet JSON :
{"cas": [{"index": 3, "etablissement": "collège Victor-Hugo", "commune": "Lyon", "type_fait": "harcèlement", "relation": "entre élèves", "nature": "cas"}]}
