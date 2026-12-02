# =====================================================================
# Démonstration des agents NetEthic : A1a, A3 et A2
# Lancer depuis le dossier du projet, avec l'environnement (netethic) actif :
#   powershell -ExecutionPolicy Bypass -File .\demo.ps1
# À chaque étape : le script affiche ce qu'il faut dire, attend Entrée, lance la commande.
# =====================================================================

function Etape($numero, $titre, $dire, $commande, $consigne = "") {
    Write-Host ""
    Write-Host "==================================================================" -ForegroundColor DarkCyan
    Write-Host " ÉTAPE $numero : $titre" -ForegroundColor Cyan
    Write-Host "==================================================================" -ForegroundColor DarkCyan
    Write-Host " À dire : $dire" -ForegroundColor Yellow
    if ($consigne) { Write-Host " À faire : $consigne" -ForegroundColor Green }
    Write-Host " Commande : $commande" -ForegroundColor Gray
    Read-Host " Appuyez sur Entrée pour lancer" | Out-Null
    Invoke-Expression $commande
    Read-Host "`n Appuyez sur Entrée pour passer à la suite" | Out-Null
}

Clear-Host
Write-Host "Démonstration : agents IA de prospection NetEthic (A1a, A3, A2)" -ForegroundColor Cyan

Etape 1 "Les connexions" `
  "Les connexions sont OK : la base des établissements, Odoo et Claude, le modèle d'IA du projet." `
  "python test_connexions.py"

Etape 2 "A1a – mise à jour du référentiel (simulation)" `
  "A1a télécharge les 5 sources officielles et compare avec la base. Il ne change que ce qui a vraiment changé. En simulation, rien n'est écrit." `
  "python -m agents.a1a --mise-a-jour --simulation"

Etape 3 "A1a – les sites officiels" `
  "Il connaît le site officiel de 100 % du supérieur et d'environ 75 % des collèges et lycées." `
  "python -m agents.a1a --liens"

Etape 4 "A1a – vérifier une liste en langage naturel" `
  "On lui donne une liste, même avec des sigles ou des fautes : il retrouve les établissements, sans rien inventer." `
  "python -m agents.a1a" `
  "Taper : Vérifie le fichier exemples/test_etablissements.xlsx   puis : quitter"

Etape 5 "A3 – tests automatiques" `
  "Les tests vérifient la création, la mise à jour, et l'absence de doublon dans Odoo." `
  "python -m tests.test_a3"

Etape 6 "A3 – Odoo en langage naturel" `
  "Il cherche toujours avant de créer, demande confirmation avant d'écrire, et refuse le hors-sujet." `
  "python -m agents.a3" `
  "Taper, une phrase à la fois : 1) Cherche le lycée Victor Hugo dans le CRM  2) Ajoute le Lycée La Martinière Duchère, Lyon, comme établissement Chaud  3) Quelle est la météo à Lyon ?  puis : quitter. Montrer la carte dans Odoo."

Etape 7 "A2 – fiche d'un établissement" `
  "Un nom suffit : statut, articles, justification. Puis il cherche seulement les nouveautés depuis la dernière vérification. C'est le besoin exprimé par Baya." `
  "python -m agents.a2 --etablissement 'Lycée La Martinière Duchère, Lyon' --simulation"

Etape 8 "A2 – le fichier Excel des résultats" `
  "Le résultat de la France : 4 onglets (Résumé, Chauds, Tièdes, À vérifier), une ligne par établissement, tous ses articles en lien." `
  "Get-ChildItem donnees\exports\A2_*.xlsx | Sort-Object LastWriteTime | Select-Object -Last 1 | Invoke-Item"

Write-Host ""
Write-Host "Fin de la démonstration." -ForegroundColor Cyan
Write-Host "À dire : A1a, A2 et A3 fonctionnent. La collecte complète est en cours. Prochaine étape : A1b, les personnes à contacter." -ForegroundColor Yellow
