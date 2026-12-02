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
from html import unescape
from datetime import datetime
import sqlite3
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from jobmail import cli
from jobmail.config import Settings
from jobmail.db import connect, get_mbox_state, init_db
from jobmail.models import RawEmail
from jobmail.perso import classifier as perso_classifier
from jobmail.perso import store
from jobmail.perso.classifier import (
    Classification,
    ClassifierUnavailable,
    CloudProviderRefused,
    MailUnreadable,
    MockPersoClassifier,
    OllamaPersoClassifier,
    PersoClassifier,
    get_perso_classifier,
)
from jobmail.perso.ics import IcsEvent, build_ics, fold
from jobmail.perso.sanitize import clean_subject, clean_text, is_medical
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

    def fake_post(url, **kwargs):
        seen["url"] = url
        seen["prompt"] = kwargs["json"]["prompt"]
        answer = {"categorie": "rendez_vous", "sante": False, "organisme": "Garage",
                  "objet": "Révision", "date": "2027-01-12", "heure": "09:30", "lieu": "Toulouse"}
        return httpx.Response(200, json={"response": json.dumps(answer)},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    s = Settings(db_path=tmp_path / "x.db", llm_provider="ollama", ollama_base_url="http://localhost:11434")
    mail = RawEmail(uid="u", message_id="m", subject="RDV", sender="a@b", received_at=datetime(2027, 1, 5),
                    body_text="texte")
    cls = OllamaPersoClassifier(s).classify(mail)
    assert seen["url"] == "http://localhost:11434/api/generate"
    assert cls.categorie == "rendez_vous" and cls.heure == "09:30"


def test_ollama_bad_answer_raises_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(httpx, "post", lambda url, **kw: httpx.Response(
        500, request=httpx.Request("POST", url)))
    s = Settings(db_path=tmp_path / "x.db", llm_provider="ollama")
    mail = RawEmail(uid="u", message_id="m", subject="s", sender="a@b",
                    received_at=datetime(2027, 1, 5), body_text="")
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
                    received_at=datetime(2027, 1, 5), body_text="")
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
                    received_at=datetime(2027, 1, 5), body_text="")
    item = build_item(mail, Classification(categorie="rendez_vous", sante=False, organisme="Dr Durand",
                                           objet="Consultation dermatologie", date="2027-02-01",
                                           heure="8h15", lieu="Cabinet de dermatologie"))
    assert item["sante"] and item["objet"] == "Rendez-vous santé"
    assert item["organisme"] == "" and item["lieu"] == "" and item["rdv_time"] == "08:15"


def test_health_mail_that_is_not_an_appointment_is_dropped():
    mail = RawEmail(uid="u", message_id="m", subject="Votre relevé de remboursements", sender="Mutuelle <a@mutuelle.example>",
                    received_at=datetime(2027, 1, 5), body_text="")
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
    assert resp.status_code == 303 and resp.headers["location"].startswith(f"/tri-perso?fait={releve.id}&etat=1#")
    html = client.get("/tri-perso").text
    assert "Aucun relevé ni échéance à noter." in html and "Déjà traités (1)" in html
    client.post(f"/tri-perso/{releve.id}/traite", data={"traite": "0"})
    assert "Aucun relevé ni échéance à noter." not in client.get("/tri-perso").text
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


# ── Corrections des revues du 01-12 ───────────────────────────────────────────
# Organismes nommés par Sylvain (note du lot) : La Banque Postale (livrets compris), Sofinco,
# Cofidis, Floa, Carrefour Banque, et l'avis de paiement / de virement de France Travail.


def _mail(sender: str, subject: str, body: str = "", day: datetime = datetime(2026, 12, 1, 9, 0)) -> RawEmail:
    return RawEmail(uid="u", message_id="m", subject=subject, sender=sender, received_at=day, body_text=body)


