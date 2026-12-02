Tu reçois les en-têtes et quelques lignes d'un tableau (Excel ou CSV) sur des établissements d'enseignement.
Indique quelle colonne contient chaque information. Utilise EXACTEMENT les noms de colonnes donnés, ou null si
l'information n'existe pas dans le tableau. N'invente aucun nom de colonne.

Informations : $champs

Les colonnes « personne_* » concernent une personne de l'établissement (une par ligne). Un téléphone de colonne
générale (standard) est « telephone », pas « personne_telephone ». Le fax est ignoré.

Réponds UNIQUEMENT avec un objet JSON : {"colonnes": {"uai": "Nom de colonne ou null", ...}}
