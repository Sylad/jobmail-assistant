"""L26 — Tri perso, suite du premier tri réel (mails fabriqués, aucun vrai mail).

Critères d'acceptation du lot, chacun testé ici :
1. un tri en cours affiche « Tri en cours » (avec la progression), puis le bilan ;
2. un avis Sofinco, Cofidis, Floa ou Carrefour Banque n'est jamais un virement : c'est une
   échéance (ou un relevé) ;
3. aucune carte de rendez-vous sans date, sans lieu et sans objet ; un mail commercial qui
   parle de « rendez-vous » est écarté ;
4. rendez-vous à venir d'abord (le plus proche en haut), passés en bas, repliés ;
5. même action principale sur chaque carte (le fichier .ics quand il existe) ;
6. les trois sections coulent dans des colonnes équilibrées, au plus trois, comptées sur la
   largeur de la grille (règles CSS ici ; boîtes mesurées par tests/test_perso_l26_colonnes.py).
"""
from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from jobmail.db import connect, init_db
from jobmail.perso import store
from jobmail.perso.classifier import Classification, PersoClassifier
from jobmail.perso.service import build_item, run_perso_sort
from fastapi.testclient import TestClient

from jobmail.config import Settings
from jobmail.web import app as web_app
from jobmail.web.dates import format_weekday_day
from tests.test_perso import (
    FRANCE_TRAVAIL,
    RDV_GARAGE,
    RELEVE_BANQUE,
    CountingClassifier,
    _mail,
    _text,
    _write,
)

CSS = (Path(__file__).resolve().parents[1] / "jobmail/web/static/style.css").read_text(encoding="utf-8")


@pytest.fixture
def settings(tmp_path) -> Settings:
    s = Settings(db_path=tmp_path / "perso.db", llm_provider="mock")
    init_db(s.db_path)
    return s


@pytest.fixture
def client(settings, monkeypatch):
    shared = web_app.get_settings()
    monkeypatch.setattr(shared, "db_path", settings.db_path)
    monkeypatch.setattr(shared, "llm_provider", "mock")
    return TestClient(web_app.create_app())


def _insert(settings, key: str, **item) -> None:
    with connect(settings.db_path) as conn:
        store.insert_item(conn, key, {"mail_date": "2026-11-20T10:00:00", **item})


def _day(offset: int) -> str:
    """Date ISO à `offset` jours d'aujourd'hui."""
    return (date.today() + timedelta(days=offset)).isoformat()


def _cards(html: str) -> list[tuple[str, str]]:
    """(id, contenu) de chaque carte de la page, dans l'ordre du document."""
    return re.findall(r'<li class="plan-lot perso-item" id="perso-(\d+)">(.*?)</li>', html, re.S)


# ── 1. tri en cours ───────────────────────────────────────────────────────────

def test_a_running_sort_says_so_with_its_progress(client, settings):
    with connect(settings.db_path) as conn:
        run_id = store.start_run(conn, started_at=datetime.now().astimezone().isoformat(), classifier="x")
        store.update_progress(conn, run_id, {"updated_at": datetime.now().astimezone().isoformat(),
                                             "bytes_total": 1000, "bytes_done": 400,
                                             "classified": 1240, "rdv": 3, "virement": 1})
    html = client.get("/tri-perso").text
    text = _text(html)
    assert "Tri en cours" in text and "40 % des boîtes lus" in text
    assert "1 240 mails classés" in text and "3 rendez-vous, 1 virement" in text
    assert "aucun nouveau mail" not in text and "Dernier tri" not in text
    assert f'data-perso-running="{run_id}"' in html and 'value="40"' in html
    state = client.get("/api/tri-perso/statut").json()
    assert state["running"] is True and state["percent"] == 40 and "Tri en cours" in state["text"]

    with connect(settings.db_path) as conn:
        store.finish_run(conn, run_id, datetime.now().astimezone().isoformat(), {"classified": 2, "rdv": 1})
    text = _text(client.get("/tri-perso").text)
    assert "Tri en cours" not in text and "Dernier tri le" in text and "2 nouveaux mails classés" in text
    assert client.get("/api/tri-perso/statut").json()["running"] is False


