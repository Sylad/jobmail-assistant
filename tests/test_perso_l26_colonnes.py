"""L26, correction de revue UX (M1 et m4) — colonnes du tri perso mesurées dans Chromium.

Données fabriquées (aucun vrai mail), dans les mêmes proportions que la base revue :
2 rendez-vous à venir et 1 passé, 8 virements, 12 relevés et 8 échéances. Avant la correction,
à 1280 px, les colonnes faisaient 412, 1183 et 2630 px de haut (45 % de la grille vide).

1. Les colonnes se remplissent : à 1280 et 1920 px, trois colonnes de hauteurs voisines,
   moins de 15 % de la grille vide ; jamais plus de trois colonnes (pas de cible ultra-large).
2. Le nombre de colonnes suit la place laissée par la barre latérale (240 px) : de 960 à
   1100 px, aucun libellé de bouton ne passe sur deux lignes.
3. À 390 px : une colonne, aucun défilement en largeur.

Sauté si aucun Chromium ne démarre (voir tests/test_texte_agrandi.py).
"""
from __future__ import annotations

import json

import pytest

from jobmail.db import connect
from jobmail.perso import store
from jobmail.web import app as web_app
from tests import test_texte_agrandi as chromium

# Fixtures du serveur de test et de l'onglet Chromium, partagées avec tests/test_texte_agrandi.py.
base_url = chromium.base_url
page = chromium.page

pytestmark = pytest.mark.usefixtures("perso_items")


@pytest.fixture(scope="module")
def perso_items():
    db = web_app.get_settings().db_path
    keys = []

    def add(key: str, **item) -> None:
        keys.append(key)
        store.insert_item(conn, key, {"mail_date": "2026-11-20T10:00:00", **item})

    with connect(db) as conn:
        add("col-r1", kind="rdv", objet="Révision du véhicule", organisme="Garage", rdv_date="2099-01-04",
            rdv_time="09:30", lieu="12 rue des Exemples, 75000 Paris")
        add("col-r2", kind="rdv", objet="Rendez-vous conseiller", rdv_date="2099-02-10", lieu="Agence")
        add("col-r3", kind="rdv", objet="Rendez-vous passé", rdv_date="2020-01-10", lieu="Agence")
        for n in range(8):
            add(f"col-v{n}", kind="virement", organisme="France Travail", objet="annoncé",
                rdv_date=f"2026-11-{10 + n:02d}")
        for n in range(12):
            add(f"col-l{n}", kind="releve", organisme="La Banque Postale",
                mail_date=f"2026-10-{10 + n:02d}T10:00:00")
        for n in range(8):
            add(f"col-e{n}", kind="echeance", organisme="Sofinco")
    yield
    with connect(db) as conn:
        marks = ", ".join("?" for _ in keys)
        conn.execute(f"DELETE FROM perso_items WHERE mail_key IN ({marks})", keys)


# Colonnes de la grille : cartes, titres et intros regroupés par leur bord gauche ; hauteur de
# chaque colonne (du haut de la grille au bas de son dernier bloc), boutons de la grille.
MEASURE = r"""
(() => {
  const grid = document.querySelector('.perso-columns');
  const g = grid.getBoundingClientRect();
  const cols = new Map();
  for (const el of grid.querySelectorAll('.perso-item, .plan-section-title, .plan-intro, .perso-past-list > summary')) {
    if (!el.checkVisibility()) continue;
    for (const r of el.getClientRects()) {
      if (!r.width) continue;
      const left = Math.round(r.left);
      const key = [...cols.keys()].find((k) => Math.abs(k - left) < 40) ?? left;
      const c = cols.get(key) || { left, right: r.right, bottom: 0 };
      c.bottom = Math.max(c.bottom, r.bottom);
      c.right = Math.max(c.right, r.right);
      cols.set(key, c);
    }
  }
  const columns = [...cols.values()].sort((a, b) => a.left - b.left)
    .map((c) => ({ height: Math.round(c.bottom - g.top), width: Math.round(c.right - c.left) }));
  // Lignes du libellé visible d'un bouton : textes hors .sr-only, groupés par leur haut.
  const buttons = [...grid.querySelectorAll('.btn')].filter((b) => b.checkVisibility())
    .map((b) => {
      const tops = new Set();
      const walker = document.createTreeWalker(b, NodeFilter.SHOW_TEXT);
      for (let n = walker.nextNode(); n; n = walker.nextNode()) {
        if (!n.textContent.trim() || n.parentElement.closest('.sr-only')) continue;
        const range = document.createRange();
        range.selectNodeContents(n);
        for (const r of range.getClientRects()) if (r.width > 1) tops.add(Math.round(r.top));
      }
      return { text: b.innerText.split('\n')[0].trim(), lines: tops.size };
    });
  return JSON.stringify({
    gridWidth: Math.round(g.width),
    columns,
    buttons,
    scroll: document.documentElement.scrollWidth - document.documentElement.clientWidth,
  });
})()
"""


def _measure(page, base_url, width: int) -> dict:
    page.send("Emulation.setDeviceMetricsOverride", width=width, height=900, deviceScaleFactor=1, mobile=False)
    page.send("Page.navigate", url=f"{base_url}/tri-perso")
    page.wait_for("document.readyState === 'complete' && !!document.querySelector('.perso-columns .perso-item')")
    page.eval("document.fonts.ready.then(() => true)")
    return json.loads(page.eval(MEASURE))


def _empty_share(columns: list[dict]) -> float:
    tallest = max(c["height"] for c in columns)
    area = sum(c["width"] for c in columns) * tallest
    return sum(c["width"] * (tallest - c["height"]) for c in columns) / area


@pytest.mark.parametrize("width", [1280, 1920])
def test_three_balanced_columns_on_a_computer(page, base_url, width):
    m = _measure(page, base_url, width)
    heights = [c["height"] for c in m["columns"]]
    assert len(m["columns"]) == 3, m["columns"]
    assert _empty_share(m["columns"]) < 0.15, heights
    assert m["scroll"] == 0


@pytest.mark.parametrize("width", [960, 1024, 1100, 1280, 1920])
def test_no_button_label_on_two_lines(page, base_url, width):
    m = _measure(page, base_url, width)
    wrapped = [b["text"] for b in m["buttons"] if b["lines"] > 1]
    assert m["buttons"] and not wrapped, (width, m["columns"], wrapped)
    assert m["scroll"] == 0


def test_one_column_on_a_phone(page, base_url):
    m = _measure(page, base_url, 390)
    assert len(m["columns"]) == 1 and m["scroll"] == 0
