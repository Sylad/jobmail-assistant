"""Tri perso : lit les boîtes Thunderbird locales et garde rendez-vous et relevés."""
from __future__ import annotations

import hashlib
import logging
import time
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
    CREDITORS,
    HEALTH_SUBJECT,
    PAYERS,
    clean_date,
    clean_organisation,
    clean_subject,
    clean_text,
    clean_time,
    is_medical,
    known_organisation,
    looks_commercial,
    looks_like_debit,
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
    echeance: int = 0  # échéances ou prélèvements d'un organisme de crédit (L26)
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
    le modèle a dit « autre » (ou « relevé » pour le paiement).

    Un virement, c'est de l'argent reçu (L26) : un organisme de crédit (Sofinco, Cofidis, Floa,
    Carrefour Banque) n'en fait jamais ; son avis de paiement, d'échéance ou de prélèvement est
    une échéance. Un « virement » dont le sujet parle de prélèvement aussi."""
    categorie = cls.categorie
    subject = mail.subject
    if known in PAYERS and categorie in ("releve", "virement", "autre") and looks_like_payment(subject):
        return "virement"
    if known in CREDITORS:
        if categorie in ("virement", "echeance", "autre") and looks_like_statement(subject):
            return "releve"
        if categorie in ("virement", "echeance") or (categorie == "autre" and looks_like_debit(subject)):
            return "echeance"
    if categorie == "virement" and looks_like_debit(subject):
        return "echeance"
    if known and known not in PAYERS and categorie == "autre" and looks_like_statement(subject):
        return "releve"
    return categorie


def build_item(mail: RawEmail, cls: Classification) -> dict | None:
    """Ce qui est gardé d'un mail classé, ou None. Les règles valent quoi que dise le modèle."""
    known = known_organisation(mail.sender, cls.organisme)
    categorie = _category(mail, cls, known)
    sante = cls.sante or is_medical(mail.sender, mail.subject, cls.organisme, cls.objet, cls.lieu)
    mail_date = mail.received_at.isoformat()
    if categorie in ("releve", "virement", "echeance"):
        if sante:  # critère 5 : de la santé, on ne garde que les rendez-vous
            return None
        organisme = known or clean_organisation(cls.organisme) or organisation_from_sender(mail.sender)
        if categorie == "releve":
            return {"kind": "releve", "mail_date": mail_date, "organisme": organisme or "organisme inconnu"}
        day = clean_date(cls.date)
        if categorie == "echeance":
            return {"kind": "echeance", "mail_date": mail_date,
                    "organisme": organisme or "organisme inconnu", "rdv_date": day}
        return {
            "kind": "virement",
            "mail_date": mail_date,
            "organisme": organisme or "organisme inconnu",
            "rdv_date": day,
            "objet": payment_state(cls.virement, f"{mail.subject}\n{mail.body_text}", day, mail_date),
        }
    if categorie != "rendez_vous":
        return None
    day, time = clean_date(cls.date), clean_time(cls.heure)
    # Un mail commercial qui parle de « rendez-vous » n'en est pas un (L26) ; on garde un mail
    # de liste de diffusion seulement s'il donne une date ET une heure.
    if looks_commercial(mail.subject) or (looks_commercial("", mail.body_text) and not (day and time)):
        return None
    item = {
        "kind": "rdv",
        "mail_date": mail_date,
        "rdv_date": day,
        "rdv_time": time,
        "sante": sante,
    }
    if sante:
        # Ni motif, ni praticien, ni spécialité, ni établissement : seulement la date, l'heure
        # et une adresse qui ne dit rien de médical.
        lieu = clean_text(cls.lieu)
        item.update(objet=HEALTH_SUBJECT, organisme="", lieu="" if is_medical(lieu) else lieu)
    else:
        # L'organisme, à défaut l'expéditeur : de quoi retrouver le mail dans Thunderbird.
        item.update(
            objet=clean_subject(cls.objet) or "Rendez-vous",
            organisme=known or clean_organisation(cls.organisme) or organisation_from_sender(mail.sender),
            lieu=clean_text(cls.lieu),
        )
    # Ni date ni lieu : rien à reporter dans un agenda, et souvent un faux positif (L26).
    if not usable_appointment(item):
        return None
    return item