def test_the_page_says_tri_en_cours_while_the_real_sort_runs(client, settings, tmp_path):
    """Le défaut vu par Sylvain : pendant le tri, la page disait « aucun nouveau mail »."""
    seen: list[str] = []

    class Looking(PersoClassifier):
        label = "test"

        def classify(self, email):
            seen.append(_text(client.get("/tri-perso").text))
            return CountingClassifier().classify(email)

    mbox = tmp_path / "Inbox"
    _write(mbox, RDV_GARAGE, RELEVE_BANQUE)
    run_perso_sort(settings, [str(mbox)], classifier=Looking())
    assert len(seen) == 2
    assert all("Tri en cours" in t and "aucun nouveau mail" not in t for t in seen)
    assert "% des boîtes lus" in seen[0]
    after = _text(client.get("/tri-perso").text)
    assert "Tri en cours" not in after and "1 rendez-vous" in after


def test_a_silent_run_is_shown_as_interrupted(client, settings):
    old = (datetime.now().astimezone() - timedelta(hours=2)).isoformat()
    with connect(settings.db_path) as conn:
        store.start_run(conn, started_at=old, classifier="x")
    html = client.get("/tri-perso").text
    assert "sans doute été interrompu" in _text(html) and "data-perso-running" not in html
    state = client.get("/api/tri-perso/statut").json()
    assert {k: v for k, v in state.items() if k != "text"} == {
        "running": False, "stale": True, "percent": None, "run_id": 1,
    }
    started = format_weekday_day(old)
    assert state["text"].startswith(f"Le tri commencé le {started} ne donne plus de nouvelles depuis ")
    assert "sans doute été interrompu (0 mail classé avant l'arrêt)" in state["text"]
    assert "Tri en cours" not in state["text"]


# ── 2. organismes de crédit : jamais de virement ──────────────────────────────

CREDITORS = [
    ("Sofinco <service.client@sofinco.fr>", "Sofinco"),
    ("Cofidis <noreply@cofidis.fr>", "Cofidis"),
    ("FLOA <contact@floabank.fr>", "Floa"),
    ("Carrefour Banque <ne-pas-repondre@carrefour-banque.fr>", "Carrefour Banque"),
]
SUBJECTS = ["Avis de virement", "Avis de paiement", "Avis de prélèvement",
            "Votre prochaine échéance", "Information sur votre paiement", "Votre mensualité"]
ANSWERS = [
    Classification(categorie="virement", virement="recu", date="2026-12-05"),
    Classification(categorie="virement", virement="annonce", date="05/12/2026"),
    Classification(categorie="echeance", date="2026-12-05"),
    Classification(categorie="autre"),
]


@pytest.mark.parametrize("sender, name", CREDITORS)
def test_a_creditor_notice_is_never_a_transfer(sender, name):
    for subject in SUBJECTS:
        mail = _mail(sender, subject, "Un prélèvement de 89,90 € sera effectué le 05/12/2026 sur le compte 0123456789.")
        for cls in ANSWERS:
            item = build_item(mail, cls)
            assert item is None or item["kind"] != "virement", (subject, cls)
            if cls.categorie != "autre":
                assert item == {"kind": "echeance", "mail_date": mail.received_at.isoformat(),
                                "organisme": name, "rdv_date": "2026-12-05"}, (subject, cls)
        # Le modèle a dit « autre » : une échéance nommée dans le sujet reste une échéance.
        if re.search(r"prélèvement|échéance|mensualité", subject):
            assert build_item(mail, Classification(categorie="autre"))["kind"] == "echeance"


def test_france_travail_stays_a_transfer():
    mail = _mail("France Travail <ne-pas-repondre@francetravail.fr>", "Avis de paiement")
    assert build_item(mail, Classification(categorie="virement", virement="recu"))["kind"] == "virement"


