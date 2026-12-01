"""Tri perso : lit les boîtes Thunderbird locales et garde rendez-vous et relevés."""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..config import Settings, get_settings
from ..db import connect, init_db
from ..mail.sources import resolve_mbox_paths
from ..mail.thunderbird import read_mbox
from ..models import RawEmail
from . import store
from .classifier import (
    Classification,
    ClassifierUnavailable,
    MailUnreadable,
    PersoClassifier,
    get_perso_classifier,
)
from .sanitize import (
    HEALTH_SUBJECT,
    PAYERS,
    clean_date,
    clean_organisation,
    clean_subject,
    clean_text,
    clean_time,
    is_medical,
    known_organisation,
    looks_like_payment,
    looks_like_statement,
    organisation_from_sender,
    payment_state,
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class PersoStats:
    read: int = 0
    classified: int = 0
    rdv: int = 0
    releve: int = 0
    virement: int = 0
    failed: int = 0  # mails que le modèle n'a pas su lire, repris au prochain tri
    skipped: int = 0  # mails sautés après store.MAX_ATTEMPTS échecs
    error: str = ""
    error_kind: str = ""
    error_detail: str = ""


def default_mbox_paths(settings: Settings) -> list[str]:
    return resolve_mbox_paths(settings.perso_mbox_patterns)


def mail_key(mail: RawEmail) -> str:
    """Empreinte stable d'un mail : son Message-Id, à défaut expéditeur, sujet et date.

    Le lecteur MBOX donne « mbox-<offset>@local » à un mail sans Message-Id : cet offset
    change au compactage, il ne sert donc pas d'identité."""
    message_id = (mail.message_id or "").strip().lower()
    if not message_id or (message_id.startswith("mbox-") and message_id.endswith("@local")):
        message_id = f"{mail.sender}|{mail.subject}|{mail.received_at.isoformat()}"
    return hashlib.sha256(message_id.encode("utf-8", "surrogatepass")).hexdigest()


def _category(mail: RawEmail, cls: Classification, known: str) -> str:
    """La catégorie du modèle, corrigée pour les organismes nommés : un avis de paiement de
    France Travail est un virement, un avis de relevé de La Banque Postale un relevé, même si
    le modèle a dit « autre » (ou « relevé » pour le paiement)."""
    categorie = cls.categorie
    if known in PAYERS and categorie in ("releve", "virement", "autre") and looks_like_payment(mail.subject):
        return "virement"
    if known and known not in PAYERS and categorie == "autre" and looks_like_statement(mail.subject):
        return "releve"
    return categorie


def build_item(mail: RawEmail, cls: Classification) -> dict | None:
    """Ce qui est gardé d'un mail classé, ou None. Les règles valent quoi que dise le modèle."""
    known = known_organisation(mail.sender, cls.organisme)
    categorie = _category(mail, cls, known)
    sante = cls.sante or is_medical(mail.sender, mail.subject, cls.organisme, cls.objet, cls.lieu)
    mail_date = mail.received_at.isoformat()
    if categorie in ("releve", "virement"):
        if sante:  # critère 5 : de la santé, on ne garde que les rendez-vous
            return None
        organisme = known or clean_organisation(cls.organisme) or organisation_from_sender(mail.sender)
        if categorie == "releve":
            return {"kind": "releve", "mail_date": mail_date, "organisme": organisme or "organisme inconnu"}
        day = clean_date(cls.date)
        return {
            "kind": "virement",
            "mail_date": mail_date,
            "organisme": organisme or "organisme inconnu",
            "rdv_date": day,
            "objet": payment_state(cls.virement, f"{mail.subject}\n{mail.body_text}", day, mail_date),
        }
    if categorie != "rendez_vous":
        return None
    item = {
        "kind": "rdv",
        "mail_date": mail_date,
        "rdv_date": clean_date(cls.date),
        "rdv_time": clean_time(cls.heure),
        "sante": sante,
    }
    if sante:
        # Ni motif, ni praticien, ni spécialité, ni établissement : seulement la date, l'heure
        # et une adresse qui ne dit rien de médical.
        lieu = clean_text(cls.lieu)
        item.update(objet=HEALTH_SUBJECT, organisme="", lieu="" if is_medical(lieu) else lieu)
    else:
        item.update(
            objet=clean_subject(cls.objet) or "Rendez-vous",
            organisme=known or clean_organisation(cls.organisme),
            lieu=clean_text(cls.lieu),
        )
    return item


def run_perso_sort(
    settings: Settings | None = None,
    paths: list[str] | None = None,
    *,
    classifier: PersoClassifier | None = None,
    since_days: int | None = None,
    limit: int | None = None,
) -> PersoStats:
    """Un tri : seuls les mails après le curseur du tri perso, chacun classé une seule fois.

    Si Ollama ne répond pas, le tri s'arrête là, l'erreur est enregistrée et le curseur
    reste sur le dernier mail classé : la relance reprend ce mail.

    Si Ollama répond mais ne sait pas lire UN mail (réponse illisible, délai dépassé), ce
    mail est compté en échec et le tri continue avec les suivants ; le curseur de sa boîte
    reste avant lui pour qu'il soit repris au tri suivant (les mails déjà classés après lui
    sont repassés sans appel au modèle). Au `store.MAX_ATTEMPTS`-ième échec, il est sauté et
    signalé : il ne bloque plus aucun tri."""
    settings = settings or get_settings()
    classifier = classifier or get_perso_classifier(settings)  # refuse un fournisseur en ligne
    init_db(settings.db_path)
    if paths is None:
        paths = default_mbox_paths(settings)
    cutoff = None
    if since_days and since_days > 0:
        cutoff = datetime.now(timezone.utc) - timedelta(days=since_days)

    stats = PersoStats()
    with connect(settings.db_path) as conn:
        run_id = store.start_run(conn, started_at=_now(), classifier=classifier.label)
    try:
        _sort(_Job(settings, classifier, cutoff, limit, stats), paths)
    except ClassifierUnavailable as exc:
        stats.error, stats.error_kind, stats.error_detail = str(exc), exc.kind, exc.detail
        logger.error("Tri perso interrompu : %s %s", exc, exc.detail)
    if not paths and not stats.error:
        stats.error = "Aucune boîte Thunderbird n'a été trouvée."
        stats.error_kind = "boites"
    with connect(settings.db_path) as conn:
        store.finish_run(conn, run_id, _now(), {
            "read": stats.read, "classified": stats.classified, "rdv": stats.rdv,
            "releve": stats.releve, "virement": stats.virement, "failed": stats.failed,
            "skipped": stats.skipped, "error": stats.error, "error_kind": stats.error_kind,
            "error_detail": stats.error_detail,
        })
    return stats


@dataclass(slots=True)
class _Job:
    settings: Settings
    classifier: PersoClassifier
    cutoff: datetime | None
    limit: int | None
    stats: PersoStats


def _sort(job: _Job, paths: list[str]) -> None:
    settings, classifier, stats = job.settings, job.classifier, job.stats
    cutoff, limit = job.cutoff, job.limit
    for raw_path in paths:
        path = Path(raw_path).expanduser()
        if not path.is_file():
            logger.error("Boîte introuvable : %s", path)
            continue
        abs_path = str(path.resolve())
        size = path.stat().st_size
        with connect(settings.db_path) as conn:
            cursor = store.get_cursor(conn, abs_path)
        start = 0
        if cursor is not None and size >= cursor["last_size"]:
            start = cursor["last_offset"]
        # Fichier plus petit : compactage Thunderbird, on relit tout ; perso_seen évite
        # doublons et nouveaux appels au modèle.

        blocked = False  # un mail en échec retient le curseur de cette boîte
        for mail in read_mbox(path, since=cutoff, start_offset=start):
            key = mail_key(mail)
            with connect(settings.db_path) as conn:
                if store.is_seen(conn, key):
                    if not blocked:
                        store.set_cursor(conn, abs_path, last_offset=mail.mbox_offset, last_size=size)
                    continue
            if limit is not None and stats.classified >= limit:
                return
            stats.read += 1
            try:
                cls = classifier.classify(mail)
            except MailUnreadable as exc:
                if not _record_failure(job, mail, key, exc):
                    blocked = True
                elif not blocked:
                    with connect(settings.db_path) as conn:
                        store.set_cursor(conn, abs_path, last_offset=mail.mbox_offset, last_size=size)
                continue
            stats.classified += 1
            item = build_item(mail, cls)
            with connect(settings.db_path) as conn:
                if item and store.insert_item(conn, key, item):
                    setattr(stats, item["kind"], getattr(stats, item["kind"]) + 1)
                store.mark_seen(conn, key)
                store.clear_failure(conn, key)
                if not blocked:
                    store.set_cursor(conn, abs_path, last_offset=mail.mbox_offset, last_size=size)


def _record_failure(job: _Job, mail: RawEmail, key: str, exc: Exception) -> bool:
    """Compte un échec du modèle sur ce mail. Rend True si le mail est sauté (curseur libre),
    False s'il sera repris au prochain tri (curseur retenu)."""
    sender = organisation_from_sender(mail.sender)
    if is_medical(mail.sender, sender):
        sender = "expéditeur de santé (masqué)"
    with connect(job.settings.db_path) as conn:
        attempts = store.record_failure(
            conn, key, mail_date=mail.received_at.isoformat(), expediteur=sender
        )
        if attempts < store.MAX_ATTEMPTS:
            job.stats.failed += 1
            logger.warning("Tri perso : mail illisible pour le modèle (%s), essai %d", exc, attempts)
            return False
        store.mark_skipped(conn, key)
        job.stats.skipped += 1
        logger.warning("Tri perso : mail sauté après %d essais (%s)", attempts, exc)
        return True


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")