def usable_appointment(item) -> bool:
    """Un rendez-vous s'affiche s'il a une date ou un lieu (dict ou PersoItem)."""
    get = item.get if isinstance(item, dict) else lambda k: getattr(item, k)
    return bool(get("rdv_date") or get("lieu"))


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
        _sort(_Job(settings, classifier, cutoff, limit, stats, run_id), paths)
    except ClassifierUnavailable as exc:
        stats.error, stats.error_kind, stats.error_detail = str(exc), exc.kind, exc.detail
        logger.error("Tri perso interrompu : %s %s", exc, exc.detail)
    if not paths and not stats.error:
        stats.error = "Aucune boîte Thunderbird n'a été trouvée."
        stats.error_kind = "boites"
    with connect(settings.db_path) as conn:
        store.finish_run(conn, run_id, _now(), {
            "read": stats.read, "classified": stats.classified, "rdv": stats.rdv,
            "releve": stats.releve, "virement": stats.virement, "echeance": stats.echeance,
            "failed": stats.failed,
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
    run_id: int = 0
    bytes_total: int = 0
    bytes_before: int = 0  # octets des boîtes déjà lues en entier
    last_progress: float = 0.0


# Écart minimal entre deux écritures de la progression (secondes) : la page la relit.
PROGRESS_EVERY = 2.0


def _progress(job: _Job, done: int, *, force: bool = False) -> None:
    """Écrit où en est le tri (octets lus, nombres du moment), au plus toutes les
    PROGRESS_EVERY secondes : la page dit « Tri en cours » avec la progression (L26)."""
    now = time.monotonic()
    if not force and now - job.last_progress < PROGRESS_EVERY:
        return
    job.last_progress = now
    s = job.stats
    with connect(job.settings.db_path) as conn:
        store.update_progress(conn, job.run_id, {
            "updated_at": _now(), "bytes_total": job.bytes_total,
            "bytes_done": min(job.bytes_before + done, job.bytes_total),
            "read": s.read, "classified": s.classified, "rdv": s.rdv, "releve": s.releve,
            "virement": s.virement, "echeance": s.echeance,
        })


def _start_offset(conn, abs_path: str, size: int) -> int:
    """Où reprendre la lecture d'une boîte. Fichier plus petit que la dernière fois :
    compactage Thunderbird, on relit tout ; perso_seen évite doublons et nouveaux appels."""
    cursor = store.get_cursor(conn, abs_path)
    if cursor is not None and size >= cursor["last_size"]:
        return cursor["last_offset"]
    return 0


def _sort(job: _Job, paths: list[str]) -> None:
    settings = job.settings
    boxes = []
    with connect(settings.db_path) as conn:
        for raw_path in paths:
            path = Path(raw_path).expanduser()
            if not path.is_file():
                logger.error("Boîte introuvable : %s", path)
                continue
            size = path.stat().st_size
            abs_path = str(path.resolve())
            boxes.append((path, abs_path, size, _start_offset(conn, abs_path, size)))
    job.bytes_total = sum(size - start for _, _, size, start in boxes)
    _progress(job, 0, force=True)
    for path, abs_path, size, start in boxes:
        if _sort_box(job, path, abs_path, size, start):
            return
        job.bytes_before += size - start
        _progress(job, 0, force=True)


def _sort_box(job: _Job, path: Path, abs_path: str, size: int, start: int) -> bool:
    """Trie une boîte ; rend True si la limite de mails est atteinte (le tri s'arrête)."""
    settings, classifier, stats = job.settings, job.classifier, job.stats
    cutoff, limit = job.cutoff, job.limit
    blocked = False  # un mail en échec retient le curseur de cette boîte
    for mail in read_mbox(path, since=cutoff, start_offset=start):
        key = mail_key(mail)
        with connect(settings.db_path) as conn:
            if store.is_seen(conn, key):
                if not blocked:
                    store.set_cursor(conn, abs_path, last_offset=mail.mbox_offset, last_size=size)
                continue
        if limit is not None and stats.classified >= limit:
            return True
        _progress(job, mail.mbox_offset - start)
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
    return False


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