def test_creditor_notice_shown_as_a_deadline_on_the_page(client, settings, tmp_path):
    mbox = tmp_path / "Inbox"
    sofinco = dict(msgid="sofinco-avis@example.test", sender="Sofinco <noreply@sofinco.example>",
                   subject="Avis de virement", body="Montant 120,00 EUR le 08/01/2027.\n")
    _write(mbox, sofinco, FRANCE_TRAVAIL)
    stats = run_perso_sort(settings, [str(mbox)], classifier=CountingClassifier())
    assert stats.virement == 1 and stats.echeance == 1
    text = _text(client.get("/tri-perso").text)
    assert "Virement Sofinco" not in text
    assert "Échéance ou prélèvement Sofinco le vendredi 8 janvier 2027" in text
    assert "Virement France Travail reçu" in text
    assert "1 virement, 0 relevé et 1 échéance repérés" in text
    assert "120" not in text


def test_a_transfer_stored_before_l26_from_a_creditor_becomes_a_deadline(tmp_path):
    db = tmp_path / "l25.db"
    old = sqlite3.connect(db)
    old.executescript(store.SCHEMA.replace(", 'echeance'", ""))
    old.execute("INSERT INTO perso_items (mail_key, kind, mail_date, organisme, objet, rdv_date) "
                "VALUES ('a', 'virement', '2026-12-01', 'Sofinco', 'annoncé', '2026-12-05'),"
                "       ('b', 'virement', '2026-12-01', 'France Travail', 'reçu', '2026-12-02')")
    old.commit()
    old.close()
    init_db(db)
    with connect(db) as conn:
        kinds = {i.organisme: (i.kind, i.objet) for i in store.list_items(conn)}
    assert kinds == {"Sofinco": ("echeance", ""), "France Travail": ("virement", "reçu")}


# ── 3. rendez-vous inutilisables ou commerciaux ───────────────────────────────

def test_appointment_without_date_or_place_is_dropped():
    mail = _mail("Carrefour Banque <info@carrefour-banque.fr>", "Votre conseiller vous attend")
    assert build_item(mail, Classification(categorie="rendez_vous")) is None
    assert build_item(mail, Classification(categorie="rendez_vous", objet="Rendez-vous")) is None
    health = _mail("Doctolib <no-reply@doctolib.fr>", "Rappel")
    assert build_item(health, Classification(categorie="rendez_vous", sante=True, lieu="Clinique X")) is None


@pytest.mark.parametrize("subject, body", [
    ("Prenez rendez-vous avec votre conseiller", ""),
    ("Black Friday : -30 % sur tout, rendez-vous en magasin", ""),
    ("Votre rendez-vous beauté", "Le 12/12/2026. Pour vous désinscrire, cliquez ici."),
])
def test_commercial_mail_mentioning_an_appointment_is_dropped(subject, body):
    mail = _mail("Boutique <promo@boutique.example>", subject, body)
    cls = Classification(categorie="rendez_vous", objet="Rendez-vous", date="2026-12-12", lieu="Centre commercial")
    assert build_item(mail, cls) is None


def test_undated_appointment_with_a_place_names_its_sender():
    mail = _mail("Garage du Centre <atelier@garage-centre.example>", "Votre véhicule")
    item = build_item(mail, Classification(categorie="rendez_vous", lieu="4 rue des Lilas, Toulouse"))
    assert item["objet"] == "Rendez-vous" and item["organisme"] == "Garage du Centre"
    assert item["lieu"] == "4 rue des Lilas, Toulouse" and item["rdv_date"] == ""


