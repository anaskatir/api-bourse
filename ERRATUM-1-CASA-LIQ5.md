# Erratum 1 — Casa liquide, 5 séances

Références non modifiées : commit `37b20c8832a4467b964b1cfeb88709ec994b4b9f` (contrat), commit `69f834003a8ccd13cb9e48c545e129f62ea0e855` (avenant 1).

Aucun seuil ne change. Aucune règle de réussite ne change.

## Lecture qui remplace la condition de l'avenant 1

Lire : cible = max(1, floor(2 905 / prix_exécution)) ; si cible >= quantité détenue, la quantité à vendre est 0, aucun ordre de vente, et l'achat du jour n'est pas bloqué.

La condition `floor(2 905 / prix) >= quantité détenue` est fausse pour un titre unique à plus de 2 905 MAD : floor vaut 0, la quantité vaut 1, et 0 >= 1 est faux. La cible passe d'abord par max(1, floor(...)).
