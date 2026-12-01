"""L25 — Tri perso : rendez-vous et relevés repérés dans les boîtes Thunderbird locales.

Le MBOX est fabriqué ici (mails synthétiques : aucun vrai mail dans le dépôt). Chaque test
suit un critère du lot :
1. lecteur MBOX existant + curseur propre au tri perso (nouveaux mails seulement, relance
   sans doublon, compactage) ;
2. IA locale seulement, refus de claude et openai ;
3. rendez-vous : date, heure, lieu, objet, .ics RFC 5545 en Europe/Paris ;
4. relevés : « relevé disponible chez X », date du mail, sans montant ni numéro de compte ;
5. santé : rendez-vous seulement, aucun détail médical gardé ni affiché ;
6. page « Tri perso » : état vide expliqué, « marquer comme traité » ;
7. commande CLI.
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from jobmail import cli
from jobmail.config import Settings
from jobmail.db import connect, get_mbox_state, init_db
from jobmail.models import RawEmail
from jobmail.perso import store
from jobmail.perso.classifier import (
    Classification,
    ClassifierUnavailable,
    CloudProviderRefused,
    MockPersoClassifier,
    OllamaPersoClassifier,
    PersoClassifier,
    get_perso_classifier,
)
from jobmail.perso.ics import IcsEvent, build_ics, fold
from jobmail.perso.service import build_item, run_perso_sort
from jobmail.web import app as web_app

# ── MBOX synthétique ─────────────────────────────────────────────────────────

RDV_GARAGE = dict(
    msgid="rdv-garage@example.test",
    sender="Garage du Centre <atelier@garage-centre.example>",
    subject="Confirmation de votre rendez-vous",
    body="Bonjour, votre rendez-vous est confirmé le 12/01/2027 à 9h30.\nAdresse : 4 rue des Lilas, Toulouse\n",
)
RELEVE_BANQUE = dict(
    msgid="releve-banque@example.test",
    sender="Banque Exemple <noreply@banque-exemple.example>",
    subject="Votre relevé de compte est disponible",
    body="Votre relevé du compte 30004 01234 56789012345 est disponible. Solde : 1 234,56 EUR.\n",
)
RDV_SANTE = dict(
    msgid="rdv-sante@example.test",
    sender="Doctolib <no-reply@doctolib.example>",
    subject="Rappel : rendez-vous avec Dr Martin, cardiologue",
    body="Rendez-vous le 15/01/2027 à 14h00 pour votre bilan cardiaque.\nAdresse : Clinique du Cœur, 3 allée des Pins\n",
)
NEWSLETTER = dict(
    msgid="news@example.test",
    sender="Boutique <promo@boutique.example>",
    subject="Soldes : -50 % sur tout",
    body="Profitez de nos offres.\n",
)


def _entry(mail: dict, day: int = 5) -> str:
    return (
        "From - Mon Jan 04 10:00:00 2027\n"
        f"Date: Mon, {day:02d} Jan 2027 10:00:00 +0100\n"
        f"From: {mail['sender']}\n"
        "To: moi@example.test\n"
        f"Subject: {mail['subject']}\n"
        f"Message-Id: <{mail['msgid']}>\n"
        "Content-Type: text/plain; charset=utf-8\n"
        "\n"
        f"{mail['body']}\n"
    )


def _write(path: Path, *mails: dict) -> None:
    path.write_text("".join(_entry(m) for m in mails), encoding="utf-8")


def _append(path: Path, *mails: dict) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write("".join(_entry(m) for m in mails))


class CountingClassifier(PersoClassifier):
    """Le classifieur de démonstration, en comptant ses appels."""

    label = "test"

    def __init__(self) -> None:
        self.calls: list[str] = []
        self._inner = MockPersoClassifier()

    def classify(self, email: RawEmail) -> Classification:
        self.calls.append(email.message_id)
        return self._inner.classify(email)


@pytest.fixture
def settings(tmp_path) -> Settings:
    s = Settings(db_path=tmp_path / "perso.db", llm_provider="mock")
    init_db(s.db_path)
    return s


def _items(settings) -> list[store.PersoItem]:
    with connect(settings.db_path) as conn:
        return store.list_items(conn)


# ── 1. curseur propre, nouveaux mails seulement, relance sans doublon ─────────

def test_second_run_reads_only_new_mails_without_duplicates(settings, tmp_path):
    mbox = tmp_path / "Inbox"
    _write(mbox, RDV_GARAGE, NEWSLETTER)
    clf = CountingClassifier()

    first = run_perso_sort(settings, [str(mbox)], classifier=clf)
    assert first.classified == 2 and first.rdv == 1
    again = run_perso_sort(settings, [str(mbox)], classifier=clf)
    assert again.classified == 0 and len(clf.calls) == 2

    _append(mbox, RELEVE_BANQUE)
    third = run_perso_sort(settings, [str(mbox)], classifier=clf)
    assert third.classified == 1 and third.releve == 1
    assert len(clf.calls) == 3
    assert sorted(i.kind for i in _items(settings)) == ["rdv", "releve"]


def test_cursor_is_separate_from_the_job_fetch_cursor(settings, tmp_path):
    mbox = tmp_path / "Inbox"
    _write(mbox, RDV_GARAGE)
    run_perso_sort(settings, [str(mbox)], classifier=CountingClassifier())
    with connect(settings.db_path) as conn:
        assert store.get_cursor(conn, str(mbox.resolve())) is not None
        assert get_mbox_state(conn, str(mbox.resolve())) is None  # le fetch des offres n'a pas bougé


def test_compacted_mailbox_is_reread_without_duplicates_or_new_llm_calls(settings, tmp_path):
    mbox = tmp_path / "Inbox"
    _write(mbox, NEWSLETTER, RDV_GARAGE, RELEVE_BANQUE)
    clf = CountingClassifier()
    run_perso_sort(settings, [str(mbox)], classifier=clf)
    _write(mbox, RDV_GARAGE)  # compactage : le fichier rétrécit
    stats = run_perso_sort(settings, [str(mbox)], classifier=clf)
    assert stats.classified == 0 and len(clf.calls) == 3
    assert len(_items(settings)) == 2


def test_model_failure_stops_the_run_and_retries_the_mail_next_time(settings, tmp_path):
    mbox = tmp_path / "Inbox"
    _write(mbox, RDV_GARAGE, RELEVE_BANQUE)

    class FailOnBank(CountingClassifier):
        def classify(self, email):
            if "banque" in email.sender.lower():
                raise ClassifierUnavailable("Ollama hors ligne")
            return super().classify(email)

    stats = run_perso_sort(settings, [str(mbox)], classifier=FailOnBank())
    assert stats.error and stats.rdv == 1
    with connect(settings.db_path) as conn:
        assert "Ollama hors ligne" in store.last_run(conn)["error"]
    stats = run_perso_sort(settings, [str(mbox)], classifier=CountingClassifier())
    assert stats.releve == 1 and not stats.error


def test_limit_leaves_the_rest_for_the_next_run(settings, tmp_path):
    mbox = tmp_path / "Inbox"
    _write(mbox, RDV_GARAGE, RELEVE_BANQUE, NEWSLETTER)
    assert run_perso_sort(settings, [str(mbox)], classifier=CountingClassifier(), limit=1).classified == 1
    assert run_perso_sort(settings, [str(mbox)], classifier=CountingClassifier()).classified == 2


# ── 2. IA locale seulement ────────────────────────────────────────────────────

@pytest.mark.parametrize("provider", ["claude", "openai"])
def test_cloud_providers_are_refused(provider, tmp_path):
    s = Settings(db_path=tmp_path / "x.db", llm_provider=provider)
    with pytest.raises(CloudProviderRefused):
        get_perso_classifier(s)
    with pytest.raises(CloudProviderRefused):
        run_perso_sort(s, [])
    assert not (tmp_path / "x.db").exists()  # refusé avant de toucher à quoi que ce soit


def test_ollama_is_the_real_classifier(tmp_path):
    s = Settings(db_path=tmp_path / "x.db", llm_provider="ollama", ollama_model="llama3.1")
    assert isinstance(get_perso_classifier(s), OllamaPersoClassifier)


def test_ollama_classifier_calls_only_the_local_ollama(monkeypatch, tmp_path):
    seen = {}

    def fake_post(url, json, timeout):  # noqa: A002
        seen["url"] = url
        seen["prompt"] = json["prompt"]
        answer = {"categorie": "rendez_vous", "sante": False, "organisme": "Garage",
                  "objet": "Révision", "date": "2027-01-12", "heure": "09:30", "lieu": "Toulouse"}
        return httpx.Response(200, json={"response": __import__("json").dumps(answer)},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    s = Settings(db_path=tmp_path / "x.db", llm_provider="ollama", ollama_base_url="http://localhost:11434")
    mail = RawEmail(uid="u", message_id="m", subject="RDV", sender="a@b", received_at=__import__("datetime").datetime(2027, 1, 5),
                    body_text="texte")
    cls = OllamaPersoClassifier(s).classify(mail)
    assert seen["url"] == "http://localhost:11434/api/generate"
    assert cls.categorie == "rendez_vous" and cls.heure == "09:30"


def test_ollama_bad_answer_raises_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(httpx, "post", lambda url, **kw: httpx.Response(
        500, request=httpx.Request("POST", url)))
    s = Settings(db_path=tmp_path / "x.db", llm_provider="ollama")
    mail = RawEmail(uid="u", message_id="m", subject="s", sender="a@b",
                    received_at=__import__("datetime").datetime(2027, 1, 5), body_text="")
    with pytest.raises(ClassifierUnavailable):
        OllamaPersoClassifier(s).classify(mail)


# ── 3. rendez-vous et .ics ────────────────────────────────────────────────────

def test_appointment_fields_are_kept(settings, tmp_path):
    mbox = tmp_path / "Inbox"
    _write(mbox, RDV_GARAGE)
    run_perso_sort(settings, [str(mbox)], classifier=CountingClassifier())
    (item,) = _items(settings)
    assert (item.rdv_date, item.rdv_time) == ("2027-01-12", "09:30")
    assert item.lieu == "4 rue des Lilas, Toulouse"
    assert item.objet == "Confirmation de votre rendez-vous"
    assert item.mail_date.startswith("2027-01-05")


@pytest.mark.parametrize("raw, expected", [
    ("2027-01-12", "2027-01-12"), ("03-12-2026", "2026-12-03"), ("3/12/2026", "2026-12-03"),
    ("03.12.2026", "2026-12-03"), ("31/02/2027", ""), ("demain", ""), ("", ""),
])
def test_appointment_date_formats(raw, expected):
    from jobmail.perso.sanitize import clean_date

    assert clean_date(raw) == expected


def _unfold(ics: str) -> list[str]:
    return ics.replace("\r\n ", "").split("\r\n")


def test_ics_is_rfc5545_with_europe_paris():
    ics = build_ics(IcsEvent(uid="x@jobmail.local", summary="Révision, vidange; pneus", day="2027-07-12",
                             time="09:30", location="4 rue des Lilas, Toulouse"))
    assert ics.endswith("\r\n") and "\n" not in ics.replace("\r\n", "")
    lines = _unfold(ics)
    assert lines[0] == "BEGIN:VCALENDAR" and lines[-2] == "END:VCALENDAR"
    for needed in ("VERSION:2.0", "BEGIN:VTIMEZONE", "TZID:Europe/Paris", "BEGIN:VEVENT",
                   "DTSTART;TZID=Europe/Paris:20270712T093000",
                   "DTEND;TZID=Europe/Paris:20270712T103000",
                   "SUMMARY:Révision\\, vidange\\; pneus",
                   "LOCATION:4 rue des Lilas\\, Toulouse", "UID:x@jobmail.local"):
        assert needed in lines, needed
    assert any(re.fullmatch(r"DTSTAMP:\d{8}T\d{6}Z", line) for line in lines)
    assert all(len(raw.encode()) <= 75 for raw in ics.split("\r\n"))


def test_ics_without_time_is_an_all_day_event():
    lines = _unfold(build_ics(IcsEvent(uid="y", summary="RDV", day="2027-01-31")))
    assert "DTSTART;VALUE=DATE:20270131" in lines and "DTEND;VALUE=DATE:20270201" in lines


def test_fold_never_splits_a_utf8_character():
    folded = fold("SUMMARY:" + "é" * 80)
    assert all(len(part.encode()) <= 75 for part in folded.split("\r\n"))
    assert folded.replace("\r\n ", "") == "SUMMARY:" + "é" * 80


# ── 4. relevés : sans montant ni numéro de compte ────────────────────────────

def test_statement_keeps_only_organisation_and_mail_date(settings, tmp_path):
    mbox = tmp_path / "Inbox"
    _write(mbox, RELEVE_BANQUE)
    run_perso_sort(settings, [str(mbox)], classifier=CountingClassifier())
    (item,) = _items(settings)
    assert item.kind == "releve" and item.organisme == "Banque Exemple"
    assert item.mail_date.startswith("2027-01-05")
    assert (item.objet, item.lieu, item.rdv_date) == ("", "", "")


def test_statement_strips_numbers_the_model_copied():
    mail = RawEmail(uid="u", message_id="m", subject="Relevé", sender="X <a@b.example>",
                    received_at=__import__("datetime").datetime(2027, 1, 5), body_text="")
    item = build_item(mail, Classification(categorie="releve",
                                           organisme="Crédit Test compte 30004 0123456789 solde 1 234,56 €"))
    assert not re.search(r"\d|€", item["organisme"])
    assert item["organisme"].startswith("Crédit Test")


def test_no_mail_body_amount_or_account_number_is_stored(settings, tmp_path):
    mbox = tmp_path / "Inbox"
    _write(mbox, RDV_GARAGE, RELEVE_BANQUE, RDV_SANTE, NEWSLETTER)
    run_perso_sort(settings, [str(mbox)], classifier=CountingClassifier())
    dump = "\n".join(sqlite3.connect(settings.db_path).iterdump())
    for secret in ("56789012345", "1 234,56", "Solde", "Profitez", "promo@boutique",
                   "rdv-garage@example.test"):
        assert secret not in dump, secret


# ── 5. santé ──────────────────────────────────────────────────────────────────

MEDICAL_WORDS = ("Martin", "cardio", "Clinique", "Cœur", "bilan", "Doctolib", "Dr ")


def test_health_appointment_keeps_no_medical_detail(settings, tmp_path):
    mbox = tmp_path / "Inbox"
    _write(mbox, RDV_SANTE)
    run_perso_sort(settings, [str(mbox)], classifier=CountingClassifier())
    (item,) = _items(settings)
    assert item.sante and item.objet == "Rendez-vous santé"
    assert (item.rdv_date, item.rdv_time) == ("2027-01-15", "14:00")
    dump = "\n".join(sqlite3.connect(settings.db_path).iterdump())
    for word in MEDICAL_WORDS:
        assert word.lower() not in dump.lower(), word


def test_health_is_forced_even_if_the_model_says_otherwise():
    mail = RawEmail(uid="u", message_id="m", subject="Votre RDV Doctolib", sender="no-reply@doctolib.example",
                    received_at=__import__("datetime").datetime(2027, 1, 5), body_text="")
    item = build_item(mail, Classification(categorie="rendez_vous", sante=False, organisme="Dr Durand",
                                           objet="Consultation dermatologie", date="2027-02-01",
                                           heure="8h15", lieu="Cabinet de dermatologie"))
    assert item["sante"] and item["objet"] == "Rendez-vous santé"
    assert item["organisme"] == "" and item["lieu"] == "" and item["rdv_time"] == "08:15"


def test_health_mail_that_is_not_an_appointment_is_dropped():
    mail = RawEmail(uid="u", message_id="m", subject="Votre relevé de remboursements", sender="Mutuelle <a@mutuelle.example>",
                    received_at=__import__("datetime").datetime(2027, 1, 5), body_text="")
    assert build_item(mail, Classification(categorie="releve", sante=True)) is None
    assert build_item(mail, Classification(categorie="releve", sante=False, organisme="Mutuelle")) is None
    assert build_item(mail, Classification(categorie="autre")) is None


# ── 6. page web ───────────────────────────────────────────────────────────────

@pytest.fixture
def client(settings, monkeypatch):
    shared = web_app.get_settings()
    monkeypatch.setattr(shared, "db_path", settings.db_path)
    monkeypatch.setattr(shared, "llm_provider", "mock")
    return TestClient(web_app.create_app())


def test_empty_page_explains_how_to_start(client):
    html = client.get("/tri-perso").text
    assert "Aucun tri lancé pour l'instant." in html
    assert "python -m jobmail perso" in html
    assert 'href="/tri-perso"' in html and 'aria-current="page"' in html


def test_empty_after_a_run_says_nothing_was_found(client, settings, tmp_path):
    mbox = tmp_path / "Inbox"
    _write(mbox, NEWSLETTER)
    run_perso_sort(settings, [str(mbox)], classifier=CountingClassifier())
    html = client.get("/tri-perso").text
    assert "Rien à reporter pour l'instant." in html
    assert "1 nouveau mail classé" in html
    run_perso_sort(settings, [str(mbox)], classifier=CountingClassifier())
    assert "aucun nouveau mail depuis le tri précédent" in client.get("/tri-perso").text


def test_page_lists_items_and_marks_them_done(client, settings, tmp_path):
    mbox = tmp_path / "Inbox"
    _write(mbox, RDV_GARAGE, RELEVE_BANQUE, RDV_SANTE, NEWSLETTER)
    run_perso_sort(settings, [str(mbox)], classifier=CountingClassifier())
    html = client.get("/tri-perso").text
    assert "Relevé disponible chez Banque Exemple" in html
    assert "12 janvier 2027 à 9 h 30" in html
    assert "Rendez-vous santé" in html
    for word in MEDICAL_WORDS + ("Soldes", "1 234,56", "56789012345"):
        assert word not in html, word

    releve = next(i for i in _items(settings) if i.kind == "releve")
    resp = client.post(f"/tri-perso/{releve.id}/traite", data={"traite": "1"}, follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/tri-perso"
    html = client.get("/tri-perso").text
    assert "Aucun relevé à récupérer." in html and "Déjà traités (1)" in html
    client.post(f"/tri-perso/{releve.id}/traite", data={"traite": "0"})
    assert "Aucun relevé à récupérer." not in client.get("/tri-perso").text
    assert client.post("/tri-perso/9999/traite", data={"traite": "1"}).status_code == 404


def test_ics_download(client, settings, tmp_path):
    mbox = tmp_path / "Inbox"
    _write(mbox, RDV_GARAGE, RELEVE_BANQUE)
    run_perso_sort(settings, [str(mbox)], classifier=CountingClassifier())
    rdv, releve = sorted(_items(settings), key=lambda i: i.kind)
    resp = client.get(f"/tri-perso/{rdv.id}/agenda.ics")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/calendar")
    assert 'filename="rendez-vous-2027-01-12.ics"' in resp.headers["content-disposition"]
    assert "DTSTART;TZID=Europe/Paris:20270112T093000" in resp.text
    assert client.get(f"/tri-perso/{releve.id}/agenda.ics").status_code == 404


def test_run_error_is_shown(client, settings):
    with connect(settings.db_path) as conn:
        run_id = store.start_run(conn, started_at="2027-01-05T10:00:00+01:00", classifier="x")
        store.finish_run(conn, run_id, "2027-01-05T10:00:01+01:00", {"error": "Ollama hors ligne."})
    html = client.get("/tri-perso").text
    assert 'role="alert"' in html and "Ollama hors ligne." in html


def test_page_warns_when_provider_is_a_cloud_one(client, monkeypatch):
    monkeypatch.setattr(web_app.get_settings(), "llm_provider", "claude")
    html = client.get("/tri-perso").text
    assert "LLM_PROVIDER=claude" in html and "refuse" in html


# ── 7. commande CLI ───────────────────────────────────────────────────────────

def test_cli_runs_the_sort(monkeypatch, settings, tmp_path, capsys):
    mbox = tmp_path / "Inbox"
    _write(mbox, RDV_GARAGE, RELEVE_BANQUE)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    assert cli.main(["perso", "--mbox", str(mbox), "--since-days", "0"]) == 0
    out = capsys.readouterr().out
    assert "rendez-vous=1" in out and "relevés=1" in out
    assert cli.main(["perso", "--mbox", str(mbox), "--since-days", "0"]) == 0
    assert "classés=0" in capsys.readouterr().out


@pytest.mark.parametrize("provider", ["claude", "openai"])
def test_cli_refuses_cloud_providers(monkeypatch, tmp_path, capsys, provider):
    s = Settings(db_path=tmp_path / "x.db", llm_provider=provider)
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    assert cli.main(["perso", "--mbox", str(tmp_path / "Inbox")]) == 2
    assert "Refusé" in capsys.readouterr().out


def test_cli_stops_when_ollama_is_down(monkeypatch, tmp_path, capsys):
    s = Settings(db_path=tmp_path / "x.db", llm_provider="ollama", ollama_base_url="http://127.0.0.1:9")
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    monkeypatch.setattr(OllamaPersoClassifier, "available", lambda self: False)
    assert cli.main(["perso", "--mbox", str(tmp_path / "Inbox")]) == 2
    assert "Ollama ne répond pas" in capsys.readouterr().out


def test_no_real_mail_in_fixtures():
    text = json.dumps([RDV_GARAGE, RELEVE_BANQUE, RDV_SANTE, NEWSLETTER])
    assert re.findall(r"@[\w.-]+", text) and all(
        d.endswith(".example") or d.endswith(".test") for d in re.findall(r"@([\w.-]+)", text)
    )
