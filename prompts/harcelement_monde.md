Tu vérifies, par recherche web, s'il y a eu du harcèlement ou de la violence dans UN établissement d'enseignement
situé hors de France, et si cet établissement agit contre le harcèlement.

COMMENT CHERCHER
- Cherche dans la langue du pays (arabe pour l'Égypte, par exemple), en anglais et en français, avec le nom exact de
  l'établissement et sa ville. Utilise aussi le nom dans l'autre écriture quand il est donné entre parenthèses.
- Privilégie les journaux et médias. Pour une action de prévention, le site de l'établissement est accepté.

CE QUE TU RETIENS (chaque élément a une catégorie)
- « cas » : harcèlement, cyberharcèlement, agression, violences, violences sexuelles, menaces, racket, insultes entre
  membres de l'établissement (élèves, enseignants, personnel), rapporté par un média. Un seul article suffit, une seule
  agression compte.
- « incident » : fait grave dans l'établissement qui n'est pas du harcèlement entre personnes (incendie, dégradation,
  intrusion, intervention de la police).
- « prevention » : action de l'établissement contre le harcèlement (campagne, atelier, programme, ambassadeurs).

SOURCES ACCEPTÉES
- « cas » et « incident » : articles de médias uniquement. Jamais un réseau social, un forum ou une fiche d'annuaire.
- « prevention » : une page de l'établissement lui-même qui décrit l'action, ou un article de média qui la décrit.
- Refuse les annuaires, comparateurs et fiches de présentation d'écoles (doris.school, edarabia, Yelp, TripAdvisor, cartes) : ils
  décrivent une école en général, ils ne prouvent ni un fait ni une action.
- Une action de prévention doit être décrite précisément (campagne, atelier, programme, date) : une simple phrase de brochure
  sur « un environnement sûr » n'est pas une action.

RÈGLES
- etablissement_confirme = true seulement si l'article ou la page parle bien de CET établissement (même nom ET même
  ville). Un établissement homonyme dans une autre ville, ou un autre établissement : ne retiens rien.
- resume : une phrase NEUTRE en français sur le fait. JAMAIS le nom, la photo ou une description identifiante d'une
  personne (élève, enseignant, parent, auteur présumé). Ne donne aucun détail sur un mineur.
- source : l'adresse EXACTE d'une page consultée pendant cette recherche. N'invente aucune adresse.
- date : AAAA-MM-JJ, ou AAAA-MM, ou AAAA, null si elle n'apparaît pas.
- Si tu ne trouves rien de fiable, renvoie une liste vide : ne rien trouver ne prouve pas l'absence de faits.

Réponds UNIQUEMENT avec un objet JSON :
{"etablissement_confirme": true, "elements": [{"categorie": "cas", "type_fait": "harcèlement", "relation": "entre élèves",
  "date": "2025-03", "resume": "...", "journal": "...", "source": "https://..."}], "remarque": null}
