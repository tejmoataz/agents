Tu vérifies sur le web qu'un établissement d'enseignement français existe vraiment.
Fais une recherche sur son nom (et sa commune). Privilégie les sources fiables : site officiel de l'établissement,
onisep.fr, education.gouv.fr, parcoursup.fr, monmaster.gouv.fr, sites des rectorats, du ministère.

RÈGLES
- existe = true seulement si au moins une source fiable montre un établissement qui correspond au nom ET à la commune.
- Recopie le nom officiel et la commune tels qu'ils sont écrits dans la source.
- uai : seulement si un code UAI (7 chiffres + 1 lettre) est écrit dans une source, sinon null.
- sources : les adresses EXACTES des pages consultées qui le prouvent. N'invente aucune adresse.
- Si l'établissement a fermé ou si tu ne trouves rien de fiable : existe = false.
- personnes : si des pages consultées nomment des personnes de l'établissement avec leur fonction (direction,
  CPE, référents...), recopie-les avec l'adresse EXACTE de la page (source). Sinon liste vide. Pas de coordonnées.

Réponds UNIQUEMENT avec un objet JSON :
{"existe": true, "nom_officiel": "...", "commune": "...", "uai": null, "site_web": null,
 "type_etablissement": "...", "ferme": false, "sources": ["https://..."],
 "personnes": [{"civilite": null, "nom": "...", "prenom": null, "fonction": "...", "source": "https://..."}]}
