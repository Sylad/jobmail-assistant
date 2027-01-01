# Connaissances du projet

- Dans cette copie, frontend/node_modules pointe vers le dépôt réel et contient les anciennes versions. Utiliser npm --prefix frontend ls --package-lock-only pour contrôler le lot. (L28, 2026-12-30)
- la CI clone sans historique complet. Le test L28 compare donc les versions au verrou de référence conservé dans `tests/fixtures/l28-verrou-avant.json`. (L28, 2026-12-30)
- tests/test_failles_l28.py:155,173 impose minimatch 10 sous SonarJS et interdit toute montée majeure depuis le verrou de référence, même après suppression d’une copie imbriquée. (L18, 2027-01-01)
- sur Big-Blue, le `ruff` du PATH est en 0.17.6 : `cadence analyse` y sort en code 2 sans nommer de fichier ; `ruff format --check --no-cache --output-format concise .` liste les 55 fichiers. (L18, 2027-01-01)
- le test `_ruff_017_is_told` accepte « à venir » même après livraison du correctif, car il vérifie uniquement la rédaction. (L32, 2027-01-01)
- le test de rédaction exige désormais un préfixe de 7 à 40 caractères du commit Cadence `815a0f88e2820834c3f3edbd687933ab7ea8ff67`. (L32, 2027-01-01)
