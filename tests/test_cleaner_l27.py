"""L27 (passe qualité) : caractérisation des règles du nettoyeur MBOX que le découpage de
`jobmail/cleaner/service.py` déplace dans des fonctions à part.

Écrits et verts AVANT le découpage, inchangés après : validateurs du déplacement (promotion,
regex, doublon, job), refus d'un mail trop récent, protection des offres déjà triées
(intéressante, répondue, score > 3 non ignorée) au scan comme au déplacement.
Données synthétiques seulement.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

import pytest

from jobmail.cleaner.service import (
    CleanerError,
    move_parsed_jobs_to_trash,
    move_scanned_regex_uids_to_trash,
    move_thunderbird_duplicates_to_trash,
    move_thunderbird_to_trash,
    scan_parsed_job_mails,
    scan_thunderbird_duplicates,
)
from jobmail.config import Settings
from jobmail.db import connect, init_db, insert_email, update_status, upsert_offer
from jobmail.mail.thunderbird import read_mbox
from jobmail.models import OfferExtraction, OfferStatus, RawEmail

OLD = datetime(2020, 1, 5, 12, 0, 0, tzinfo=timezone.utc)

PROMO = ("Newsletter promo", "Soldes et unsubscribe.")
JOB = ("Mission Java", "Votre candidature emploi Java.")
INVOICE = ("Amazon facture disponible", "Facture importante.")


def _msg(idx: int, subject: str, body: str, *, when: datetime = OLD, sender: str = "") -> str:
    return (
        f"From sender{idx}@example.com Mon Jan 05 12:00:00 2020\n"
        f"Date: {format_datetime(when)}\n"
        f"From: {sender or f'contact{idx}@shop.example'}\n"
        f"To: me@example.com\n"
        f"Subject: {subject}\n"
        f"Message-Id: <l27-{idx}@local>\n"
        f"Content-Type: text/plain; charset=utf-8\n"
        f"\n"
        f"{body}\n"
        f"\n"
    )


def _msg_with_invoice(idx: int, subject: str, body: str) -> str:
    """Mail promotionnel ET protégé : le mot « facture » ne protège qu'avec une pièce jointe."""
    return (
        f"From sender{idx}@example.com Mon Jan 05 12:00:00 2020\n"
        f"Date: {format_datetime(OLD)}\n"
        f"From: newsletter{idx}@shop.example\n"
        f"To: me@example.com\n"
        f"Subject: {subject}\n"
        f"Message-Id: <l27-{idx}@local>\n"
        f"Content-Type: multipart/mixed; boundary=\"l27-{idx}\"\n"
        f"\n"
        f"--l27-{idx}\n"
        f"Content-Type: text/plain; charset=utf-8\n"
        f"\n"
        f"{body}\n"
        f"--l27-{idx}\n"
        f"Content-Type: application/pdf; name=\"facture.pdf\"\n"
        f"Content-Disposition: attachment; filename=\"facture.pdf\"\n"
        f"Content-Transfer-Encoding: base64\n"
        f"\n"
        f"JVBERi0xLjQK\n"
        f"--l27-{idx}--\n"
        f"\n"
    )


def _inbox(tmp_path: Path, *messages: str) -> tuple[Settings, Path, list[str]]:
    mbox = tmp_path / "Inbox"
    mbox.write_text("".join(messages), encoding="utf-8")
    settings = Settings(db_path=tmp_path / "test.db", cleaner_mbox_globs=str(mbox), cleaner_max_mails=20)
    uids = [f"mbox:{tmp_path.name}:{mail.mbox_offset}" for mail in read_mbox(mbox)]
    return settings, mbox, uids


def _assert_untouched(mbox: Path, before: str) -> None:
    assert mbox.read_text(encoding="utf-8") == before
    assert not (mbox.parent / "Trash").exists()


# --- validateur « promotion » (move_thunderbird_to_trash) ---------------------------------


