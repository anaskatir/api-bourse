# Avenant 1 — Casa liquide, 5 séances

Référence scellée, non modifiée : commit `37b20c8832a4467b964b1cfeb88709ec994b4b9f`, tag `preengagement-casaliq5-v1`, fichier `PREENGAGEMENT-CASA-LIQ5.md`.

Cet avenant ne change aucun seuil (3 %, 20, 5, 2 905 MAD, 0,5 point, 25 épisodes, 3/4) ni aucune règle de réussite.

## Trim qui ne vend rien

Un trim qui ne vend aucun titre (cible = quantité détenue) n'est pas un trim et ne bloque pas l'achat du jour.

Précision d'implémentation du §6 : si `floor(2 905 / prix_exécution) ≥ quantité détenue`, la quantité à vendre est 0. On n'écrit pas d'ordre de vente, et l'interdiction d'achat du jour ne s'applique pas.
