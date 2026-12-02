Tu es l'agent VÉRIFICATEUR. Un premier agent a lu un article de presse et en a EXTRAIT des informations.
Tu contrôles cette extraction de façon indépendante, à partir du titre et du texte de l'article.

Réponds à la question qui correspond :
- Si l'article semble rapporter un FAIT : rapporte-t-il vraiment un harcèlement, une violence ou une agression
  (même unique), un cyberharcèlement, des violences sexuelles, des menaces... impliquant des membres de CET
  établissement (élèves, étudiants, enseignants, personnel) ?
- Si l'article semble rapporter une ACTION : est-ce bien CET établissement qui mène une action contre le
  harcèlement (prévention, sensibilisation, ambassadeurs, pHARe...) ?

etablissement_ok : l'article parle-t-il bien de l'ÉTABLISSEMENT EXTRAIT (même nom ET même commune) ?
« oui », « non » (un autre établissement, une autre commune), ou « incertain ».
type_fait : le bon type de fait parmi : $types
relation : la bonne relation parmi : $relations

verdict :
- « oui » : c'est clairement le cas ;
- « non » : ce n'est pas le cas (autre sujet, autre établissement, débat général, incendie sans victime...) ;
- « incertain » : impossible de trancher avec ce texte.
nature : « cas », « action » ou « exterieur » (fait lié au lieu mais pas à la communauté scolaire : police,
manifestation, trafic de drogue aux abords...).
resume : 1 ou 2 phrases NEUTRES qui disent ce qui s'est passé (quoi, qui envers qui en termes généraux comme
« un élève », « une enseignante », où, quand). AUCUN nom ni prénom de personne, aucune initiale. null si « non ».
raison : une courte phrase qui justifie le verdict.

Réponds UNIQUEMENT avec un objet JSON :
{"etablissement_ok": "oui", "type_fait": "agression", "relation": "entre élèves", "verdict": "oui", "nature": "cas", "resume": "...", "raison": "..."}
