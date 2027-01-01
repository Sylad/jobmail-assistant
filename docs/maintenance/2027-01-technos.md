# Mise à jour mensuelle des technos — passe du 31-12-2026, corrigée le 01-01-2027 (L18)

Note du lot. Règle suivie : versions mineures et correctifs, majeures proposées
à part. Résultat de cette passe : **aucun paquet monté**,
`frontend/package-lock.json` est revenu à l'octet près à celui de main.

## Régression trouvée et correction

- **Régression** : la passe « failles seules » (`npm audit fix` dans
  `frontend/`, commit `aecc393` rejoué ici par `git am --3way`) montait
  eslint-plugin-sonarjs 4.2.2 → 4.2.3, qui demande minimatch `^11.0.9` : la
  copie imbriquée 10.2.6 disparaissait et SonarJS recevait minimatch 11.0.31,
  une montée majeure d'une dépendance transitive. Détection : revue du lot.
  Vu rouge ici, patch appliqué :
  `.venv/bin/python -B -m pytest -p no:cacheprovider -o addopts= -q tests/test_failles_l28.py`
  → 2 échecs sur 23 (`test_sonarjs_keeps_its_minimatch_major`,
  `test_no_major_change_since_the_lock_before_the_lot`).
- **Correction** : verrou rétabli (SonarJS 4.2.2, copie imbriquée minimatch
  10.2.6, aria-query retiré). Même commande : 23 réussis. La note
  `2026-12-failles.md` reste vraie, sans changement. Aucun test ajouté, retiré
  ni modifié : les deux tests ci-dessus sont le scénario de la revue.

## Paquets de la fiche non montés, et pourquoi

1. **eslint-plugin-sonarjs 4.2.2 → 4.2.3** (et aria-query 5.3.2, qu'il
   ajoute) : porte la majeure minimatch 10 → 11 sous SonarJS. Lot à part, avec
   `tests/test_failles_l28.py` et `2026-12-failles.md` à mettre à jour
   (déjà proposé dans cette note de décembre).