def test_promotion_move_refuses_a_mail_that_is_no_longer_a_candidate(tmp_path: Path):
    settings, mbox, uids = _inbox(tmp_path, _msg(1, *JOB))
    before = mbox.read_text(encoding="utf-8")

    with pytest.raises(CleanerError, match="ne passe les regles"):
        move_thunderbird_to_trash(settings, uids=uids, min_age_days=7, require_thunderbird_closed=False)

    _assert_untouched(mbox, before)


def test_promotion_move_refuses_a_safety_mail_even_if_promotional(tmp_path: Path):
    settings, mbox, uids = _inbox(tmp_path, _msg_with_invoice(1, "Votre facture", "Soldes et unsubscribe. Facture."))
    before = mbox.read_text(encoding="utf-8")

    with pytest.raises(CleanerError, match="ne passe les regles"):
        move_thunderbird_to_trash(settings, uids=uids, min_age_days=7, require_thunderbird_closed=False)

    _assert_untouched(mbox, before)


def test_promotion_move_keeps_the_classifier_reason_and_mbox_fields(tmp_path: Path):
    settings, mbox, uids = _inbox(tmp_path, _msg(1, *JOB), _msg(2, *PROMO))
    progress: list[int] = []

    moved, report = move_thunderbird_to_trash(
        settings,
        uids=[uids[1], uids[1], " "],
        min_age_days=7,
        max_mails=20,
        require_thunderbird_closed=False,
        progress_callback=progress.append,
    )

    assert moved == 1
    assert report.scanned_count == 3
    [candidate] = report.candidates
    assert candidate.uid == uids[1]
    assert candidate.subject == PROMO[0]
    assert candidate.source == "mbox"
    assert candidate.mailbox == tmp_path.name
    assert candidate.source_path == str(mbox)
    assert candidate.message_id == "<l27-2@local>"
    assert candidate.reason and "dry-run" not in candidate.reason
    assert progress == [1, 1]
    assert JOB[0] in mbox.read_text(encoding="utf-8")
    assert PROMO[0] not in mbox.read_text(encoding="utf-8")


def test_move_refuses_a_mail_younger_than_min_age_and_moves_the_old_one(tmp_path: Path):
    recent = datetime.now(timezone.utc) - timedelta(days=2)
    settings, mbox, uids = _inbox(tmp_path, _msg(1, *PROMO, when=recent), _msg(2, "Autre promo", PROMO[1]))

    moved, report = move_thunderbird_to_trash(settings, uids=uids, min_age_days=7, require_thunderbird_closed=False)

    assert moved == 1
    assert [c.subject for c in report.candidates] == ["Autre promo"]
    assert PROMO[0] in mbox.read_text(encoding="utf-8")

    # Même mail récent, seuil d'un jour : il devient déplaçable.
    moved, _ = move_thunderbird_to_trash(settings, uids=[uids[0]], min_age_days=1, require_thunderbird_closed=False)
    assert moved == 1
    assert PROMO[0] not in mbox.read_text(encoding="utf-8")


def test_move_refuses_an_offset_that_is_not_the_start_of_a_message(tmp_path: Path):
    settings, mbox, uids = _inbox(tmp_path, _msg(1, *PROMO))
    before = mbox.read_text(encoding="utf-8")

    with pytest.raises(CleanerError, match="ne passe les regles"):
        move_thunderbird_to_trash(
            settings, uids=[f"mbox:{tmp_path.name}:5"], min_age_days=7, require_thunderbird_closed=False
        )

    _assert_untouched(mbox, before)


# --- validateur « regex » -----------------------------------------------------------------


def test_regex_move_takes_a_non_promotional_mail_but_refuses_a_safety_mail(tmp_path: Path):
    settings, mbox, uids = _inbox(tmp_path, _msg(1, *JOB), _msg_with_invoice(2, *INVOICE))

    moved, report = move_scanned_regex_uids_to_trash(
        settings, uids=uids, min_age_days=7, require_thunderbird_closed=False
    )

    assert moved == 1
    [candidate] = report.candidates
    assert candidate.subject == JOB[0]
    assert candidate.reason == "regex validee apres dry-run"
    assert candidate.source == "mbox"
    text = mbox.read_text(encoding="utf-8")
    assert JOB[0] not in text
    assert INVOICE[0] in text