def test_prompt_names_every_requested_organisation():
    for name in ("La Banque Postale", "livret A", "Sofinco", "Cofidis", "Floa", "Carrefour Banque",
                 "France Travail", "avis de paiement", '"virement"'):
        assert name in perso_classifier.PROMPT, name
    assert "virement" in perso_classifier.CATEGORIES
    assert "virement" in perso_classifier.SCHEMA["required"]


@pytest.mark.parametrize("sender, subject, expected", [
    ("La Banque Postale <noreply@labanquepostale.fr>", "Votre relevé de compte est disponible", "La Banque Postale"),
    ("LBP <info@labanquepostale.fr>", "Votre relevé de Livret A est disponible", "La Banque Postale"),
    ("La Banque Postale <noreply@labanquepostale.fr>", "Relevé annuel de votre PEL", "La Banque Postale"),
    ("Sofinco <service.client@sofinco.fr>", "Votre e-relevé est disponible", "Sofinco"),
    ("Cofidis <noreply@cofidis.fr>", "Un nouveau document est disponible dans votre espace", "Cofidis"),
    ("FLOA <contact@floabank.fr>", "Votre relevé de compte FLOA", "Floa"),
    ("Carrefour Banque <ne-pas-repondre@carrefour-banque.fr>", "Votre relevé est disponible", "Carrefour Banque"),
])
def test_requested_banks_give_a_statement_with_their_name(sender, subject, expected):
    mail = _mail(sender, subject, "Solde : 1 234,56 EUR. Compte 30004 01234 56789012345.")
    # Le modèle peut recopier un numéro dans le nom, ou rater la catégorie : le résultat est le même.
    for cls in (Classification(categorie="releve", organisme=f"{expected} compte 0123456789"),
                Classification(categorie="autre")):
        item = build_item(mail, cls)
        assert item == {"kind": "releve", "mail_date": mail.received_at.isoformat(), "organisme": expected}


def test_a_commercial_offer_from_a_bank_stays_out():
    mail = _mail("Cofidis <promo@cofidis.fr>", "Jusqu'à 30 000 € pour vos projets")
    assert build_item(mail, Classification(categorie="autre")) is None


@pytest.mark.parametrize("subject, cls, state, day", [
    ("Avis de paiement", Classification(categorie="virement", date="2026-12-02", virement="recu"), "reçu", "2026-12-02"),
    ("Avis de paiement", Classification(categorie="autre"), "reçu", ""),
    ("Votre avis de virement", Classification(categorie="releve", date="2026-12-05"), "annoncé", "2026-12-05"),
    ("Information sur votre paiement", Classification(categorie="virement", date="03/12/2026", virement="annonce"),
     "annoncé", "2026-12-03"),
])
def test_france_travail_payment_notice_is_a_transfer_without_amount(subject, cls, state, day):
    body = ("Nous avons procédé au paiement de 1 234,56 € sur le compte FR76 3000 6000 0112 3456 7890 189."
            if state == "reçu" else "Un paiement de 987,65 € sera effectué prochainement.")
    mail = _mail("France Travail <ne-pas-repondre@francetravail.fr>", subject, body)
    item = build_item(mail, cls)
    assert item["kind"] == "virement" and item["organisme"] == "France Travail"
    assert item["objet"] == state and item["rdv_date"] == day
    assert not re.search(r"\d", item["organisme"] + item["objet"])


def test_france_travail_appointment_stays_an_appointment():
    mail = _mail("France Travail <ne-pas-repondre@francetravail.fr>", "Convocation à un rendez-vous")
    item = build_item(mail, Classification(categorie="rendez_vous", organisme="France Travail Pau",
                                           objet="Entretien avec votre conseiller", date="2026-12-08",
                                           heure="10:00", lieu="12 rue X, 64000 Pau"))
    assert item["kind"] == "rdv" and item["organisme"] == "France Travail"
    assert item["lieu"] == "12 rue X, 64000 Pau"


FRANCE_TRAVAIL = dict(
    msgid="ft-paiement@example.test",
    sender="France Travail <ne-pas-repondre@francetravail.example>",
    subject="Avis de paiement",
    body="Nous avons procédé au paiement de 1 234,56 EUR le 03/01/2027 sur votre compte.\n",
)