def test_no_card_without_date_place_and_subject(client, settings):
    # Gardé par un tri d'avant L26 : plus affiché, ni à traiter ni dans « Déjà traités ».
    _insert(settings, "vide", kind="rdv", objet="Rendez-vous", organisme="Carrefour Banque")
    _insert(settings, "vide2", kind="rdv", objet="Rendez-vous")
    _insert(settings, "ok", kind="rdv", objet="Révision", rdv_date="2099-01-10")
    html = client.get("/tri-perso").text
    cards = _cards(html)
    assert len(cards) == 1
    for _, card in cards:
        card = _text(card)
        assert "Date non repérée" not in card or "map-pin" in card
    assert "Carrefour Banque" not in _text(html)


# ── 4. ordre : à venir (le plus proche en haut), puis passés repliés ──────────

def test_upcoming_first_nearest_on_top_then_past_folded(client, settings):
    d = _day
    _insert(settings, "far", kind="rdv", objet="Loin", rdv_date=d(30))
    _insert(settings, "past-old", kind="rdv", objet="Ancien", rdv_date=d(-40))
    _insert(settings, "near", kind="rdv", objet="Proche", rdv_date=d(2), rdv_time="09:00")
    _insert(settings, "undated", kind="rdv", objet="Sans date", lieu="1 place X")
    _insert(settings, "past", kind="rdv", objet="Hier", rdv_date=d(-1))
    _insert(settings, "today", kind="rdv", objet="Aujourdhui", rdv_date=d(0), rdv_time="18:00")
    html = client.get("/tri-perso").text
    order = [re.search(r'class="perso-what">([^<·]+)', c).group(1).strip() for _, c in _cards(html)]
    assert order == ["Aujourdhui", "Proche", "Loin", "Sans date", "Hier", "Ancien"]
    past = re.search(r'<details class="perso-past-list"(.*?)</details>', html, re.S)
    assert past and not past.group(1).startswith(" open")
    assert "Rendez-vous passés (2)" in past.group(1)
    assert "Hier" in past.group(1) and "Proche" not in past.group(1)


def test_marking_a_past_appointment_done_keeps_the_fold_open_on_the_next(client, settings):
    d = _day
    _insert(settings, "p1", kind="rdv", objet="Hier", rdv_date=d(-1))
    _insert(settings, "p2", kind="rdv", objet="Avant-hier", rdv_date=d(-2))
    first = int(_cards(client.get("/tri-perso").text)[0][0])
    resp = client.post(f"/tri-perso/{first}/traite", data={"traite": "1"}, follow_redirects=False)
    assert resp.headers["location"].endswith(f"#perso-{first + 1}")
    # L'élément annulable (le premier) n'est plus dans la liste ; « Remettre à traiter » le rouvre.
    resp = client.post(f"/tri-perso/{first}/traite", data={"traite": "0"}, follow_redirects=False)
    html = client.get(resp.headers["location"]).text
    assert '<details class="perso-past-list" open>' in html


# ── 5. même action principale sur chaque carte ────────────────────────────────

def test_same_main_action_on_every_card(client, settings):
    d = _day
    _insert(settings, "a", kind="rdv", objet="Révision", rdv_date=d(3))
    _insert(settings, "b", kind="rdv", objet="Passé", rdv_date=d(-3))
    _insert(settings, "c", kind="rdv", objet="Sans date", lieu="1 place X")
    _insert(settings, "e", kind="virement", organisme="France Travail", objet="reçu", rdv_date=d(-1))
    _insert(settings, "f", kind="releve", organisme="La Banque Postale")
    _insert(settings, "g", kind="echeance", organisme="Sofinco", rdv_date=d(4))
    cards = _cards(client.get("/tri-perso").text)
    assert len(cards) == 6
    for _, card in cards:
        primaries = re.findall(r'<(a|button)[^>]*class="btn btn-sm btn-primary"[^>]*>(.*?)</\1>', card, re.S)
        assert len(primaries) <= 1
        for _, label in primaries:
            assert "Fichier agenda (.ics)" in label
        dated_rdv = "agenda.ics" in card
        assert len(primaries) == (1 if dated_rdv else 0)
        assert "Marquer comme traité" in card