2. **Tous les autres paquets de la fiche** (Babel, Rollup, typescript-eslint,
   Vue, Volar, eslint, reka-ui, @lucide/vue, cacheable, hashery, hookified,
   qified, vscode-*…) : la demande de cette passe est la seule correction de la
   revue, par le plus petit changement ; la montée complète avait rendu la porte
   rouge (fiche : `verify --gate d33bc62`). Sonde du 01-01 hors du dépôt
   (`npm update --package-lock-only` sur une copie de `package.json` et du
   verrou, 103 paquets changés), comparée au verrou actuel par `_major_changes`
   de `tests/test_failles_l28.py` : elle change cinq majeures servies, donc elle
   ne passe pas telle quelle —
   - minimatch sous SonarJS 10.2.6 → 11.0.33 ;
   - hashery 1.5.1 → 3.0.6 ;
   - hookified 1.15.1 → 3.3.1, et la copie sous qified 2.2.0 → 3.3.1 ;
   - vscode-jsonrpc 10.0.0 → 8.2.0 (une descente).

   Elle sert aussi des préversions (@volar/* 2.4.30 → 2.5.0-alpha.3) et
   redescend vscode-languageserver-protocol et -types de 3.18.5 à 3.17.5. Les
   versions du registre ont déjà bougé depuis la fiche (reka-ui 2.13.2 au lieu
   de 2.12.0, typescript-eslint 8.79.0 au lieu de 8.77.0). La montée des
   mineures et correctifs est donc à refaire paquet par paquet, en écartant ces
   chaînes : non faite ici, décision demandée au lead.
3. **@isaacs/nonrecursive-glob-match** (écarté par la fiche, conflit de
   bornes) : laissé à 1.1.14. La sonde le monterait à 1.1.15 avec minimatch
   11.0.33 ; il suit la montée du point 2.

## Failles

`npm audit` du 01-01 dans `frontend/` : 0 critique, 0 haute, **2 modérées**
(inchangé, la cible (0, 0, 0) de la fiche n'est pas tenue) :
GHSA-g3hv-75wg-m249 et GHSA-c859-jr93-m5j4, minimatch 10.2.6 sous
eslint-plugin-sonarjs, développement seulement, sans correctif en 10.x —
justifiées dans `2026-12-failles.md`.

Alertes Dependabot : `gh` est absent de cette session, la liste ouverte n'a pas
été relue : **état inconnu ici**. Dernier rapprochement connu : les 2 hautes
(n° 3 et 5, cross-spawn) de `2026-12-failles.md`, corrigées par le verrou
(7.1.2, inchangé).

## Contrôles joués

- Majeures avant/après, copies imbriquées supprimées comprises :
  `test_no_major_change_since_the_lock_before_the_lot` vert ; le verrou est
  identique à celui de main (`git diff main -- frontend/package-lock.json` vide).
- `npm ci` (sans option, scripts compris, comme la porte) sur une copie du
  verrou hors du dépôt, sans `--force` ni `--legacy-peer-deps` : code 0, verrou
  inchangé.
- Prochaine montée simulée en mémoire sur le vrai verrou, avec les gardes de
  `tests/test_failles_l28.py` (`_fixed`, `_major_changes`) : un correctif
  (minimatch 11.0.33, cross-spawn 7.1.3) laisse tout vert ; une version
  vulnérable (cross-spawn 7.1.0) fait rougir le plancher ; une majeure
  (minimatch 12.0.0, cross-spawn 8.0.0) passe le plancher mais fait rougir la
  comparaison des majeures — voulu par L28 (majeure = lot à part), non changé
  par cette passe.
- MapLibre, OpenLayers, GeoServer : absents du projet, rien à noter.
- Non joué dans la session : la suite entière, le build et ESLint (la porte de
  fin les joue ; aucun fichier de code ni de verrou ne diffère de main).

## Porte de fin rouge : contrôle de format de ruff (trouvé le 01-01, non corrigé ici)

- **Régression** : la porte joue un contrôle intégré `format-ruff`
  (`ruff format --check --no-cache .`, le `ruff` du PATH, pas celui de
  `.venv`) et rend « ruff format a échoué (code 1) sans lister de fichier ».
  Cette passe ne touche aucun fichier Python ni réglage de ruff
  (`git diff --name-only main HEAD` : trois fichiers Markdown et JSON) : le
  rouge ne vient pas de son diff.
- **Cause mesurée** : ruff 0.17 (0.17.5, 0.17.7 et 0.17.8 essayés) n'écrit
  plus une ligne `Would reformat: <fichier>` par fichier, mais un diagnostic
  `unformatted: File would be reformatted` suivi de `--> <fichier>` ; la porte
  n'y lit aucun fichier. 55 fichiers du dépôt ne sont pas au format de ruff,
  depuis avant ce lot. Avec ruff 0.15.14 en tête du PATH (venv d'essai hors du
  dépôt), `cadence analyse --contre main` rend « format-ruff : rien n'empire
  (55 violation(s), 55 gelée(s)) » et les trois autres outils inchangés.
- **Correction** : aucune dans ce lot. Dans le dépôt, la seule voie serait de
  reformater les 55 fichiers (`ruff format .`), un changement sans rapport avec
  la correction de revue demandée ; le reste relève de l'outil (lecture de la
  sortie de ruff 0.17 par la porte) ou du `ruff` installé sur l'hôte. Décision
  demandée au lead. La base que l'essai avait écrite a été retirée ;
  depuis, la base `.cadence/analyse/format-ruff.json` est versionnée (section
  suivante).

## Décisions du lead et porte rejouée (01-01, après la question)

- Contrôle de format : le `ruff` du PATH de la machine de la porte est ramené à
  0.15.14 ; la lecture de la sortie de ruff 0.17 est à corriger dans cadence
  (L1387, à venir : sans commit à la revue du 01-01). D'ici là, sur Big-Blue
  (ruff 0.17.6), `cadence analyse --contre main` sort en code 2. Rien n'est
  reformaté dans ce dépôt ; la base `.cadence/analyse/format-ruff.json` est
  versionnée par le dernier commit du lot (`deb8f87`, 55 fichiers gelés) : elle
  est à garder.
- Porte rejouée telle quelle, dépôt inchangé, charge de la machine 4,3 :
  `cadence analyse --contre main` code 0 (ruff 23 gelées, eslint 31, vue-tsc 0,
  format-ruff 55, rien n'empire) ; `.venv/bin/ruff check .` vert ;
  `npm --prefix frontend run build` code 0, bundle identique (`git status`
  vide) ; `.venv/bin/python -m pytest -q` code 0.
- La montée des mineures et correctifs part dans un lot à part, pas ici ;
  eslint-plugin-sonarjs n'est pas épinglé.