def test_france_travail_transfer_shown_on_the_page(client, settings, tmp_path):
    mbox = tmp_path / "Inbox"
    _write(mbox, FRANCE_TRAVAIL, RELEVE_BANQUE)
    stats = run_perso_sort(settings, [str(mbox)], classifier=CountingClassifier())
    assert stats.virement == 1 and stats.releve == 1
    html = client.get("/tri-perso").text
    assert "Virement France Travail reçu le" in html
    assert "dimanche 3 janvier 2027" in html  # jour de la semaine (m3)
    assert "1 virement et 1 relevé" in html
    for secret in ("1 234,56", "234", "EUR"):
        assert secret not in re.sub(r"<script.*?</script>|<[^>]+>", "", html, flags=re.S), secret


# Filet santé local (revue de code, majeur 2).

@pytest.mark.parametrize("text", [
    "Centre Hospitalier de Pau", "CHU de Bordeaux", "Clinique Saint-Jean", "Hôpital privé",
    "Laboratoire Cerballiance", "Centre d imagerie médicale", "Cabinet de radiologie",
    "Radiographie du genou", "Prise de sang", "EHPAD Les Lilas", "Résultats d examens",
    "Consultation post-opératoire genou", "Cabinet médical des Arceaux", "Kinésithérapie",
])
def test_health_net_catches_hospitals_labs_and_imaging(text):
    assert is_medical(text)


@pytest.mark.parametrize("text", [
    "Agence Sofinco", "Garage du Centre", "Examen de votre dossier de crédit", "France Travail",
    "La Banque Postale", "Signature chez le notaire",
])
def test_health_net_leaves_ordinary_appointments(text):
    assert not is_medical(text)


@pytest.mark.parametrize("organisme, objet, lieu", [
    ("Centre Hospitalier de Pau", "Consultation post-opératoire genou", "4 boulevard Hauterive, 64000 Pau"),
    ("", "Rendez-vous", "Centre Hospitalier de Pau, 4 boulevard Hauterive"),
    ("Laboratoire du Centre", "Prise de sang à jeun", ""),
])
def test_no_medical_detail_when_only_the_local_net_says_health(organisme, objet, lieu):
    mail = _mail("Secrétariat <rdv@exemple.test>", "Votre rendez-vous du 8 décembre")
    item = build_item(mail, Classification(categorie="rendez_vous", sante=False, organisme=organisme,
                                           objet=objet, date="2026-12-08", heure="09:30", lieu=lieu))
    assert item["sante"] and item["objet"] == "Rendez-vous santé" and item["organisme"] == ""
    kept = " ".join(str(v) for v in item.values()).lower()
    for word in ("hospital", "genou", "opérat", "laboratoire", "sang", "consultation"):
        assert word not in kept, word


# Montants et numéros dans l'objet d'un rendez-vous (majeur 3) ; IBAN (mineur 6).

@pytest.mark.parametrize("raw, expected", [
    ("Signature du prêt de 15000", "Signature du prêt"),
    ("Rendez-vous Sofinco : étude de votre crédit de 15000", "Rendez-vous Sofinco : étude de votre crédit"),
    ("Frais EUR 2500", "Frais"),
    ("Montant 999,99", "Montant"),
    ("Compte 12345", "Compte"),
    ("Contrat n° AB-778 : signature", "Contrat : signature"),
    ("Rachat de crédit 15 000", "Rachat de crédit"),
    ("Ouverture livret A n° 12345678", "Ouverture livret A"),
    ("Révision 2 pneus", "Révision 2 pneus"),
])
def test_appointment_subject_keeps_no_amount_or_number(raw, expected):
    assert clean_subject(raw) == expected


# Un nombre après un mot d'argent, sans devise ni « de » (revue L25-b, majeur A) : il part ;
# une heure ou une date reste.