# ── 6. largeur disponible ─────────────────────────────────────────────────────

def _media(min_width: int) -> str:
    m = re.search(r"@media \(min-width: %dpx\) \{(.*?)\n\}" % min_width, CSS, re.S)
    return m.group(1) if m else ""


def test_sections_flow_in_columns_sized_by_the_grid_not_the_window(client, settings):
    """Revue UX M1 et m4 : colonnes qui se remplissent, comptées sur la largeur de la grille
    (barre latérale ôtée), au plus trois. Les boîtes sont mesurées dans Chromium par
    tests/test_perso_l26_colonnes.py."""
    _insert(settings, "f", kind="releve", organisme="La Banque Postale")
    html = client.get("/tri-perso").text
    columns = html.split('<div class="perso-columns">', 1)[1]
    for section in ("perso-rdv", "perso-virements", "perso-releves"):
        assert f'aria-labelledby="{section}"' in columns.split("Déjà traités")[0]
    assert re.search(r"\.perso-page \{ max-width: none; \}", CSS)
    base = re.search(r"\.perso-columns \{[^}]*\}", CSS).group(0)
    width, most = re.search(r"columns: (\d+(?:\.\d+)?)rem (\d+);", base).groups()
    assert float(width) * 16 >= 288 and most == "3"
    assert "grid-template-columns" not in base
    medias = re.findall(r"(?ms)^@media[^{]*\{.*?^\}", CSS)
    assert medias and not [m for m in medias if ".perso-columns" in m]
    # On coupe entre deux cartes, jamais dans une carte.
    assert re.search(r"\.perso-columns \.perso-item,[^{]*\{ break-inside: avoid; \}", CSS)


# ── Corrections de revue (L26) ────────────────────────────────────────────────

def _rule(selector: str) -> tuple[int, str]:
    """(position, corps) de la dernière règle dont le sélecteur est exactement `selector`."""
    found = list(re.finditer(r"(?m)^%s \{([^}]*)\}" % re.escape(selector), CSS))
    assert found, selector
    return found[-1].start(), found[-1].group(1)


def test_an_interrupted_run_has_the_alert_colour_and_the_command(client, settings):
    old = (datetime.now().astimezone() - timedelta(hours=2)).isoformat()
    with connect(settings.db_path) as conn:
        store.start_run(conn, started_at=old, classifier="x")
    html = client.get("/tri-perso").text
    banner = html.split('class="perso-run perso-run-stale"', 1)[1].split("</div>", 1)[0]
    assert "<code>.venv/bin/python -m jobmail perso</code>" in banner
    # La couleur d'alerte gagne sur .perso-run : sélecteur plus précis, ou règle placée après.
    pos_run, run_body = _rule(".perso-run")
    pos_stale, stale_body = _rule(".perso-run.perso-run-stale")
    assert "background: var(--accent-bg)" in run_body
    assert "background: var(--warn-bg)" in stale_body and "border-left-color: var(--warn)" in stale_body
    assert not re.search(r"(?m)^\.perso-run-stale \{", CSS)  # l'ancienne règle, écrasée


def test_a_running_banner_writes_the_count_like_the_summary(client, settings):
    with connect(settings.db_path) as conn:
        run_id = store.start_run(conn, started_at=datetime.now().astimezone().isoformat(), classifier="x")
        store.update_progress(conn, run_id, {"updated_at": datetime.now().astimezone().isoformat(),
                                             "bytes_total": 10, "bytes_done": 1, "classified": 1234,
                                             "virement": 1500, "releve": 7})
    nombre = web_app.templates.env.filters["nombre"]
    assert nombre(1234) == "1\u00a0234"  # espace insécable : l'espace fine ne se voit pas
    html = client.get("/tri-perso").text
    api = client.get("/api/tri-perso/statut").json()["text"]
    for text in (html, api):
        assert f"{nombre(1234)} mails classés" in text and f"{nombre(1500)} virements" in text
        assert "1234" not in text and "1500" not in text and "7 relevés" in text
    with connect(settings.db_path) as conn:
        store.finish_run(conn, run_id, datetime.now().astimezone().isoformat(), {"classified": 999})
    assert "999 nouveaux mails" in _text(client.get("/tri-perso").text)


