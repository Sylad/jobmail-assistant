"""L28 : les failles connues du relevé du 30-12 restent corrigées, et la justification reste vraie.

Sources réelles : le verrou versionné `frontend/package-lock.json`, le code de `jobmail/` et les avis
GitHub cités (`npm audit` et OSV du 2026-12-30). Détail : `docs/maintenance/2026-12-failles.md`.
"""

from __future__ import annotations

import ast
import copy
import json
import subprocess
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


def _version(version: str) -> tuple[int, ...]:
    """Ordre des versions : une préversion (7.1.1-beta.1) précède sa version, `+build` ne compte pas."""
    core, _, pre = version.partition("+")[0].partition("-")
    return (*(int(n) for n in core.split(".")), 0 if pre else 1)


def _fixed(version: str, floor: tuple[int, ...]) -> bool:
    return _version(version) >= (*floor, 1)


def _reaches_soupsieve(name: str) -> bool:
    return name.split(".")[0] == "soupsieve" or f"{name}.".startswith("bs4.css.")


@pytest.mark.parametrize("name", sorted(FLOORS))
def test_every_locked_copy_is_fixed(name):
    """Toutes les copies comptent, y compris imbriquées (minimatch l'était sous eslint-plugin-sonarjs)."""
    copies = {k: v["version"] for k, v in LOCK.items() if k.endswith(f"node_modules/{name}")}
    assert copies, f"{name} absent du verrou : retirer son plancher de FLOORS s'il n'est plus tiré"
    for path, version in copies.items():
        if path in JUSTIFIED:
            assert version == JUSTIFIED[path], (path, version)
            continue
        assert _fixed(version, FLOORS[name]), (path, version)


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


# --- Correction de revue (2026-12-30) -------------------------------------------------------------

# Verrou d'avant le lot : `git show d7cfcb4:frontend/package-lock.json` (dernier commit de main avant L28).
# SonarJS 4.2.2 y demande minimatch ^10.2.6, servi par une copie imbriquée 10.2.6. Cette copie n'a
# aucun correctif en 10.x (GHSA-g3hv-75wg-m249 corrigé en 11.0.1, GHSA-c859-jr93-m5j4 en 11.0.8, tous
# deux modérés, lus sur api.github.com/advisories le 2026-12-30) : elle reste, justifiée dans la note.
SONARJS = "node_modules/eslint-plugin-sonarjs"
JUSTIFIED = {f"{SONARJS}/node_modules/minimatch": "10.2.6"}
BEFORE_SHA = "d7cfcb4"
# Même verrou, réduit à chemin → version (écrit depuis `git show` ci-dessus), lisible sans historique.
BEFORE_FIXTURE = ROOT / "tests" / "fixtures" / "l28-verrou-avant.json"

# Les 2 alertes Dependabot hautes ouvertes du dépôt : sortie de
# `gh api repos/Sylad/jobmail-assistant/dependabot/alerts` relevée par la revue du lead du
# 2026-12-30 09:28 (n°, paquet, GHSA) ; version corrigée lue sur api.github.com/advisories/<GHSA>.
HIGH_ALERTS = {
    3: ("cross-spawn", "GHSA-m6qr-m48x-3xhh", "7.1.0"),
    5: ("cross-spawn", "GHSA-w3gc-668g-rf8f", "7.1.1"),
}
NOTE = ROOT / "docs" / "maintenance" / "2026-12-failles.md"


def _major(version: str) -> int:
    return int(version.split(".")[0])


def _resolved(lock: dict, path: str) -> str | None:
    """Version servie à `path` : la copie à ce chemin, sinon celle d'un node_modules parent."""
    cut = path.rfind("node_modules/")
    host, name = path[:cut], path[cut:]
    while True:
        if host + name in lock:
            return lock[host + name]["version"]
        if not host:
            return None
        host = host[: host.rstrip("/").rfind("node_modules/")]


def _major_changes(before: dict, after: dict) -> list[str]:
    """Chemins dont la majeure servie change : copies imbriquées supprimées ou ajoutées comprises."""
    changes = []
    for path in sorted(set(before) | set(after)):
        was, now = (_resolved(lock, path) if path else None for lock in (before, after))
        if was is not None and now is not None and _major(was) != _major(now):
            changes.append(f"{path} {was} -> {now}")
    return changes


def test_sonarjs_keeps_its_minimatch_major():
    """Scénario de la revue : `npm ci` ne doit pas servir minimatch 11 à SonarJS (majeure = lot à part)."""
    assert _major(LOCK[SONARJS]["dependencies"]["minimatch"].lstrip("^~>=")) == 10
    assert _major(_resolved(LOCK, f"{SONARJS}/node_modules/minimatch")) == 10


def test_resolution_falls_back_to_the_parent_copy():
    """Une copie imbriquée supprimée est servie par la copie commune : c'est elle qu'on compare."""
    lock = {"node_modules/minimatch": {"version": "11.0.31"}}
    assert _resolved(lock, f"{SONARJS}/node_modules/minimatch") == "11.0.31"
    assert _resolved(lock, "node_modules/absent") is None
    before = {f"{SONARJS}/node_modules/minimatch": {"version": "10.2.6"}, **lock}
    assert _major_changes(before, lock) == [f"{SONARJS}/node_modules/minimatch 10.2.6 -> 11.0.31"]
    assert _major_changes(before, before) == []


