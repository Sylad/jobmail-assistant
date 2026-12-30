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


@pytest.mark.parametrize("name", sorted(FLOORS))
def test_every_locked_copy_is_fixed(name):
    """Toutes les copies comptent, y compris imbriquées (minimatch l'était sous eslint-plugin-sonarjs)."""
    copies = {k: v["version"] for k, v in LOCK.items() if k.endswith(f"node_modules/{name}")}
    for path, version in copies.items():
        assert tuple(int(n) for n in version.split("-")[0].split(".")) >= FLOORS[name], (
            path,
            version,
        )


def test_no_css_selector_reaches_soupsieve():
    """Les deux hautes de soupsieve 2.x (GHSA-6655-6qjp-jx7x, GHSA-mmhr-3c5m-f64f) ne se corrigent
    qu'en majeure ; elles passent par un sélecteur CSS, que jobmail n'utilise nulle part.
    Un appel ajouté ici rend la montée de soupsieve nécessaire avant de livrer."""
    files = sorted((ROOT / "jobmail").rglob("*.py"))
    assert ROOT / "jobmail" / "mail" / "parser.py" in files
    found = []
    for file in files:
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute) and node.attr in {"select", "select_one", "css"}:
                found.append(f"{file.relative_to(ROOT)}:{node.lineno} .{node.attr}")
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] + [getattr(node, "module", None) or ""]
                if any(n.split(".")[0] == "soupsieve" for n in names):
                    found.append(f"{file.relative_to(ROOT)}:{node.lineno} import soupsieve")
    assert not found, found