def _old_run(conn, *, start: datetime, minutes: int, virements: int, echeances: int = 0) -> int:
    run_id = store.start_run(conn, started_at=start.isoformat(timespec="seconds"), classifier="x")
    store.finish_run(conn, run_id, (start + timedelta(minutes=minutes)).isoformat(timespec="seconds"),
                     {"classified": 50, "virement": virements, "echeance": echeances, "releve": 2})
    return run_id


def _created(conn, key: str, when: datetime) -> None:
    utc = when.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("UPDATE perso_items SET created_at = ? WHERE mail_key = ?", (utc, key))


def test_the_summary_says_what_the_lists_show_after_the_migration(client, settings):
    """Revue UX m2 : un tri d'avant L26 avait compté les avis Sofinco en virements ; une fois
    ces lignes changées en échéances, son bilan doit le dire aussi."""
    start = datetime(2026, 11, 30, 21, 0).astimezone()
    with connect(settings.db_path) as conn:
        first = _old_run(conn, start=start - timedelta(days=1), minutes=10, virements=1)
        last = _old_run(conn, start=start, minutes=60, virements=3)
        for key, org, when in (("a", "Sofinco", start + timedelta(minutes=5)),
                               ("b", "Cofidis", start + timedelta(minutes=50)),
                               ("c", "France Travail", start + timedelta(minutes=6)),
                               ("d", "Floa", start - timedelta(days=1, minutes=-5))):
            store.insert_item(conn, key, {"kind": "virement", "mail_date": "2026-11-20T10:00:00",
                                          "organisme": org, "objet": "annoncé"})
            _created(conn, key, when)
        # Le CHECK de la base d'avant L26 est déjà levé : seule la conversion reste à faire.
    init_db(settings.db_path)
    init_db(settings.db_path)  # rejouée : rien ne bouge deux fois
    with connect(settings.db_path) as conn:
        runs = {r["id"]: (r["virement_count"], r["echeance_count"])
                for r in conn.execute("SELECT * FROM perso_runs").fetchall()}
    assert runs == {first: (0, 1), last: (1, 2)}
    text = _text(client.get("/tri-perso").text)
    assert "1 virement, 2 relevés et 2 échéances repérés" in text
    assert len(re.findall(r"Échéance ou prélèvement", text)) == 3
    assert len(re.findall(r"Virement France Travail", text)) == 1


def test_the_summary_of_a_run_after_l26_is_left_alone(settings):
    """Un tri d'après L26 a déjà compté ses échéances : la réparation ne le touche pas, même
    si un virement d'un créancier tombe dans son créneau."""
    start = datetime(2026, 12, 2, 7, 0).astimezone()
    with connect(settings.db_path) as conn:
        run = _old_run(conn, start=start, minutes=30, virements=2, echeances=1)
        store.insert_item(conn, "e", {"kind": "echeance", "mail_date": "2026-11-20T10:00:00",
                                      "organisme": "Sofinco"})
        _created(conn, "e", start + timedelta(minutes=3))
    init_db(settings.db_path)
    with connect(settings.db_path) as conn:
        row = conn.execute("SELECT virement_count, echeance_count FROM perso_runs WHERE id = ?",
                           (run,)).fetchone()
    assert tuple(row) == (2, 1)


def test_one_list_of_creditors():
    """Revue de code (mineur 2) : la migration et le classement lisent la même liste."""
    from jobmail.perso import sanitize

    assert not hasattr(store, "CREDITORS") or store.CREDITORS is sanitize.CREDITORS
    source = (Path(__file__).resolve().parents[1] / "jobmail/perso/store.py").read_text(encoding="utf-8")
    assert "Sofinco" not in source
