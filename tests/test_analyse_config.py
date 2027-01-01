"""L23 : l'analyse statique déclarée à cadence (`analyse:` de cadence.yaml) et la parité CI / porte.

Ce que le test garde :
- ruff est déclaré au format `ruff-json`, avec un fichier de seuils à lui (`ruff-analyse.toml`)
  nommé dans la commande ET dans `configs:` (la doc de cadence interdit d'y mettre pyproject.toml :
  tout ajout de dépendance serait refusé) ;
- les seuils sont ceux de cadence : C901 à 15, PLR0913 à 5 arguments, PLR0912 / PLR0915 actifs ;
- la base figée existe (`.cadence/analyse/ruff.json`) ;
- la CI joue exactement les commandes de la porte (porte.test et le ruff de porte.build) ;
- L24 : ESLint et vue-tsc déclarés pour frontend/ (`dir: frontend`), outils en devDependencies, seuils de
  taille de cadence effectifs sur un .ts et un .vue (`eslint --print-config`, sauté sans node_modules).
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _cadence() -> dict:
    return yaml.safe_load((ROOT / "cadence.yaml").read_text(encoding="utf-8"))


def _ruff_entry() -> dict:
    entries = _cadence().get("analyse") or []
    found = [e for e in entries if e.get("name") == "ruff"]
    assert len(found) == 1, f"une entrée ruff attendue dans analyse:, trouvé {entries!r}"
    return found[0]


def test_ruff_declared_with_its_own_config_file():
    entry = _ruff_entry()
    assert entry["format"] == "ruff-json"
    assert entry["configs"] == ["ruff-analyse.toml"]
    assert "pyproject.toml" not in entry["configs"]
    command = entry["command"]
    assert "--config ruff-analyse.toml" in command
    assert "--output-format json" in command
    assert "--exit-zero" in command
    assert (ROOT / "ruff-analyse.toml").is_file()


def test_ruff_thresholds_are_cadence_ones():
    conf = tomllib.loads((ROOT / "ruff-analyse.toml").read_text(encoding="utf-8"))
    lint = conf["lint"]
    for code in ("C901", "PLR0912", "PLR0913", "PLR0915"):
        assert code in lint["select"], code
    # Les règles du lint ordinaire (pyproject) restent mesurées aussi.
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    for code in pyproject["tool"]["ruff"]["lint"]["select"]:
        assert code in lint["select"], code
    assert lint["mccabe"]["max-complexity"] == 15
    assert lint["pylint"]["max-args"] == 5
    # PLR0912 / PLR0915 à leur défaut : aucun seuil réécrit.
    assert "max-branches" not in lint["pylint"]
    assert "max-statements" not in lint["pylint"]


def test_ruff_baseline_is_frozen():
    baseline = ROOT / ".cadence" / "analyse" / "ruff.json"
    assert baseline.is_file()
    json.loads(baseline.read_text(encoding="utf-8"))


def _ci_run_steps() -> list[str]:
    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    return [step["run"].strip() for step in ci["jobs"]["test"]["steps"] if "run" in step]


def test_ci_plays_the_gate_commands():
    orch = _cadence()["porte"]
    runs = _ci_run_steps()
    assert orch["test"] in runs, f"la CI doit jouer {orch['test']!r}, elle joue {runs!r}"
    ruff_gate = orch["build"].split("&&")[0].strip()
    assert ruff_gate in runs, f"la CI doit jouer {ruff_gate!r}, elle joue {runs!r}"
    # Plus de commande de test ou de lint que la porte ne jouerait pas.
    assert "pytest -q" not in runs
    assert "ruff check ." not in runs


# --- L24 : le frontend Vue/TS (ESLint aux seuils de cadence, vue-tsc), existant figé ---------------

FRONTEND = ROOT / "frontend"
ESLINT_THRESHOLDS = {
    "max-lines": 400,
    "max-lines-per-function": 80,
    "max-depth": 4,
    "max-params": 5,
    "complexity": 15,
    "sonarjs/cognitive-complexity": 15,
}


def _entry(name: str) -> dict:
    entries = _cadence().get("analyse") or []
    assert isinstance(entries, list), "analyse: est une liste directe (pas de sous-clé tools:)"
    found = [e for e in entries if e.get("name") == name]
    assert len(found) == 1, f"une entrée {name} attendue dans analyse:, trouvé {entries!r}"
    return found[0]


def test_frontend_tools_declared_in_frontend_dir():
    eslint = _entry("eslint")
    assert eslint["dir"] == "frontend"
    assert eslint["format"] == "eslint-json"
    assert eslint["configs"] == ["frontend/eslint.config.mjs"]
    assert "-f json" in eslint["command"]
    assert (FRONTEND / "eslint.config.mjs").is_file()

    vue_tsc = _entry("vue-tsc")
    assert vue_tsc["dir"] == "frontend"
    assert vue_tsc["format"] == "tsc"
    assert "vue-tsc --noEmit --pretty false" in vue_tsc["command"]
    for entry in (eslint, vue_tsc):
        # Un manifeste de dépendances ne va jamais dans configs (doc de cadence, analyse.md).
        assert not any(c.endswith("package.json") for c in entry.get("configs", [])), entry


def test_frontend_lint_dependencies_are_dev_only():
    pkg = json.loads((FRONTEND / "package.json").read_text(encoding="utf-8"))
    dev = pkg.get("devDependencies", {})
    for name in ("eslint", "typescript-eslint", "eslint-plugin-vue", "eslint-plugin-sonarjs"):
        assert name in dev, name
        assert name not in pkg.get("dependencies", {}), name


def _resolved_rules(file: str) -> dict:
    """Règles effectives d'ESLint pour un fichier (sauté sans node_modules : la CI n'installe pas le frontend)."""
    import shutil
    import subprocess

    import pytest

    eslint = FRONTEND / "node_modules" / ".bin" / "eslint"
    if not eslint.exists() or shutil.which("node") is None:
        pytest.skip("frontend/node_modules absent : npm --prefix frontend ci")
    out = subprocess.run(
        [str(eslint), "--print-config", file],
        cwd=FRONTEND, capture_output=True, text=True, check=True,
    ).stdout
    return json.loads(out)["rules"]


def _max_option(rule) -> object:
    option = rule[1] if isinstance(rule, list) and len(rule) > 1 else None
    return option.get("max") if isinstance(option, dict) else option


def test_eslint_thresholds_are_cadence_ones_for_ts_and_vue():
    for file in ("src/cleaner/cleaner-core.ts", "src/cleaner/CleanerApp.vue"):
        rules = _resolved_rules(file)
        for name, expected in ESLINT_THRESHOLDS.items():
            assert name in rules, f"{name} absent pour {file}"
            level = rules[name][0] if isinstance(rules[name], list) else rules[name]
            assert level not in (0, "off"), f"{name} éteint pour {file}"
            assert _max_option(rules[name]) == expected, f"{name} pour {file} : {rules[name]!r}"


def test_frontend_baselines_are_frozen():
    for name in ("eslint", "vue-tsc"):
        baseline = ROOT / ".cadence" / "analyse" / f"{name}.json"
        assert baseline.is_file(), baseline
        json.loads(baseline.read_text(encoding="utf-8"))


# --- Ce que la note de janvier et la carte disent du contrôle de format ------------------------------
# Données : les vrais fichiers du dépôt. Scénarios : revue de L18 du 2027-01-01
# (.cadence/revues/jobmail-assistant-L18.md du registre parent, défauts 1 et 2).

FORMAT_BASELINE = ROOT / ".cadence" / "analyse" / "format-ruff.json"
# Fichier → passage daté qui rend les décisions du lead (début, fin) : le reste de la carte grandit à chaque lot.
FORMAT_DOCS = {
    "docs/maintenance/2027-01-technos.md": ("## Décisions du lead", "- Porte rejouée"),
    ".cadence/carte.md": ("- Décisions du lead (01-01)", "; porte rejouée"),
}


def _flat(text: str) -> str:
    """Sans accents graves ni retours à la ligne : une phrase coupée par la mise en page reste trouvable."""
    return " ".join(text.replace("`", "").split())


def _decisions(path: str) -> str:
    start, end = FORMAT_DOCS[path]
    text = _flat((ROOT / path).read_text(encoding="utf-8"))
    return text[text.index(start) :].split(end)[0]


def _baseline_is_told(passage: str, versioned: bool) -> bool:
    return ("la base .cadence/analyse/format-ruff.json est versionnée" in passage) == versioned


# Le commit qui a livré L1387 sur la branche main du dépôt de cadence, que la CI ne clone pas. Relevé le 2027-01-01 :
# git -C ../cadence log main --grep='fix(L1387)' --format=%H
L1387_COMMIT = "815a0f88e2820834c3f3edbd687933ab7ea8ff67"


def _ruff_017_is_told(passage: str) -> bool:
    """L1387 est livré : le passage cite son commit et ne le dit plus à venir ni l'analyse en code 2."""
    delivered = re.search(r"corrigée dans cadence \(L1387, commit ([0-9a-f]{7,40})\)", passage)
    stale = ("à corriger", "à venir", "sans commit", "code 2")
    return bool(delivered) and L1387_COMMIT.startswith(delivered[1]) and not any(words in passage for words in stale)


