"""L28 : les failles connues du relevé du 30-12 restent corrigées, et la justification reste vraie.

Sources réelles : le verrou versionné `frontend/package-lock.json`, le code de `jobmail/` et les avis
GitHub cités (`npm audit` et OSV du 2026-12-30). Détail : `docs/maintenance/2026-12-failles.md`.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LOCK = json.loads((ROOT / "frontend" / "package-lock.json").read_text(encoding="utf-8"))["packages"]

# Première version qui corrige TOUS les avis du relevé pour le paquet.
FLOORS = {
    # GHSA-ghv9-86vm-4v8m (critique), GHSA-m6qr-m48x-3xhh et GHSA-w3gc-668g-rf8f (hautes)
    "cross-spawn": (7, 1, 1),
    # GHSA-g3hv-75wg-m249, GHSA-c859-jr93-m5j4, GHSA-3924-r96c-gp9w, GHSA-p9q2-3w37-w9wr
    "minimatch": (11, 0, 25),
}


def _reaches_soupsieve(name: str) -> bool:
    return name.split(".")[0] == "soupsieve" or f"{name}.".startswith("bs4.css.")


@pytest.mark.parametrize("name", sorted(FLOORS))
def test_every_locked_copy_is_fixed(name):
    """Toutes les copies comptent, y compris imbriquées (minimatch l'était sous eslint-plugin-sonarjs)."""
    copies = {k: v["version"] for k, v in LOCK.items() if k.endswith(f"node_modules/{name}")}
    assert copies, f"{name} absent du verrou : retirer son plancher de FLOORS s'il n'est plus tiré"
    for path, version in copies.items():
        assert tuple(int(n) for n in version.split("-")[0].split(".")) >= FLOORS[name], (
            path,
            version,
        )


def _css_selector_uses(source: str) -> list[str]:
    """Accès à soupsieve : import de soupsieve ou de bs4.css, attribut .select / .select_one / .css."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and node.attr in {"select", "select_one", "css"}:
            found.append(f"{node.lineno} .{node.attr}")
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [f"{node.module or ''}.{a.name}" for a in node.names]
        else:
            continue
        found += [f"{node.lineno} import {n}" for n in names if _reaches_soupsieve(n)]
    return found


@pytest.mark.parametrize(
    "extra",
    [
        "soup.select('a')",
        "soup.select_one('a')",
        "soup.css.iselect('a')",
        "import soupsieve",
        "from soupsieve import compile",
        "import bs4.css",
        "from bs4.css import CSS",
        "from bs4 import css",
    ],
)
def test_guard_sees_each_way_to_soupsieve(extra):
    """Chaque voie, ajoutée au vrai `jobmail/mail/parser.py` (en mémoire), est vue."""
    source = (ROOT / "jobmail" / "mail" / "parser.py").read_text(encoding="utf-8")
    assert _css_selector_uses(source) == []
    assert _css_selector_uses(f"{source}\n{extra}\n")


def test_no_css_selector_reaches_soupsieve():
    """Les deux hautes de soupsieve 2.x (GHSA-6655-6qjp-jx7x, GHSA-mmhr-3c5m-f64f) ne se corrigent
    qu'en majeure ; elles passent par un sélecteur CSS, que jobmail n'utilise nulle part.
    Un appel ajouté ici rend la montée de soupsieve nécessaire avant de livrer."""
    files = sorted((ROOT / "jobmail").rglob("*.py"))
    assert ROOT / "jobmail" / "mail" / "parser.py" in files
    found = {
        str(file.relative_to(ROOT)): uses
        for file in files
        if (uses := _css_selector_uses(file.read_text(encoding="utf-8")))
    }
    assert not found, found
