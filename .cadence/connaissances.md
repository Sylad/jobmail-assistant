# Connaissances du projet

- Dans cette copie, frontend/node_modules pointe vers le dépôt réel et contient les anciennes versions. Utiliser npm --prefix frontend ls --package-lock-only pour contrôler le lot. (L28, 2026-12-30)
- la CI clone sans historique complet. Le test L28 compare donc les versions au verrou de référence conservé dans `tests/fixtures/l28-verrou-avant.json`. (L28, 2026-12-30)