@pytest.mark.parametrize("path", FORMAT_DOCS)
def test_docs_tell_whether_the_format_baseline_is_versioned(path):
    versioned = FORMAT_BASELINE.is_file()
    passage = _decisions(path)
    assert _baseline_is_told(passage, versioned), passage
    if versioned:
        text = _flat((ROOT / path).read_text(encoding="utf-8"))
        assert not re.search(r"(?:aucune|pas de) base (?:\S*/)?format-ruff", text, re.IGNORECASE), path
    # L'inverse du vrai texte est refusé, et la base retirée demande une autre phrase.
    assert not _baseline_is_told(passage.replace("est versionnée", "n'est pas versionnée"), True)
    assert not _baseline_is_told("la base .cadence/analyse/format-ruff.json est versionnée", False)


@pytest.mark.parametrize("path", FORMAT_DOCS)
def test_docs_give_the_commit_of_the_delivered_ruff_017_fix(path):
    passage = _decisions(path)
    assert _ruff_017_is_told(passage), passage


def test_carte_no_longer_waits_for_the_ruff_017_fix():
    """La section L32 de la carte ne garde ni la consigne d'attente ni le relevé « non vérifié »."""
    section = _flat((ROOT / ".cadence" / "carte.md").read_text(encoding="utf-8"))
    section = section[section.index("## Note de janvier remise d'accord") :].split(" ## ")[0]
    assert L1387_COMMIT[:7] in section, section
    for stale in ("Quand le lot de cadence sera livré", "Non vérifié : git log", "« à venir » repose"):
        assert stale not in section, stale


@pytest.mark.parametrize(
    ("passage", "told"),
    [
        ("corrigée dans cadence (L1387, commit 815a0f8)", True),
        (f"corrigée dans cadence (L1387, commit {L1387_COMMIT})", True),
        ("à corriger dans cadence (L1387, à venir) ; code 2 sur Big-Blue (ruff 0.17.6)", False),
        ("corrigée dans cadence (son lot L1387)", False),
        ("corrigée dans cadence (L1387, commit abc1234)", False),
        ("corrigée dans cadence (L1387, commit 815a0f8) ; code 2 sur Big-Blue (ruff 0.17.6)", False),
        ("corrigée dans cadence (L1387, commit 815a0f8), à venir sur Big-Blue", False),
        ("corrigée dans cadence (L1387, commit 815a0f8 : sans commit à la revue du 01-01)", False),
        ("à corriger dans cadence ; corrigée dans cadence (L1387, commit 815a0f8)", False),
    ],
)
def test_ruff_017_wording_rule(passage, told):
    """Règle de rédaction seule (phrases de la note et leurs variantes) : chaque garde tombe si on la casse."""
    assert _ruff_017_is_told(passage) is told