# --- validateur « duplicate » -------------------------------------------------------------


def test_duplicate_move_takes_any_selected_mail_with_its_reason(tmp_path: Path):
    settings, mbox, uids = _inbox(tmp_path, _msg_with_invoice(1, *INVOICE))

    moved, report = move_thunderbird_duplicates_to_trash(
        settings, uids=uids, min_age_days=7, require_thunderbird_closed=False
    )

    assert moved == 1
    assert report.candidates[0].reason == "doublon Message-Id valide apres dry-run"
    assert report.candidates[0].source == "mbox"
    assert INVOICE[0] in (tmp_path / "Trash").read_text(encoding="utf-8")


def test_duplicate_scan_skips_mails_without_message_id_and_flags_only_source_copies(tmp_path: Path):
    gmail = tmp_path / "pop.gmail.com"
    orange = tmp_path / "pop.orange.fr"
    gmail.mkdir()
    orange.mkdir()
    (gmail / "Inbox").write_text(_msg(1, *PROMO), encoding="utf-8")
    no_id = _msg(3, "Sans identifiant", "Rien.").replace("Message-Id: <l27-3@local>\n", "Message-Id:  \n")
    (orange / "Inbox").write_text(_msg(1, *PROMO) + no_id + _msg(4, "Unique", "Rien."), encoding="utf-8")
    settings = Settings(db_path=tmp_path / "test.db", cleaner_mbox_globs=str(tmp_path / "*" / "Inbox"))

    report = scan_thunderbird_duplicates(settings, min_age_days=7)

    assert report.scanned_count == 4
    assert report.skipped_no_match == 1
    [candidate] = report.candidates
    assert candidate.mailbox == "pop.orange.fr"
    assert candidate.uid == "mbox:pop.orange.fr:0"
    assert candidate.source_path == str(orange / "Inbox")
    assert candidate.duplicate_of == "pop.gmail.com:<l27-1@local>"


def test_duplicate_scan_cancelled_returns_the_partial_report_without_candidates(tmp_path: Path):
    gmail = tmp_path / "pop.gmail.com"
    orange = tmp_path / "pop.orange.fr"
    gmail.mkdir()
    orange.mkdir()
    (gmail / "Inbox").write_text(_msg(1, *PROMO), encoding="utf-8")
    (orange / "Inbox").write_text(_msg(1, *PROMO), encoding="utf-8")
    settings = Settings(db_path=tmp_path / "test.db", cleaner_mbox_globs=str(tmp_path / "*" / "Inbox"))
    calls = iter([False, True])

    report = scan_thunderbird_duplicates(settings, min_age_days=7, should_cancel=lambda: next(calls))

    assert report.scanned_count == 1
    assert report.candidates == []


# --- offres déjà extraites (parsed_jobs) --------------------------------------------------


def _offer(conn, tmp_path: Path, offset: int, status: OfferStatus | None, score: int) -> str:
    email = RawEmail(
        uid=f"{tmp_path.name}:mbox-{offset}",
        message_id=f"<job-{offset}@local>",
        subject=f"Offre {offset}",
        sender="recruiter@example.com",
        received_at=datetime(2020, 1, 5, 12, 0, 0),
        body_text="Offre",
    )
    insert_email(conn, email, job_related=True, matched_keywords=["java"])
    offer_id = upsert_offer(conn, email.uid, OfferExtraction(title=f"Offre {offset}", relevance_score=score))
    if status is not None:
        update_status(conn, offer_id, status)
    return f"Offre {offset}"


