# Failles connues — relevé du 30 décembre 2026 (L28)

Sources : `npm audit` dans `frontend/`, et l'API OSV pour tous les paquets du
venv et du verrou npm (versions installées). La liste des alertes Dependabot
n'a **pas** été lue : elle demande un compte GitHub, absent de la session.
Les « 2 hautes » du relevé ne sont donc pas identifiées avec certitude : les deux
de soupsieve ou les deux de cross-spawn, toutes traitées ci-dessous.

## Corrigé par `npm audit fix` (sans `--force`)

Seul `frontend/package-lock.json` change ; ces paquets ne servent qu'au
développement (ESLint). `npm audit --omit=dev` était déjà à 0.

| Paquet | Avant → après | Avis |
|---|---|---|
| cross-spawn (via eslint) | 7.0.6 → 7.1.2 | 1 critique (GHSA-ghv9-86vm-4v8m), 2 hautes (GHSA-m6qr-m48x-3xhh, GHSA-w3gc-668g-rf8f) |
| minimatch (via eslint, typescript-eslint) | 11.0.9 → 11.0.31 | 1 modéré, 1 faible |
| minimatch (via eslint-plugin-sonarjs 4.2.2 → 4.2.3) | 10.2.6 → 11.0.31, copie commune | 2 modérés |

Cette copie de minimatch change de majeure (10 → 11) : c'est le correctif 4.2.3
de sonarjs qui la demande, sans `--force`. ESLint rend les mêmes 31 constats.
Aucune dépendance déclarée dans `package.json` ne change de majeure.

Suivent aussi : brace-expansion 5.1.0 → 5.1.6,
@isaacs/nonrecursive-glob-match 1.1.0 → 1.1.14, aria-query 5.3.2 (ajouté).
Après : `npm audit` à 0, bundle du cleaner identique à l'octet.

## Justifié, non corrigé : soupsieve 2.10 (production, via beautifulsoup4)

| Avis | Gravité | Corrigé en |
|---|---|---|
| GHSA-6655-6qjp-jx7x (CVE-2026-126191) | haute | 3.0.2 |
| GHSA-mmhr-3c5m-f64f (CVE-2026-126190) | haute | 4.0.0 |
| GHSA-7g44-g9rc-x53w (CVE-2026-126193) | modérée | 3.0.2 |

Les trois passent par un sélecteur CSS (compilation ou recherche). jobmail n'en
utilise aucun : `parser.py` et `links.py` se servent de `find_all` et
`get_text`. `tests/test_failles_l28.py` échoue si un appel à `.select()`,
`.select_one()`, `.css` ou un import de soupsieve ou de `bs4.css` entre dans `jobmail/`.

## Majeure proposée (lot à part)

**soupsieve 2.10 → 4.x** : remplacer `soupsieve<3` par `soupsieve>=4.0.0` dans
`pyproject.toml`, puis mettre le venv à jour. beautifulsoup4 4.15.0 accepte
cette version (`soupsieve>=1.6.1`). Essai du 30-12 hors du dépôt avec
soupsieve 4.1.6 : les 596 tests de la suite passent.

Hors projet : pip 25.1.1, l'outil du venv, a des avis modérés et faible
(corrigés en 26.2) ; aucun n'est haut ni critique.
