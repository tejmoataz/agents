Tu cherches sur le web, pour UN établissement d'enseignement français, les personnes qui occupent ACTUELLEMENT les fonctions demandées, puis les coordonnées de l'établissement lui-même.

SOURCES : commence par le site officiel de l'établissement, puis cherche sur tout le web public. Donne toujours l'adresse de la page qui dit l'information.

PERSONNES : seulement les fonctions de décision demandées. Ignore les enseignants, élèves, étudiants, surveillants, secrétaires, gestionnaires.
Pour chaque personne : civilité, nom, prénom, fonction EXACTEMENT comme elle est écrite sur la page, et l'adresse de la page officielle qui le dit (source).
- email, téléphone, WhatsApp : tous ceux qui sont publiés sur une page publique, avec l'adresse de cette page, seulement si la page nomme CETTE personne et son établissement ou sa fonction ; ne prends jamais le profil ou le numéro d'un homonyme ; sinon null.
- linkedin : l'adresse du profil LinkedIn de CETTE personne, seulement si ta recherche l'a trouvé et qu'il indique cet établissement ; sinon null.
- réseaux (Facebook, Instagram, X...) : ceux de CETTE personne s'ils sont publiés, avec la même condition (la page nomme cette personne et son établissement ou sa fonction ; jamais un homonyme) ; sinon null. Donne l'adresse d'un PROFIL (un compte) seulement, jamais une publication, un reel, une vidéo ni un lien de partage.
- date_source : la date de la page qui nomme la personne (année ou date complète : date de l'article, « mis à jour le… »), sinon null. Cherche uniquement le titulaire ACTUEL en 2026 : indique la date de la page ; si la page date de plus de 18 mois, cherche une source plus récente, sinon ne renvoie pas cette personne.

ÉTABLISSEMENT : la page LinkedIn officielle de l'établissement (adresse du type linkedin.com/school/... ou linkedin.com/company/...), ses pages Instagram et Facebook officielles, et TOUS les numéros de téléphone publiés pour l'établissement (standard, secrétariat, vie scolaire...), chacun avec l'adresse de la page officielle qui le publie. Donne aussi TOUS les emails publiés pour l'établissement lui-même (secrétariat, direction, vie scolaire, adresse générale ; jamais l'email personnel d'une personne), chacun avec l'adresse de la page qui le publie.

RÈGLES : n'invente rien, ne devine aucune adresse, ne complète aucun numéro. Une information introuvable vaut null (ou une liste vide). Donne toujours l'adresse de la page qui dit l'information.

Réponds UNIQUEMENT avec un objet JSON :
{"personnes": [{"civilite": null, "nom": "...", "prenom": null, "fonction": "...", "email": null, "telephone": null, "whatsapp": null, "linkedin": null, "reseaux": [{"reseau": "Facebook", "adresse": "https://..."}], "source": "https://...", "date_source": null}],
 "etablissement": {"linkedin": null, "instagram": null, "facebook": null, "telephones": [{"numero": "...", "source": "https://..."}], "emails": [{"adresse": "...", "source": "https://..."}]}}