def test_parsed_job_scan_protection_rules_on_both_sides(tmp_path: Path):
    settings, _mbox, _uids = _inbox(tmp_path, _msg(1, *JOB))
    init_db(settings.db_path)
    with connect(settings.db_path) as conn:
        new_low = _offer(conn, tmp_path, 10, None, 3)
        new_high = _offer(conn, tmp_path, 20, None, 4)
        ignored_high = _offer(conn, tmp_path, 30, OfferStatus.IGNORED, 10)
        interesting_low = _offer(conn, tmp_path, 40, OfferStatus.INTERESTING, 2)
        interesting_high = _offer(conn, tmp_path, 50, OfferStatus.INTERESTING, 9)
        replied_low = _offer(conn, tmp_path, 60, OfferStatus.REPLIED, 0)

    default = scan_parsed_job_mails(settings, min_age_days=7, max_mails=20)
    with_interesting = scan_parsed_job_mails(settings, min_age_days=7, max_mails=20, include_interesting=True)

    assert {c.subject for c in default.candidates} == {new_low, ignored_high}
    assert {c.subject for c in with_interesting.candidates} == {new_low, ignored_high, interesting_low}
    assert interesting_high not in {c.subject for c in with_interesting.candidates}
    assert new_high not in {c.subject for c in with_interesting.candidates}
    assert replied_low not in {c.subject for c in with_interesting.candidates}
    assert default.scanned_count == 6


def test_parsed_job_scan_keeps_recent_offers_out(tmp_path: Path):
    settings, _mbox, _uids = _inbox(tmp_path, _msg(1, *JOB))
    init_db(settings.db_path)
    with connect(settings.db_path) as conn:
        email = RawEmail(
            uid=f"{tmp_path.name}:mbox-0",
            message_id="<job-recent@local>",
            subject="Offre recente",
            sender="recruiter@example.com",
            received_at=datetime.now() - timedelta(days=2),
            body_text="Offre",
        )
        insert_email(conn, email, job_related=True, matched_keywords=["java"])
        upsert_offer(conn, email.uid, OfferExtraction(title="Offre recente", relevance_score=0))

    assert scan_parsed_job_mails(settings, min_age_days=7).candidates == []
    assert [c.subject for c in scan_parsed_job_mails(settings, min_age_days=1).candidates] == ["Offre recente"]


def _mbox_job(tmp_path: Path, status: OfferStatus | None, score: int) -> tuple[Settings, Path, str]:
    settings, mbox, uids = _inbox(tmp_path, _msg(1, *JOB))
    init_db(settings.db_path)
    mail = next(read_mbox(mbox))
    with connect(settings.db_path) as conn:
        email = RawEmail(
            uid=f"{tmp_path.name}:mbox-0",
            message_id=mail.message_id,
            subject=mail.subject,
            sender=mail.sender,
            received_at=mail.received_at,
            body_text=mail.body_text,
        )
        insert_email(conn, email, job_related=True, matched_keywords=["java"])
        offer_id = upsert_offer(conn, email.uid, OfferExtraction(title="Mission Java", relevance_score=score))
        if status is not None:
            update_status(conn, offer_id, status)
    return settings, mbox, uids[0]


@pytest.mark.parametrize(
    ("status", "score"),
    [(OfferStatus.INTERESTING, 0), (OfferStatus.REPLIED, 0), (None, 4)],
)
def test_parsed_job_move_refuses_protected_offers(tmp_path: Path, status, score):
    settings, mbox, uid = _mbox_job(tmp_path, status, score)
    before = mbox.read_text(encoding="utf-8")

    with pytest.raises(CleanerError, match="ne passe les regles"):
        move_parsed_jobs_to_trash(settings, uids=[uid], min_age_days=7, require_thunderbird_closed=False)

    _assert_untouched(mbox, before)


@pytest.mark.parametrize(("status", "score"), [(None, 3), (OfferStatus.IGNORED, 10)])
def test_parsed_job_move_takes_unprotected_offers_as_job_source(tmp_path: Path, status, score):
    settings, mbox, uid = _mbox_job(tmp_path, status, score)

    moved, report = move_parsed_jobs_to_trash(settings, uids=[uid], min_age_days=7, require_thunderbird_closed=False)

    assert moved == 1
    assert report.candidates[0].reason == "job deja parse dans SQLite"
    assert report.candidates[0].source == "job"
    assert JOB[0] not in mbox.read_text(encoding="utf-8")
