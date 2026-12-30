# Failles connues — relevé du 30 décembre 2026 (L28)

Sources : `npm audit` dans `frontend/`, l'API OSV pour tous les paquets du venv
et du verrou npm (versions installées), et les alertes Dependabot du dépôt.

## Alertes Dependabot ouvertes

6 alertes ouvertes, toutes npm, aucune sur Python (soupsieve n'en a pas). Les
2 hautes sont toutes deux sur cross-spawn, corrigées par le verrou :

| n° | Gravité | Paquet | Avis | Corrigé en | Verrou |
|---|---|---|---|---|---|
| 3 | haute | cross-spawn | GHSA-m6qr-m48x-3xhh | 7.1.0 | 7.1.2 |
| 5 | haute | cross-spawn | GHSA-w3gc-668g-rf8f | 7.1.1 | 7.1.2 |

Origine : `gh api repos/Sylad/jobmail-assistant/dependabot/alerts`, sortie
relevée par la revue du lead le 30-12 à 09:28 (`gh` est absent de la session
d'écriture : la liste n'y a pas été relue) ; versions corrigées lues sur
`api.github.com/advisories/<avis>`. Les 4 autres alertes ne sont pas hautes ;
leur numéro et leur avis ne figurent pas dans ce relevé : **inconnus ici**. Si
l'une vise minimatch 10 (voir plus bas), elle reste ouverte.

## Corrigé dans le verrou, sans montée majeure

Commande : `npm update cross-spawn minimatch --package-lock-only` dans
`frontend/`. Seul `frontend/package-lock.json` change ; ces paquets ne servent
qu'au développement (ESLint). `npm audit --omit=dev` était déjà à 0.

| Paquet | Avant → après | Avis |
|---|---|---|
| cross-spawn (via eslint) | 7.0.6 → 7.1.2 | 1 critique (GHSA-ghv9-86vm-4v8m), 2 hautes (GHSA-m6qr-m48x-3xhh, GHSA-w3gc-668g-rf8f) |
| minimatch (via eslint, typescript-eslint) | 11.0.9 → 11.0.31 | 1 modéré, 1 faible |

Suivent : brace-expansion 5.1.0 → 5.1.6 et
@isaacs/nonrecursive-glob-match 1.1.0 → 1.1.14. Aucun paquet du verrou ne
change de majeure. Après : `npm audit` ne rend plus ni critique ni haute, il
reste 2 modérées (ci-dessous) ; ESLint rend les mêmes 31 constats, bundle du
cleaner identique à l'octet.

## Justifié, non corrigé : minimatch 10.2.6 (développement, via eslint-plugin-sonarjs 4.2.2)

| Avis | Gravité | Corrigé en |
|---|---|---|
| GHSA-g3hv-75wg-m249 | modérée | 11.0.1 |
| GHSA-c859-jr93-m5j4 | modérée | 11.0.8 |

Aucune version 10.x ne les corrige. `npm audit fix` (sans `--force`) les ferme
en montant eslint-plugin-sonarjs à 4.2.3, qui demande minimatch 11 : une montée
majeure d'une dépendance transitive, donc un lot à part (voir plus bas). Ni
critique ni haute ; l'outil ne tourne qu'à l'analyse, sur les fichiers du dépôt.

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

**minimatch 10 → 11 sous eslint-plugin-sonarjs** : `npm audit fix` dans
`frontend/` (sonarjs 4.2.2 → 4.2.3, copie imbriquée de minimatch 10.2.6
supprimée, aria-query 5.3.2 ajouté). Essai du 30-12 : `npm audit` à 0, ESLint
aux mêmes 31 constats. `tests/test_failles_l28.py` est à mettre à jour avec.

Hors projet : pip 25.1.1, l'outil du venv, a des avis modérés et faible
(corrigés en 26.2) ; aucun n'est haut ni critique.