def test_no_major_change_since_the_lock_before_the_lot():
    """Leçon de la revue : comparer les majeures avant et après, copies imbriquées supprimées comprises.
    Le verrou d'avant est versionné (chemin → version) : la CI clone sans l'historique."""
    before = json.loads(BEFORE_FIXTURE.read_text(encoding="utf-8"))
    assert _major_changes(before, LOCK) == []


def test_versioned_lock_before_the_lot_is_the_one_of_git():
    """Là où l'historique existe, le fichier versionné est bien le verrou de BEFORE_SHA."""
    shown = subprocess.run(
        ["git", "show", f"{BEFORE_SHA}:frontend/package-lock.json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if shown.returncode != 0:
        pytest.skip(f"commit {BEFORE_SHA} absent de ce clone (clone superficiel)")
    packages = json.loads(shown.stdout)["packages"]
    assert json.loads(BEFORE_FIXTURE.read_text(encoding="utf-8")) == {
        path: {"version": meta["version"]} for path, meta in packages.items() if path
    }


@pytest.mark.parametrize("number", sorted(HIGH_ALERTS))
def test_each_high_dependabot_alert_is_matched_to_the_lock_and_named_in_the_note(number):
    """Scénario de la revue : le lead ouvre la note pour clore les 2 hautes et y trouve le rapprochement."""
    package, ghsa, fixed = HIGH_ALERTS[number]
    locked = LOCK[f"node_modules/{package}"]["version"]
    assert _version(locked) >= _version(fixed)
    rows = [
        line
        for line in NOTE.read_text(encoding="utf-8").splitlines()
        if line.startswith(f"| {number} |")
    ]
    assert len(rows) == 1, rows
    assert [cell.strip() for cell in rows[0].strip("|").split("|")] == [
        str(number),
        "haute",
        package,
        ghsa,
        fixed,
        locked,
    ]


def test_the_note_no_longer_says_the_alerts_were_not_identified():
    text = NOTE.read_text(encoding="utf-8")
    assert "pas identifiées" not in text
    assert "n'a **pas** été lue" not in text


# --- Relecture de la correction (2026-12-30) : les aides ci-dessus, cas par cas ------------------


def test_resolution_of_first_level_and_scoped_packages():
    """Chaque chemin du vrai verrou se résout à sa propre version (premier niveau et @portée compris)."""
    assert (
        _resolved(LOCK, "node_modules/cross-spawn") == LOCK["node_modules/cross-spawn"]["version"]
    )
    scoped = "node_modules/@isaacs/nonrecursive-glob-match"
    assert _resolved(LOCK, scoped) == LOCK[scoped]["version"]
    wrong = {
        p: _resolved(LOCK, p) for p, m in LOCK.items() if p and _resolved(LOCK, p) != m["version"]
    }
    assert wrong == {}


def test_major_change_of_a_first_level_package_is_seen():
    after = copy.deepcopy(LOCK)
    after["node_modules/cross-spawn"]["version"] = "8.0.0"
    locked = LOCK["node_modules/cross-spawn"]["version"]
    assert _major_changes(LOCK, after) == [f"node_modules/cross-spawn {locked} -> 8.0.0"]


def test_major_change_by_an_added_nested_copy_is_seen():
    """Sens inverse de la revue : une copie imbriquée AJOUTÉE dans une autre majeure."""
    nested = f"{SONARJS}/node_modules/cross-spawn"
    locked = LOCK["node_modules/cross-spawn"]["version"]
    same = {**LOCK, nested: {"version": locked}}
    other = {**LOCK, nested: {"version": "8.0.0"}}
    assert _major_changes(LOCK, same) == []
    assert _major_changes(LOCK, other) == [f"{nested} {locked} -> 8.0.0"]


def test_prerelease_is_below_the_fixed_version_and_build_metadata_is_ignored():
    assert _version("7.1.1-beta.1") < _version("7.1.1")
    assert _version("7.1.0") < _version("7.1.1-beta.1")
    assert _version("7.1.1+build.5") == _version("7.1.1")
    assert not _fixed("7.1.1-beta.1", FLOORS["cross-spawn"])
    assert _fixed("7.1.1", FLOORS["cross-spawn"])
    assert not _fixed("7.1.0", FLOORS["cross-spawn"])


def test_lock_before_the_lot_is_versioned_so_the_comparison_never_skips():
    """La comparaison des majeures tourne aussi en CI (clone superficiel, sans le commit d'avant)."""
    before = json.loads(BEFORE_FIXTURE.read_text(encoding="utf-8"))
    assert before[f"{SONARJS}/node_modules/minimatch"] == {"version": "10.2.6"}
    assert before["node_modules/cross-spawn"] == {"version": "7.0.6"}
    assert len(before) == 277