@pytest.mark.parametrize("raw, expected", [
    ("Mensualité 350", "Mensualité"),
    ("Solde 350", "Solde"),
    ("Facture 89.90", "Facture"),
    ("échéance 120,50", "échéance"),
    ("Remboursement 89", "Remboursement"),
    ("Échéance 120", "Échéance"),
    ("Versement 600 le 3", "Versement le 3"),
    ("Signature 15,000", "Signature"),
    ("Rendez-vous Sofinco : mensualité 350", "Rendez-vous Sofinco : mensualité"),
    ("Prêt de 15 000 : signature", "Prêt : signature"),
    ("Prélèvement -45", "Prélèvement"),
    ("Virement 1 250,00 reçu", "Virement reçu"),
    ("Cotisation 12,5", "Cotisation"),
    ("Prime 300 et loyer 700", "Prime et loyer"),
    ("Montant : 350, agence", "Montant, agence"),
    ("Loyer 650 maison", "Loyer maison"),
    ("Facture 80 décès", "Facture décès"),
])
def test_appointment_subject_keeps_no_bare_amount_after_a_money_word(raw, expected):
    assert clean_subject(raw) == expected


@pytest.mark.parametrize("raw", [
    "Échéance 14h30",
    "Virement 14 h 30",
    "Loyer 650 à 14h30",
    "Rendez-vous crédit 14:30",
    "Rendez-vous prêt 14h30",
    "Solde de tout compte 14h",
    "Échéance du 12 décembre",
    "Loyer 5 janvier à 9h",
    "Facture 1er décembre",
    "Rendez-vous à 14h30 le 12/12",
])
def test_appointment_subject_keeps_times_and_dates(raw):
    expected = raw.replace("Loyer 650 à", "Loyer à")
    assert clean_subject(raw) == expected


def test_bare_amount_never_reaches_the_stored_appointment():
    mail = _mail("Sofinco <rdv@sofinco.example>", "Rendez-vous Sofinco : mensualité 350")
    item = build_item(mail, Classification(categorie="rendez_vous", sante=False, organisme="Sofinco",
                                           objet="Rendez-vous Sofinco : mensualité 350",
                                           date="2026-12-08", heure="14:30", lieu="Agence, solde 420"))
    assert "350" not in " ".join(str(v) for v in item.values())
    assert "420" not in " ".join(str(v) for v in item.values())
    assert item["rdv_time"] == "14:30" and item["rdv_date"] == "2026-12-08"


def test_iban_is_removed_without_eating_the_rest():
    assert clean_text("RDV conseiller FR76 3000 6000 0112 3456 7890 189 AGENCE PARIS") == "RDV conseiller AGENCE PARIS"
    assert clean_text("FR7630006000011234567890189, agence de Pau") == "agence de Pau"


def test_place_keeps_its_postcode_but_not_amounts():
    assert clean_text("4 rue des Lilas, 31000 Toulouse") == "4 rue des Lilas, 31000 Toulouse"
    assert clean_text("Agence, solde 1 234,56") == "Agence, solde"


def test_build_item_cleans_the_appointment_subject():
    mail = _mail("Sofinco <rdv@sofinco.fr>", "Votre rendez-vous")
    item = build_item(mail, Classification(categorie="rendez_vous", organisme="Sofinco agence 0042",
                                           objet="Étude de votre prêt de 15000, dossier 778899",
                                           date="2026-12-08", heure="14:00"))
    assert item["organisme"] == "Sofinco"
    assert not re.search(r"\d", item["objet"]), item["objet"]


# Un mail qui fait échouer le modèle ne bloque plus les tris (majeur 4).

class FailOn(CountingClassifier):
    """Échoue toujours sur les mails dont l'expéditeur contient `needle`."""

    def __init__(self, needle: str, exc: Exception) -> None:
        super().__init__()
        self.needle, self.exc = needle, exc

    def classify(self, email):
        if self.needle in email.sender.lower():
            self.calls.append(email.message_id)
            raise self.exc
        return super().classify(email)


def test_unreadable_mail_does_not_block_the_others_and_is_skipped_after_n_runs(client, settings, tmp_path):
    mbox = tmp_path / "Inbox"
    _write(mbox, RELEVE_BANQUE, RDV_GARAGE)
    clf = FailOn("banque", MailUnreadable("réponse illisible"))

    first = run_perso_sort(settings, [str(mbox)], classifier=clf)
    assert first.rdv == 1 and first.failed == 1 and not first.error  # le mail suivant est classé
    for attempt in range(2, store.MAX_ATTEMPTS):
        stats = run_perso_sort(settings, [str(mbox)], classifier=clf)
        assert stats.failed == 1 and stats.skipped == 0, attempt
    last = run_perso_sort(settings, [str(mbox)], classifier=clf)
    assert last.skipped == 1 and last.failed == 0
    calls = len(clf.calls)
    assert len(clf.calls) == store.MAX_ATTEMPTS + 1  # le garage n'a été classé qu'une fois

    _append(mbox, NEWSLETTER)  # le tri suivant avance sans redemander le mail sauté
    after = run_perso_sort(settings, [str(mbox)], classifier=clf)
    assert after.classified == 1 and after.failed == after.skipped == 0
    assert len(clf.calls) == calls + 1

    html = client.get("/tri-perso").text
    assert "1 mail sauté" in html and f"après {store.MAX_ATTEMPTS} essais" in html
    assert "Banque Exemple" in html  # expéditeur nettoyé, pour le retrouver dans Thunderbird
    assert "Solde" not in html and "56789012345" not in html


def test_a_skipped_mail_is_retried_only_once_per_run_and_a_later_success_clears_it(settings, tmp_path):
    mbox = tmp_path / "Inbox"
    _write(mbox, RELEVE_BANQUE, RDV_GARAGE)
    run_perso_sort(settings, [str(mbox)], classifier=FailOn("banque", MailUnreadable("délai")))
    stats = run_perso_sort(settings, [str(mbox)], classifier=CountingClassifier())
    assert stats.releve == 1 and stats.classified == 1  # le garage n'est pas reclassé
    with connect(settings.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM perso_failures").fetchone()[0] == 0


def test_ollama_down_does_not_count_as_a_mail_failure(settings, tmp_path):
    mbox = tmp_path / "Inbox"
    _write(mbox, RELEVE_BANQUE)
    down = FailOn("banque", ClassifierUnavailable("Ollama ne répond pas sur http://localhost:11434."))
    for _ in range(store.MAX_ATTEMPTS + 1):
        stats = run_perso_sort(settings, [str(mbox)], classifier=down)
        assert stats.error and stats.skipped == 0
    assert run_perso_sort(settings, [str(mbox)], classifier=CountingClassifier()).releve == 1


def _ollama(monkeypatch, tmp_path, post):
    monkeypatch.setattr(httpx, "post", post)
    s = Settings(db_path=tmp_path / "x.db", llm_provider="ollama", ollama_base_url="http://localhost:11434",
                 ollama_model="llama3.1:8b")
    return OllamaPersoClassifier(s), _mail("a@b.example", "s")


def test_ollama_errors_are_split_between_server_and_mail(monkeypatch, tmp_path):
    def refused(url, **kw):
        raise httpx.ConnectError("[Errno 111] Connection refused", request=httpx.Request("POST", url))

    clf, mail = _ollama(monkeypatch, tmp_path, refused)
    with pytest.raises(ClassifierUnavailable) as err:
        clf.classify(mail)
    assert str(err.value) == "Ollama ne répond pas sur http://localhost:11434."
    assert err.value.kind == "ollama" and "Connection refused" in err.value.detail

    def timeout(url, **kw):
        raise httpx.ReadTimeout("timed out", request=httpx.Request("POST", url))

    clf, mail = _ollama(monkeypatch, tmp_path, timeout)
    with pytest.raises(MailUnreadable):
        clf.classify(mail)

    clf, mail = _ollama(monkeypatch, tmp_path, lambda url, **kw: httpx.Response(
        200, json={"response": '{"categorie": "rel'}, request=httpx.Request("POST", url)))
    with pytest.raises(MailUnreadable):
        clf.classify(mail)

    clf, mail = _ollama(monkeypatch, tmp_path, lambda url, **kw: httpx.Response(
        404, request=httpx.Request("POST", url)))
    with pytest.raises(ClassifierUnavailable) as err:
        clf.classify(mail)
    assert err.value.kind == "modele" and "llama3.1:8b" in str(err.value)


# Page : erreur Ollama en français avec son remède (UX M2).

def test_ollama_error_says_how_to_fix_it_in_french(client, settings):
    with connect(settings.db_path) as conn:
        run_id = store.start_run(conn, started_at="2026-12-01T10:00:00+01:00", classifier="x")
        store.finish_run(conn, run_id, "2026-12-01T10:00:01+01:00", {
            "error": "Ollama ne répond pas sur http://localhost:11434.", "error_kind": "ollama",
            "error_detail": "[Errno 111] Connection refused"})
    html = client.get("/tri-perso").text
    text = re.sub(r"[ \t\n]+", " ", unescape(re.sub(r"<[^>]+>", "", html)))
    assert "Le dernier tri (mardi 1er décembre 2026) s'est arrêté. Ollama ne répond pas sur http://localhost:11434." in text
    assert "Démarrez Ollama (ollama serve), puis relancez le tri : .venv/bin/python -m jobmail perso." in text
    assert "Les mails non classés seront repris au prochain tri." in text
    assert "Détail technique : [Errno 111] Connection refused" in text
    assert "perso-error-detail" in html


# Page : « Marquer comme traité » garde le fil (UX M1).

def test_marking_done_returns_to_the_next_item_with_a_message(client, settings, tmp_path):
    mbox = tmp_path / "Inbox"
    other = dict(RELEVE_BANQUE, msgid="releve-2@example.test", sender="Sofinco <noreply@sofinco.example>")
    _write(mbox, RELEVE_BANQUE, other)
    run_perso_sort(settings, [str(mbox)], classifier=CountingClassifier())
    first, second = [int(x) for x in re.findall(r'id="perso-(\d+)"', client.get("/tri-perso").text)]

    resp = client.post(f"/tri-perso/{first}/traite", data={"traite": "1"}, follow_redirects=False)
    assert resp.headers["location"] == f"/tri-perso?fait={first}&etat=1#perso-{second}"
    html = client.get(resp.headers["location"]).text
    assert 'role="status"' in html and "marqué comme traité." in html
    assert f'action="/tri-perso/{first}/traite"' in html and "Annuler" in html
    assert "tri-perso.js" in html

    # Le dernier de la liste : retour au précédent… puis, liste vide, au message.
    resp = client.post(f"/tri-perso/{second}/traite", data={"traite": "1"}, follow_redirects=False)
    assert resp.headers["location"].endswith("#perso-statut")
    resp = client.post(f"/tri-perso/{second}/traite", data={"traite": "0"}, follow_redirects=False)
    assert resp.headers["location"] == f"/tri-perso?fait={second}&etat=0#perso-{second}"
    assert "remis à traiter." in client.get(resp.headers["location"]).text


def test_no_message_without_an_action(client, settings, tmp_path):
    mbox = tmp_path / "Inbox"
    _write(mbox, RELEVE_BANQUE)
    run_perso_sort(settings, [str(mbox)], classifier=CountingClassifier())
    html = client.get("/tri-perso").text
    assert 'id="perso-statut" tabindex="-1" hidden' in html and "Annuler" not in html


def test_past_appointment_keeps_the_agenda_file_as_main_action(client, settings):
    """L26 (5) remplace la règle de L25 : même action principale sur chaque carte."""
    with connect(settings.db_path) as conn:
        store.insert_item(conn, "k1", {"kind": "rdv", "mail_date": "2020-01-01T10:00:00", "objet": "Révision",
                                       "rdv_date": "2020-01-10", "rdv_time": "09:30"})
    html = client.get("/tri-perso").text
    actions = html.split('class="perso-actions"', 1)[1].split("</div>", 1)[0]
    assert actions.index("Fichier agenda") < actions.index("Marquer comme traité")
    assert 'class="btn btn-sm btn-primary"' in actions.split("Fichier agenda")[0]
    assert "btn-primary" not in actions.split("Fichier agenda")[1]
    assert "vendredi 10 janvier 2020" in _text(html)


# Base créée avant les virements : migrée sans perte.

def test_old_database_is_migrated(tmp_path):
    db = tmp_path / "old.db"
    old = sqlite3.connect(db)
    old.executescript(
        store.SCHEMA.replace(", 'virement', 'echeance'", "").split("CREATE TABLE IF NOT EXISTS perso_runs")[0]
        + """CREATE TABLE perso_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL,
             finished_at TEXT, classifier TEXT NOT NULL DEFAULT '', read_count INTEGER NOT NULL DEFAULT 0,
             classified_count INTEGER NOT NULL DEFAULT 0, rdv_count INTEGER NOT NULL DEFAULT 0,
             releve_count INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '');"""
    )
    old.execute("INSERT INTO perso_items (mail_key, kind, mail_date, organisme) VALUES ('a', 'releve', '2026-12-01', 'X')")
    old.commit()
    old.close()
    init_db(db)
    with connect(db) as conn:
        assert store.insert_item(conn, "b", {"kind": "virement", "mail_date": "2026-12-01", "organisme": "France Travail"})
        assert [i.kind for i in store.list_items(conn)] == ["releve", "virement"]
        run_id = store.start_run(conn, started_at="x", classifier="y")
        store.finish_run(conn, run_id, "z", {"skipped": 2, "error_kind": "ollama"})
        assert store.last_run(conn)["skipped_count"] == 2


# Message de confirmation d'un virement sans date (revue UX L25-b, n1) : on comprend que c'est
# le virement qui est marqué, pas le mail.

def test_undated_transfer_confirmation_names_the_transfer(client, settings, tmp_path):
    mbox = tmp_path / "Inbox"
    undated = dict(FRANCE_TRAVAIL, body="Un paiement sera effectué prochainement sur votre compte.\n")
    _write(mbox, undated)
    run_perso_sort(settings, [str(mbox)], classifier=CountingClassifier())
    page = client.get("/tri-perso").text
    assert "Virement France Travail annoncé (date non indiquée dans le mail)" in _text(page)
    (item_id,) = re.findall(r'id="perso-(\d+)"', page)

    def status(html: str) -> str:
        return _text(re.search(r"<p role=\"status\"[^>]*>(.*?)</p>", html, re.S).group(1))

    resp = client.post(f"/tri-perso/{item_id}/traite", data={"traite": "1"}, follow_redirects=False)
    done = status(client.get(resp.headers["location"]).text)
    assert re.fullmatch(r"Virement France Travail annoncé \(mail du \d{1,2}(?:er)? \S+ \d{4}\) : marqué comme traité\.", done), done
    resp = client.post(f"/tri-perso/{item_id}/traite", data={"traite": "0"}, follow_redirects=False)
    undone = status(client.get(resp.headers["location"]).text)
    assert undone.endswith(") : remis à traiter.") and ", mail du" not in undone


def test_dated_transfer_confirmation_is_unchanged(client, settings, tmp_path):
    mbox = tmp_path / "Inbox"
    _write(mbox, FRANCE_TRAVAIL)
    run_perso_sort(settings, [str(mbox)], classifier=CountingClassifier())
    (item_id,) = re.findall(r'id="perso-(\d+)"', client.get("/tri-perso").text)
    resp = client.post(f"/tri-perso/{item_id}/traite", data={"traite": "1"}, follow_redirects=False)
    html = client.get(resp.headers["location"]).text
    assert "Virement France Travail du dimanche 3 janvier 2027 marqué comme traité." in _text(html)


def _text(html: str) -> str:
    """Texte visible, espaces réduits."""
    return re.sub(r"\s+", " ", re.sub(r"<script.*?</script>|<[^>]+>", "", html, flags=re.S)).strip()
