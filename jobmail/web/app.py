from __future__ import annotations

import sqlite3
import csv
import hashlib
import io
import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http import HTTPStatus
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..cleaner import (
    CleanerError,
    CleanerReport,
    delete_old_cleaner_backups,
    list_orphan_cleaner_temp_files,
    list_cleaner_backups,
    move_parsed_jobs_to_trash,
    move_orphan_cleaner_temp_files,
    move_scanned_regex_uids_to_trash,
    move_thunderbird_duplicates_to_trash,
    move_thunderbird_to_trash,
    move_to_delete,
    scan_parsed_job_mails,
    scan_old_promotions,
    scan_thunderbird_duplicates,
    scan_thunderbird_regex,
    scan_thunderbird_promotions,
)
from ..config import get_settings
from ..db import (
    all_known_technos,
    all_sender_domains,
    connect,
    get_offer,
    init_db,
    list_offers,
    update_status,
    upsert_offer,
)
from ..extraction import get_extractor
from ..extraction.base import PrivacyError
from ..cleaner.rules import classify_cleaner_candidate
from ..mail.parser import html_to_text, normalize_body
from ..mail.sources import build_mbox_source, resolve_mbox_paths
from ..models import OfferStatus
from ..models import RawEmail
from ..perso import store as perso_store
from ..perso.classifier import CLOUD_PROVIDERS as PERSO_REFUSED_PROVIDERS
from ..perso.ics import IcsEvent, build_ics
from ..perso.service import usable_appointment
from ..pipeline import run as run_pipeline
from . import news as news_mod
from . import plan_public
from .dates import format_day, format_weekday_day
from .links import build_preferred_offer_terms, extract_offer_links

# Tri perso (L26) : un tri en cours sans nouvelles depuis ce délai a été interrompu. Il écrit
# sa progression avant chaque mail, et un mail prend au plus 3 minutes à Ollama.
PERSO_STALE_MINUTES = 15


def _nombre(n) -> str:
    """Nombre à la française : « 1 234 ». Milliers séparés par une espace insécable (U+00A0) :
    l'espace fine (U+202F) ne fait que 2 px avec Inter et « 1 234 » se lisait « 1234 »
    (revue UX L26, m3). Filtre `nombre` des gabarits et bandeau du tri en cours."""
    return f"{int(n or 0):,}".replace(",", "\u00a0")


def _plural(n: int, one: str, many: str) -> str:
    """« 1 virement », « 1 240 mails classés »."""
    return _nombre(n) + " " + (one if n <= 1 else many)


def _pipeline_process_active() -> tuple[bool, int | None]:
    """Look up /proc to see if any `jobmail fetch` / `jobmail dry-run` process
    is currently alive. More reliable than the DB-insert heuristic, which
    misses the long MBOX-parsing prelude where no commit happens."""
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return False, None
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "replace")
        except (OSError, PermissionError):
            continue
        if "jobmail" in cmdline and any(
            cmd in cmdline for cmd in (" fetch", " dry-run", " extract", " watch")
        ):
            return True, int(entry.name)
    return False, None


def _process_uptime(pid: int) -> str | None:
    try:
        with open(f"/proc/{pid}/stat") as f:
            fields = f.read().split()
        # field 22 = start time (clock ticks since boot)
        start_ticks = int(fields[21])
        clk_tck = 100  # SC_CLK_TCK on Linux typical
        with open("/proc/uptime") as f:
            sys_uptime = float(f.read().split()[0])
        proc_uptime = sys_uptime - (start_ticks / clk_tck)
        m, s = divmod(int(proc_uptime), 60)
        return f"{m}m{s:02d}s"
    except (FileNotFoundError, IndexError, ValueError):
        return None


def _extract_email(s: str) -> str:
    """Return the first email address found in `s`. Handles 'Name <addr>',
    'addr', and 'Name addr@host' forms."""
    import re
    if not s:
        return ""
    m = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", s)
    return m.group(0) if m else ""


def _compute_stats(conn: sqlite3.Connection) -> dict:
    n_emails = conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0]
    n_jobs = conn.execute("SELECT COUNT(*) FROM emails WHERE job_related=1").fetchone()[0]
    n_offers = conn.execute("SELECT COUNT(*) FROM offers").fetchone()[0]
    last = conn.execute("SELECT MAX(created_at) FROM emails").fetchone()[0]
    last_extract = conn.execute("SELECT MAX(extracted_at) FROM offers").fetchone()[0]

    is_running, pid = _pipeline_process_active()
    uptime = _process_uptime(pid) if pid else None

    # Phase heuristic + progress when running.
    phase = None
    progress = None  # 0..100 or None
    if is_running:
        if n_emails == 0:
            phase = "Parsing MBOX (lecture initiale du fichier)"
        elif n_offers == 0:
            phase = "Classification locale en cours"
            if n_emails:
                progress = min(100, n_jobs * 100 // max(n_emails, 1))
        else:
            phase = "Extraction LLM en cours"
            if n_jobs:
                progress = min(100, n_offers * 100 // n_jobs)

    payload = {
        "emails": n_emails,
        "jobs": n_jobs,
        "offers": n_offers,
        "is_running": is_running,
        "pid": pid,
        "uptime": uptime,
        "phase": phase,
        "progress": progress,
        "last_activity": last_extract or last,
    }
    payload["thunderbird"] = _thunderbird_bridge_payload()
    return payload


def _parse_thunderbird_date(value: object) -> datetime:
    if isinstance(value, int | float):
        timestamp = float(value) / 1000 if value > 10_000_000_000 else float(value)
        return datetime.fromtimestamp(timestamp, tz=timezone.utc).replace(tzinfo=None)
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        try:
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                parsed = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return datetime.now(timezone.utc).replace(tzinfo=None)
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _thunderbird_message_to_raw_email(message: dict) -> RawEmail:
    subject = str(message.get("subject") or "")
    sender = str(message.get("author") or message.get("sender") or "")
    body_html = str(message.get("bodyHtml") or "")
    body_text = str(message.get("bodyPlain") or "")
    if not body_text and body_html:
        body_text = html_to_text(body_html)
    body_text = normalize_body(body_text)

    seed = str(
        message.get("messageId")
        or message.get("id")
        or f"{sender}:{subject}:{message.get('date') or ''}"
    )
    digest = hashlib.sha256(seed.encode("utf-8", "ignore")).hexdigest()[:24]
    message_id = str(message.get("messageId") or f"<jobmail-thunderbird-{digest}@local>")

    return RawEmail(
        uid=f"thunderbird:{digest}",
        message_id=message_id,
        subject=subject,
        sender=sender,
        received_at=_parse_thunderbird_date(message.get("date")),
        body_text=body_text,
        body_html=body_html,
        has_attachment=bool(message.get("hasAttachment")),
    )


def _thunderbird_cleaner_candidate(message: dict, *, min_age_days: int) -> dict | None:
    received_at = _parse_thunderbird_date(message.get("date"))
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=min_age_days)
    if received_at >= cutoff:
        return None

    subject = str(message.get("subject") or "")
    sender = str(message.get("author") or message.get("sender") or "")
    body_html = str(message.get("bodyHtml") or "")
    body_text = str(message.get("bodyPlain") or "")
    if not body_text and body_html:
        body_text = html_to_text(body_html)
    body_text = normalize_body(body_text)
    has_attachment = bool(message.get("hasAttachment"))
    decision = classify_cleaner_candidate(subject, body_text, sender, has_attachment=has_attachment)
    if decision.safety_hit:
        return {
            "candidate": False,
            "skip_reason": f"safety:{decision.safety_hit}",
        }
    if not decision.is_candidate:
        return None
    return {
        "candidate": True,
        "id": message.get("id"),
        "message_id": str(message.get("messageId") or ""),
        "subject": subject,
        "sender": sender,
        "received_at": received_at.isoformat(),
        "reason": decision.reason,
        "has_attachment": has_attachment,
        "folder_account": str(message.get("folderAccount") or ""),
        "folder_path": str(message.get("folderPath") or ""),
        "folder_name": str(message.get("folderName") or ""),
    }

BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.globals["static_version"] = str(
    int(
        max(
            (BASE_DIR / "static" / "style.css").stat().st_mtime,
            (BASE_DIR / "static" / "assets" / "cleaner.css").stat().st_mtime,
            (BASE_DIR / "static" / "assets" / "cleaner.js").stat().st_mtime,
            (BASE_DIR / "static" / "news-core.js").stat().st_mtime,
            (BASE_DIR / "static" / "news.js").stat().st_mtime,
            (BASE_DIR / "static" / "shell-status.js").stat().st_mtime,
        )
    )
)
templates.env.filters["format_day"] = format_day
templates.env.filters["format_weekday_day"] = format_weekday_day
templates.env.filters["capitalize_first"] = lambda v: (str(v)[:1].upper() + str(v)[1:]) if v else ""
# L25 : « 09:30 » → « 9 h 30 » (usage français) ; « 14:00 » → « 14 h 00 ».
templates.env.filters["nombre"] = _nombre
templates.env.filters["heure_fr"] = lambda v: f"{int(str(v)[:2])} h {str(v)[3:5]}" if v else ""

_STATUS_FR = {"new": "Nouvelle", "interesting": "Intéressante", "ignored": "Ignorée", "replied": "Répondue"}
# Filtre « statut » du tableau de bord : un statut connu, ou vide (le menu envoie status= pour « Tous »).
_DASHBOARD_STATUS_PATTERN = "^(" + "|".join(["", *(s.value for s in OfferStatus)]) + ")$"
_MODE_FR = {"remote": "Télétravail", "hybrid": "Hybride", "onsite": "Sur site", "unknown": "Non précisé"}
_CONTRACT_FR = {"cdi": "CDI", "cdd": "CDD", "freelance": "Freelance", "mission": "Mission", "unknown": "Non précisé"}
templates.env.filters["status_fr"] = lambda v: _STATUS_FR.get(str(v), str(v))
templates.env.filters["mode_fr"] = lambda v: _MODE_FR.get(str(v), str(v))
templates.env.filters["contract_fr"] = lambda v: _CONTRACT_FR.get(str(v), str(v))
# L6 — la pastille du lien Nouveautés a besoin des slugs et dates sur chaque page.
templates.env.globals["news_index"] = lambda: news_mod.news_index()
# L5/t1 — l'état du gabarit est fourni à toutes les pages, au même endroit.
templates.context_processors.append(
    lambda request: {"shell": _shell_status(get_settings()), "shell_reload": _shell_reload_target(request)}
)


def _shell_reload_target(request: Request) -> dict[str, str]:
    """Correction de revue L5 : adresse du lien « Traitement terminé · recharger la page ».

    Une page venue d'un GET se recharge par un GET de sa propre adresse (le navigateur en
    retire le #fragment, static/shell-status.js). Une page rendue par un POST (rapport de
    scan, nettoyage des sauvegardes…) ne doit jamais renvoyer son formulaire, et le GET de
    son adresse répond 405 : on vise la page GET la plus proche (préfixe de chemin le plus
    long servi en HTML par une route GET sans paramètre), à défaut l'accueil.
    """
    path = request.url.path
    if request.method == "GET":
        query = request.url.query
        return {"method": "GET", "href": f"{path}?{query}" if query else path}
    html_get_paths = {
        route.path
        for route in request.app.routes
        if "GET" in (getattr(route, "methods", None) or ())
        and getattr(route, "response_class", None) is HTMLResponse
        and "{" not in route.path
    }
    segments = [s for s in path.split("/") if s]
    while segments:
        candidate = "/" + "/".join(segments)
        if candidate in html_get_paths:
            return {"method": request.method, "href": candidate}
        segments.pop()
    return {"method": request.method, "href": "/"}


@dataclass
class CleanerScanJob:
    id: str
    status: str = "running"
    source: str = "regex"
    scanned_count: int = 0
    candidate_count: int = 0
    skipped_too_recent: int = 0
    skipped_safety: int = 0
    skipped_no_match: int = 0
    current_mailbox: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    error: str = ""
    report: CleanerReport | None = None
    min_age_days: int = 7
    max_mails: int = 0
    scan_offset: int = 0
    regex_rules: list[tuple[str, str]] = field(default_factory=list)
    cancel_requested: bool = False


@dataclass
class CleanerMoveJob:
    id: str
    status: str = "running"
    source: str = "regex"
    moved_count: int = 0
    total_count: int = 0
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    error: str = ""
    report: CleanerReport | None = None
    min_age_days: int = 7
    max_mails: int = 0
    regex_rules: list[tuple[str, str]] = field(default_factory=list)
    cancel_requested: bool = False


@dataclass
class ReanalysisJob:
    id: str
    status: str = "running"
    total_count: int = 0
    processed_count: int = 0
    updated_count: int = 0
    failed_count: int = 0
    current_subject: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    error: str = ""
    cancel_requested: bool = False


@dataclass
class RefreshJob:
    id: str
    status: str = "running"
    fetched_count: int = 0
    new_count: int = 0
    job_related_count: int = 0
    extracted_count: int = 0
    sent_to_llm_count: int = 0
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    error: str = ""


@dataclass
class ThunderbirdBridgeState:
    last_seen_at: str = ""
    last_import_at: str = ""
    last_import_new_count: int = 0
    last_import_job_count: int = 0
    last_import_fetched_count: int = 0
    last_cleaner_scan_at: str = ""
    last_cleaner_scanned_count: int = 0
    last_cleaner_candidate_count: int = 0
    last_cleaner_move_at: str = ""
    last_cleaner_moved_count: int = 0
    last_cleaner_requested_count: int = 0
    last_cleaner_resolved_count: int = 0
    last_error: str = ""


_cleaner_jobs: dict[str, CleanerScanJob] = {}
_cleaner_jobs_lock = threading.Lock()
_cleaner_move_jobs: dict[str, CleanerMoveJob] = {}
_cleaner_move_jobs_lock = threading.Lock()
_reanalysis_job: ReanalysisJob | None = None
_reanalysis_lock = threading.Lock()
_refresh_job: RefreshJob | None = None
_refresh_lock = threading.Lock()
_thunderbird_bridge_state = ThunderbirdBridgeState()
_thunderbird_bridge_lock = threading.Lock()
# L4/t5 : la seule demande que l'extension Thunderbird peut exécuter — la sélection confirmée
# dans /cleaner. Absente tant que l'écran n'a rien confirmé ; consommée dès qu'elle est servie.
_thunderbird_cleaner_request: dict | None = None
_thunderbird_cleaner_request_lock = threading.Lock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _thunderbird_bridge_payload() -> dict:
    with _thunderbird_bridge_lock:
        return {
            "last_seen_at": _thunderbird_bridge_state.last_seen_at,
            "last_import_at": _thunderbird_bridge_state.last_import_at,
            "last_import_new_count": _thunderbird_bridge_state.last_import_new_count,
            "last_import_job_count": _thunderbird_bridge_state.last_import_job_count,
            "last_import_fetched_count": _thunderbird_bridge_state.last_import_fetched_count,
            "last_cleaner_scan_at": _thunderbird_bridge_state.last_cleaner_scan_at,
            "last_cleaner_scanned_count": _thunderbird_bridge_state.last_cleaner_scanned_count,
            "last_cleaner_candidate_count": _thunderbird_bridge_state.last_cleaner_candidate_count,
            "last_cleaner_move_at": _thunderbird_bridge_state.last_cleaner_move_at,
            "last_cleaner_moved_count": _thunderbird_bridge_state.last_cleaner_moved_count,
            "last_cleaner_requested_count": _thunderbird_bridge_state.last_cleaner_requested_count,
            "last_cleaner_resolved_count": _thunderbird_bridge_state.last_cleaner_resolved_count,
            "last_error": _thunderbird_bridge_state.last_error,
        }


def _record_thunderbird_bridge_event(event: str, payload: dict) -> dict:
    now = _now_iso()
    with _thunderbird_bridge_lock:
        _thunderbird_bridge_state.last_seen_at = now
        if event == "import":
            _thunderbird_bridge_state.last_import_at = now
            _thunderbird_bridge_state.last_import_fetched_count = int(payload.get("fetched_count") or 0)
            _thunderbird_bridge_state.last_import_new_count = int(payload.get("new_count") or 0)
            _thunderbird_bridge_state.last_import_job_count = int(payload.get("job_related_count") or 0)
            _thunderbird_bridge_state.last_error = ""
        elif event == "cleaner_scan":
            _thunderbird_bridge_state.last_cleaner_scan_at = now
            _thunderbird_bridge_state.last_cleaner_scanned_count = int(payload.get("scanned_count") or 0)
            _thunderbird_bridge_state.last_cleaner_candidate_count = int(payload.get("candidate_count") or 0)
            _thunderbird_bridge_state.last_error = ""
        elif event == "cleaner_move":
            _thunderbird_bridge_state.last_cleaner_move_at = now
            _thunderbird_bridge_state.last_cleaner_moved_count = int(payload.get("moved_count") or 0)
            _thunderbird_bridge_state.last_cleaner_requested_count = int(payload.get("requested_count") or 0)
            _thunderbird_bridge_state.last_cleaner_resolved_count = int(payload.get("resolved_count") or 0)
            _thunderbird_bridge_state.last_error = ""
        elif event == "error":
            _thunderbird_bridge_state.last_error = str(payload.get("message") or "")
        else:
            raise HTTPException(status_code=400, detail="Evenement Thunderbird inconnu.")
    return _thunderbird_bridge_payload()


def _clear_thunderbird_cleaner_request() -> None:
    """Oublie la demande confirmée."""
    global _thunderbird_cleaner_request
    with _thunderbird_cleaner_request_lock:
        _thunderbird_cleaner_request = None


def _confirm_thunderbird_cleaner_request(selected_uid: list[str]) -> dict:
    """Enregistre la sélection confirmée dans /cleaner pour l'extension Thunderbird (L4/t5).

    Même règle que le déplacement MBOX : seuls les UID nommés par la requête, bornés aux
    candidats déplaçables des scans Thunderbird terminés encore en mémoire. Sélection absente,
    vide, faite de blancs ou étrangère aux scans → CleanerError, et plus aucune demande en
    attente (la précédente est oubliée aussi).
    """
    global _thunderbird_cleaner_request
    with _cleaner_jobs_lock:
        jobs = [
            job
            for job in _cleaner_jobs.values()
            if job.status == "done" and job.report is not None and job.source != "imap"
        ]
    jobs.sort(key=lambda job: job.finished_at or job.started_at, reverse=True)
    movable: dict[str, dict] = {}
    for job in jobs:
        assert job.report is not None
        for candidate in job.report.candidates:
            if candidate.can_move:
                movable.setdefault(candidate.uid, _candidate_payload(candidate))

    with _thunderbird_cleaner_request_lock:
        _thunderbird_cleaner_request = None
        uids = _requested_move_uids(selected_uid, list(movable))
        deduped: dict[str, dict] = {}
        for uid in uids:
            payload = movable[uid]
            key = payload["message_id"] or f"{payload['sender']}::{payload['subject']}::{payload['received_at']}"
            deduped.setdefault(key, payload)
        latest = jobs[0] if jobs else None
        request = {
            "request_id": uuid.uuid4().hex,
            "source": "confirmed_selection",
            "created_at": _now_iso(),
            "latest_scan_at": datetime.fromtimestamp(latest.finished_at, tz=timezone.utc).isoformat() if latest and latest.finished_at else "",
            "candidate_count": len(deduped),
            "candidates": list(deduped.values()),
        }
        _thunderbird_cleaner_request = request
        return request


def _take_thunderbird_cleaner_request() -> dict:
    """Sert la demande confirmée dans /cleaner et la consomme du même geste (L4/t5).

    Jamais « tous les candidats des scans ». L'usage unique est tenu ici, sous le verrou : il ne
    dépend pas du compte rendu de l'extension, et deux lectures simultanées ne reçoivent pas la
    même demande. Pour rejouer, il faut confirmer à nouveau la sélection dans /cleaner.
    """
    global _thunderbird_cleaner_request
    with _thunderbird_cleaner_request_lock:
        request = _thunderbird_cleaner_request
        _thunderbird_cleaner_request = None
    if request is None:
        raise CleanerError(NO_SELECTION_MESSAGE)
    return request


def _refresh_payload(job: RefreshJob | None) -> dict:
    if job is None:
        return {
            "id": "",
            "status": "idle",
            "fetched_count": 0,
            "new_count": 0,
            "job_related_count": 0,
            "extracted_count": 0,
            "sent_to_llm_count": 0,
            "extraction_failed_count": 0,
            "elapsed_seconds": 0,
            "error": "",
        }
    elapsed = int((job.finished_at or time.time()) - job.started_at)
    return {
        "id": job.id,
        "status": job.status,
        "fetched_count": job.fetched_count,
        "new_count": job.new_count,
        "job_related_count": job.job_related_count,
        "extracted_count": job.extracted_count,
        "sent_to_llm_count": job.sent_to_llm_count,
        "extraction_failed_count": max(0, job.sent_to_llm_count - job.extracted_count),
        "elapsed_seconds": elapsed,
        "error": job.error,
    }


def _run_refresh_job(settings, job: RefreshJob) -> None:
    try:
        mbox_paths = resolve_mbox_paths(settings.cleaner_mbox_patterns)
        source = build_mbox_source(mbox_paths, settings=settings) if mbox_paths else None
        stats = run_pipeline(source=source, settings=settings)
        job.fetched_count = stats.fetched
        job.new_count = stats.new
        job.job_related_count = stats.job_related
        job.extracted_count = stats.extracted
        job.sent_to_llm_count = stats.sent_to_llm
        pending_attempted, pending_extracted = _extract_pending_job_offers(settings, limit=25)
        job.sent_to_llm_count += pending_attempted
        job.extracted_count += pending_extracted
        job.status = "done"
    except Exception as e:
        job.status = "error"
        job.error = str(e)
    finally:
        job.finished_at = time.time()


def _start_refresh_job(settings) -> RefreshJob:
    global _refresh_job
    with _refresh_lock:
        if _refresh_job is not None and _refresh_job.status == "running":
            return _refresh_job
        _refresh_job = RefreshJob(id=uuid.uuid4().hex)
        job = _refresh_job
    thread = threading.Thread(target=_run_refresh_job, args=(settings, job), daemon=True)
    thread.start()
    return job


def _extract_pending_job_offers(settings, *, limit: int) -> tuple[int, int]:
    """Retry recent job-related emails that were ingested while extraction failed."""
    if limit <= 0 or not _llm_provider_available(settings):
        return 0, 0

    with connect(settings.db_path) as conn:
        rows = conn.execute(
            """
            SELECT e.uid, e.message_id, e.subject, e.sender, e.received_at, e.body_text, e.body_html
            FROM emails e
            LEFT JOIN offers o ON o.email_uid = e.uid
            WHERE e.job_related = 1
              AND o.id IS NULL
              AND e.subject != ''
              AND e.sender != ''
            ORDER BY e.created_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

    if not rows:
        return 0, 0

    extractor = get_extractor(settings)
    attempted = 0
    extracted = 0
    for row in rows:
        attempted += 1
        email = RawEmail(
            uid=row["uid"],
            message_id=row["message_id"],
            subject=row["subject"],
            sender=row["sender"],
            received_at=datetime.fromisoformat(row["received_at"]),
            body_text=row["body_text"],
            body_html=row["body_html"] or "",
        )
        try:
            extraction = extractor.extract(email, settings.target_profile)
        except PrivacyError:
            continue
        except Exception:
            continue
        if _empty_extraction(extraction):
            continue
        with connect(settings.db_path) as conn:
            upsert_offer(conn, email.uid, extraction)
        extracted += 1
    return attempted, extracted


def _reanalysis_payload(job: ReanalysisJob | None) -> dict:
    if job is None:
        return {
            "id": "",
            "status": "idle",
            "total_count": 0,
            "processed_count": 0,
            "updated_count": 0,
            "failed_count": 0,
            "current_subject": "",
            "elapsed_seconds": 0,
            "progress": None,
            "error": "",
        }
    elapsed = int((job.finished_at or time.time()) - job.started_at)
    progress = round(job.processed_count / job.total_count * 100) if job.total_count else None
    return {
        "id": job.id,
        "status": job.status,
        "total_count": job.total_count,
        "processed_count": job.processed_count,
        "updated_count": job.updated_count,
        "failed_count": job.failed_count,
        "current_subject": job.current_subject,
        "elapsed_seconds": elapsed,
        "progress": progress,
        "error": job.error,
    }


def _llm_provider_available(settings) -> bool:
    if settings.llm_provider != "ollama":
        return True
    import httpx

    try:
        resp = httpx.get(f"{settings.ollama_base_url.rstrip('/')}/api/tags", timeout=2)
        resp.raise_for_status()
    except httpx.HTTPError:
        return False
    return True


# ── L5 — état commun du gabarit (barre latérale, ligne d'état du téléphone, scrutation) ──
#
# Un seul calcul, servi à TOUTES les pages par le processeur de contexte `shell` et en JSON
# par /api/shell-status (scrutation sans rechargement, static/shell-status.js). Les textes
# sont rédigés ici : le navigateur ne fait que les recopier, la page et la scrutation ne
# peuvent donc pas diverger.

_OLLAMA_PROBE_TTL = 20.0  # secondes ; une page ne sonde pas Ollama à chaque rendu
_OLLAMA_PROBE_TIMEOUT = 0.8
_ollama_probe_cache: dict = {}


def _ollama_reachable(base_url: str) -> bool:
    now = time.monotonic()
    cached = _ollama_probe_cache.get(base_url)
    if cached is not None and now - cached[0] < _OLLAMA_PROBE_TTL:
        return cached[1]
    import httpx

    try:
        httpx.get(f"{base_url.rstrip('/')}/api/tags", timeout=_OLLAMA_PROBE_TIMEOUT).raise_for_status()
        ok = True
    except httpx.HTTPError:
        ok = False
    _ollama_probe_cache[base_url] = (now, ok)
    return ok


def _ollama_status(settings) -> dict:
    """État écrit de la connexion Ollama ; `state` choisit la couleur (ok, warn, off)."""
    if settings.llm_provider != "ollama":
        return {"state": "off", "label": "Non utilisé", "model": f"Fournisseur : {settings.llm_provider}"}
    if _ollama_reachable(settings.ollama_base_url):
        return {"state": "ok", "label": "Joignable", "model": settings.ollama_model}
    return {"state": "warn", "label": "Injoignable", "model": settings.ollama_model}


def _app_job_running() -> tuple[str, int | None, str] | None:
    """Traitement lancé depuis l'application (analyse ou réanalyse) : (phase, avancement, écoulé)."""
    refresh, reanalysis = _refresh_job, _reanalysis_job
    for job, phase in ((refresh, "Analyse des nouveaux mails"), (reanalysis, "Réanalyse des offres")):
        if job is not None and job.status == "running":
            elapsed = int(time.time() - job.started_at)
            progress = None
            if job is reanalysis and job.total_count:
                progress = round(job.processed_count / job.total_count * 100)
            m, s = divmod(elapsed, 60)
            return phase, progress, f"{m}m{s:02d}s"
    return None


def _shell_status(settings) -> dict:
    with connect(settings.db_path) as conn:
        stats = _compute_stats(conn)
    running, phase, progress, elapsed = stats["is_running"], stats["phase"], stats["progress"], stats["uptime"]
    app_job = _app_job_running()
    if not running and app_job is not None:
        running = True
        phase, progress, elapsed = app_job
    emails = stats["emails"]
    if running:
        label, detail = "En cours", phase or "Traitement en cours"
        meta = f"{elapsed} écoulé" if elapsed else ""
    else:
        label = "Au repos"
        detail = f"{emails} mail{'s' if emails > 1 else ''} ingéré{'s' if emails > 1 else ''}"
        meta = f"Dernière activité : {stats['last_activity']}" if stats["last_activity"] else ""
    return {
        "running": running,
        "label": label,
        "summary": detail,
        "meta": meta,
        "progress": progress if running else None,
        "ollama": _ollama_status(settings),
        "imap": {"enabled": bool(settings.imap_enabled), "label": "Activé" if settings.imap_enabled else "Désactivé"},
    }


def _empty_extraction(extraction) -> bool:
    return (
        not extraction.title
        and not extraction.company
        and not extraction.recruiter
        and not extraction.location
        and not extraction.technos
        and not extraction.summary
        and not extraction.offer_url
        and extraction.relevance_score == 0
    )


def _run_reanalysis_job(settings, job: ReanalysisJob) -> None:
    from datetime import datetime

    try:
        extractor = get_extractor(settings)
        with connect(settings.db_path) as conn:
            rows = conn.execute(
                """
                SELECT e.uid, e.message_id, e.subject, e.sender, e.received_at, e.body_text, e.body_html
                FROM emails e
                WHERE e.job_related = 1
                ORDER BY e.received_at DESC
                """
            ).fetchall()
        job.total_count = len(rows)
        for row in rows:
            if job.cancel_requested:
                job.status = "cancelled"
                return
            job.current_subject = row["subject"] or ""
            email = RawEmail(
                uid=row["uid"],
                message_id=row["message_id"],
                subject=row["subject"],
                sender=row["sender"],
                received_at=datetime.fromisoformat(row["received_at"]),
                body_text=row["body_text"],
                body_html=row["body_html"] or "",
            )
            try:
                extraction = extractor.extract(email, settings.target_profile)
            except PrivacyError:
                job.failed_count += 1
            except Exception:
                job.failed_count += 1
            else:
                if _empty_extraction(extraction):
                    job.failed_count += 1
                else:
                    with connect(settings.db_path) as conn:
                        upsert_offer(conn, email.uid, extraction)
                    job.updated_count += 1
            finally:
                job.processed_count += 1
        job.status = "done"
    except Exception as e:
        job.status = "error"
        job.error = str(e)
    finally:
        job.finished_at = time.time()


def _load_saved_regex_rules(settings) -> list[tuple[str, str]]:
    path = settings.cleaner_regex_rules_path
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError):
        return []
    rules = raw.get("rules", []) if isinstance(raw, dict) else raw
    loaded: list[tuple[str, str]] = []
    if not isinstance(rules, list):
        return []
    for item in rules:
        if not isinstance(item, dict):
            continue
        sender = str(item.get("sender_regex", "")).strip()
        subject = str(item.get("subject_regex", "")).strip()
        if sender or subject:
            loaded.append((sender, subject))
    return loaded


def _save_regex_rules(settings, rules: list[tuple[str, str]]) -> None:
    clean_rules = [{"sender_regex": sender, "subject_regex": subject} for sender, subject in rules if sender or subject]
    path = settings.cleaner_regex_rules_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"rules": clean_rules}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _format_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} GB"


def _cleaner_context(
    *,
    request: Request,
    settings,
    report: CleanerReport | None = None,
    min_age_days: int | None = None,
    max_mails: int | None = None,
    scan_offset: int = 0,
    source: str = "thunderbird",
    sender_regex: str = "",
    subject_regex: str = "",
    regex_rules: list[tuple[str, str]] | None = None,
    regex_job_id: str = "",
    error: str = "",
    moved_count: int = 0,
    moved_destination: str = "",
    backup_deleted_count: int = 0,
    backup_deleted_bytes: int = 0,
    backup_retention_days: int | None = None,
    temp_moved_count: int = 0,
    temp_moved_bytes: int = 0,
    temp_destination: str = "",
) -> dict:
    if regex_rules is None and not sender_regex and not subject_regex:
        regex_rules = _load_saved_regex_rules(settings)
    display_rules = _display_regex_rules(regex_rules, sender_regex, subject_regex)
    backup_summary = list_cleaner_backups(settings, retention_days=backup_retention_days)
    temp_summary = list_orphan_cleaner_temp_files(settings)
    return {
        "request": request,
        "report": report,
        "min_age_days": min_age_days or settings.cleaner_min_age_days,
        "max_mails": settings.cleaner_max_mails if max_mails is None else max_mails,
        "scan_offset": max(0, scan_offset),
        "source": source,
        "sender_regex": sender_regex,
        "subject_regex": subject_regex,
        "regex_rules": display_rules,
        "regex_job_id": regex_job_id,
        "delete_folder": settings.cleaner_delete_folder,
        "mbox_patterns": settings.cleaner_mbox_patterns,
        "error": error,
        "moved_count": moved_count,
        "moved_destination": moved_destination,
        "backup_summary": backup_summary,
        "backup_total_size": _format_bytes(backup_summary.total_bytes),
        "backup_eligible_size": _format_bytes(backup_summary.eligible_bytes),
        "backup_deleted_count": backup_deleted_count,
        "backup_deleted_size": _format_bytes(backup_deleted_bytes),
        "temp_summary": temp_summary,
        "temp_total_size": _format_bytes(temp_summary.total_bytes),
        "temp_moved_count": temp_moved_count,
        "temp_moved_size": _format_bytes(temp_moved_bytes),
        "temp_destination": temp_destination,
        "provider": settings.llm_provider,
        "imap_enabled": settings.imap_enabled,
    }


def _display_regex_rules(
    regex_rules: list[tuple[str, str]] | None,
    sender_regex: str = "",
    subject_regex: str = "",
) -> list[tuple[str, str]]:
    rules = regex_rules if regex_rules is not None else []
    if not rules and (sender_regex or subject_regex):
        rules = [(sender_regex, subject_regex)]
    visible = [(sender, subject) for sender, subject in rules if sender or subject]
    while len(visible) < 5:
        visible.append(("", ""))
    return visible


def _form_regex_rules(sender_values: list[str], subject_values: list[str], sender_regex: str, subject_regex: str) -> list[tuple[str, str]]:
    max_len = max(len(sender_values), len(subject_values))
    rules: list[tuple[str, str]] = []
    for index in range(max_len):
        sender = sender_values[index].strip() if index < len(sender_values) else ""
        subject = subject_values[index].strip() if index < len(subject_values) else ""
        if sender or subject:
            rules.append((sender, subject))
    if not rules and (sender_regex.strip() or subject_regex.strip()):
        rules.append((sender_regex.strip(), subject_regex.strip()))
    return rules


def _report_to_csv(report: CleanerReport) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["uid", "source", "mailbox", "date", "sender", "subject", "reason", "source_path"])
    for candidate in report.candidates:
        writer.writerow([
            candidate.uid,
            candidate.source,
            candidate.mailbox,
            candidate.received_at.isoformat(),
            candidate.sender,
            candidate.subject,
            candidate.reason,
            candidate.source_path,
        ])
    return out.getvalue()


def _candidate_payload(candidate) -> dict:
    return {
        "uid": candidate.uid,
        "received_at": candidate.received_at.isoformat(),
        "received_date": candidate.received_at.strftime("%Y-%m-%d"),
        "sender": candidate.sender,
        "subject": candidate.subject,
        "reason": candidate.reason,
        "message_id": candidate.message_id,
        "source": candidate.source,
        "mailbox": candidate.mailbox,
        "source_path": candidate.source_path,
        "offer_id": candidate.offer_id,
        "status": candidate.status,
        "score": candidate.score,
        "company": candidate.company,
        "duplicate_of": candidate.duplicate_of,
        "can_move": candidate.can_move,
    }


def _report_payload(report: CleanerReport) -> dict:
    return {
        "scanned_count": report.scanned_count,
        "candidate_count": report.candidate_count,
        "skipped_too_recent": report.skipped_too_recent,
        "skipped_safety": report.skipped_safety,
        "skipped_no_match": report.skipped_no_match,
        "top_senders": [{"sender": sender, "count": count} for sender, count in report.top_senders],
        "candidates": [_candidate_payload(candidate) for candidate in report.candidates],
    }


def _cleaner_state_payload(settings, *, source: str = "thunderbird") -> dict:
    return {
        "source": source,
        "min_age_days": settings.cleaner_min_age_days,
        "max_mails": settings.cleaner_max_mails,
        "scan_offset": 0,
        "delete_folder": settings.cleaner_delete_folder,
        "mbox_patterns": settings.cleaner_mbox_patterns,
        "regex_rules": [
            {"sender_regex": sender, "subject_regex": subject}
            for sender, subject in _display_regex_rules(_load_saved_regex_rules(settings))
        ],
        "imap_enabled": settings.imap_enabled,
    }


def _job_payload(job: CleanerScanJob) -> dict:
    elapsed = int((job.finished_at or time.time()) - job.started_at)
    return {
        "id": job.id,
        "status": job.status,
        "scanned_count": job.scanned_count,
        "candidate_count": job.candidate_count,
        "skipped_too_recent": job.skipped_too_recent,
        "skipped_safety": job.skipped_safety,
        "skipped_no_match": job.skipped_no_match,
        "current_mailbox": job.current_mailbox,
        "elapsed_seconds": elapsed,
        "error": job.error,
        "result_url": f"/cleaner/scan/result/{job.id}" if job.status == "done" else "",
        "result_json_url": f"/cleaner/scan/result-json/{job.id}" if job.status == "done" else "",
        "cancel_url": f"/cleaner/scan/cancel/{job.id}" if job.status == "running" else "",
    }


def _move_job_payload(job: CleanerMoveJob) -> dict:
    elapsed = int((job.finished_at or time.time()) - job.started_at)
    return {
        "id": job.id,
        "status": job.status,
        "moved_count": job.moved_count,
        "total_count": job.total_count,
        "elapsed_seconds": elapsed,
        "error": job.error,
        "result_url": f"/cleaner/move/status/{job.id}/result" if job.status == "done" else "",
        "result_json_url": f"/cleaner/move/status/{job.id}/result-json" if job.status == "done" else "",
        "cancel_url": f"/cleaner/move/cancel/{job.id}" if job.status == "running" else "",
    }


NO_SELECTION_MESSAGE = "Aucun mail sélectionné : rien n'a été déplacé."


def _requested_move_uids(selected_uid: list[str], scanned_uids: list[str] | None = None) -> list[str]:
    """UID à déplacer : uniquement ceux que la requête nomme, jamais « tout » par défaut.

    Une sélection absente, vide ou faite de blancs ne déplace rien (CleanerError), pour toutes
    les phases. Pour la phase regex, `scanned_uids` borne la sélection aux candidats du scan.
    """
    requested = [uid for uid in selected_uid if uid.strip()]
    if scanned_uids is not None:
        wanted = set(requested)
        requested = [uid for uid in scanned_uids if uid in wanted]
    if not requested:
        raise CleanerError(NO_SELECTION_MESSAGE)
    return requested


def _regex_job_move_context(job_id: str) -> tuple[list[str], CleanerReport, list[tuple[str, str]], int, int] | None:
    with _cleaner_jobs_lock:
        job = _cleaner_jobs.get(job_id)
        if job is None or job.status != "done" or job.report is None:
            return None
        report = job.report
        uids = [candidate.uid for candidate in report.candidates]
        return uids, report, list(job.regex_rules), job.min_age_days, job.max_mails


def create_app() -> FastAPI:
    settings = get_settings()
    init_db(settings.db_path)

    app = FastAPI(title="JobMail Assistant", version="0.1.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^(moz-extension://.*|chrome-extension://.*|http://127\.0\.0\.1(?::\d+)?|http://localhost(?::\d+)?)$",
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "X-JobMail-Client"],
    )
    # Captures des Nouveautés : servies depuis le dossier compilé (monté avant /static).
    app.mount(
        news_mod.NEWS_URL_BASE,
        StaticFiles(directory=str(news_mod.NEWS_DATA_DIR), check_dir=False),
        name="news-data",
    )
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

    @app.exception_handler(StarletteHTTPException)
    async def _html_not_found(request: Request, exc: StarletteHTTPException):
        # L19 : une adresse inconnue ouverte dans le navigateur reçoit la page d'erreur de
        # l'application (titre, langue, chemin de retour — Nielsen 9) au lieu du JSON brut
        # {"detail": "Not Found"}. Les API, les fichiers statiques et les clients qui ne
        # demandent pas de HTML gardent la réponse JSON de FastAPI.
        wants_html = "text/html" in request.headers.get("accept", "")
        api_path = request.url.path.startswith(("/api/", "/static/"))
        if exc.status_code == 404 and request.method == "GET" and wants_html and not api_path:
            # L19/t6 : une route existante qui lève son propre 404 (scan ou déplacement
            # expiré) garde son message ; seule l'adresse inconnue (détail par défaut de
            # Starlette, « Not Found ») reçoit le texte générique.
            detail = exc.detail if isinstance(exc.detail, str) else ""
            if detail and detail != HTTPStatus.NOT_FOUND.phrase:
                nf_text = f"{detail} Le lien a peut-être expiré : repartez du tableau de bord."
            else:
                nf_text = (
                    "Cette adresse ne correspond à aucune page de JobMail : "
                    "le lien est peut-être ancien ou mal recopié."
                )
            return templates.TemplateResponse(
                request,
                "not_found.html",
                {
                    "provider": settings.llm_provider,
                    "imap_enabled": settings.imap_enabled,
                    "nf_title": "Page introuvable",
                    "nf_text": nf_text,
                },
                status_code=404,
            )
        return await http_exception_handler(request, exc)

    @app.get("/", response_class=HTMLResponse)
    def dashboard(
        request: Request,
        status: str | None = Query(None, pattern=_DASHBOARD_STATUS_PATTERN),
        techno: str | None = Query(None),
        sender: str | None = Query(None),
        since_days: int | None = Query(None, ge=0, le=365),
        min_score: int = Query(0, ge=0, le=10),
        esn: str = Query("all", pattern="^(all|hide|only)$"),
        page: int = Query(1, ge=1),
    ):
        _per_page = 50
        with connect(settings.db_path) as conn:
            status_filter = OfferStatus(status) if status else None
            offers = list_offers(
                conn,
                status=status_filter,
                techno=techno,
                min_score=min_score,
                sender_contains=sender,
                since_days=since_days,
                esn_mode=esn,
            )
            every_offer = list_offers(conn)
            technos = all_known_technos(conn)
            senders = all_sender_domains(conn)
            stats = _compute_stats(conn)

        # Compteurs du haut de page : toujours sur toutes les offres, jamais sur le filtre.
        total_count = len(every_offer)
        kpi_high = sum(1 for o in every_offer if o.extraction.relevance_score >= 8)
        kpi_new  = sum(1 for o in every_offer if o.status.value == "new")

        # Pagination
        total_offers = len(offers)
        total_pages  = max(1, (total_offers + _per_page - 1) // _per_page)
        page         = min(max(1, page), total_pages)
        start        = (page - 1) * _per_page
        paginated    = offers[start : start + _per_page]

        # Filter query string for pagination links (excludes 'page')
        _parts = []
        if status:
            _parts.append(f"status={status}")
        if techno:
            _parts.append(f"techno={techno}")
        if sender:
            _parts.append(f"sender={sender}")
        if since_days:
            _parts.append(f"since_days={since_days}")
        if min_score:
            _parts.append(f"min_score={min_score}")
        if esn != "all":
            _parts.append(f"esn={esn}")
        filter_query = "&".join(_parts)

        return templates.TemplateResponse(
            request,
            "dashboard.html",
            {
                "offers": paginated,
                "all_offers_count": total_offers,
                "total_count": total_count,
                "kpi_high": kpi_high,
                "kpi_new": kpi_new,
                "page": page,
                "total_pages": total_pages,
                "per_page": _per_page,
                "filter_query": filter_query,
                "technos": technos,
                "senders": senders,
                "all_statuses": [s.value for s in OfferStatus],
                "current_status": status or "",
                "current_techno": techno or "",
                "current_sender": sender or "",
                "current_since_days": since_days or 0,
                "current_min_score": min_score,
                "current_esn": esn,
                "provider": settings.llm_provider,
                "imap_enabled": settings.imap_enabled,
                "stats": stats,
                "reanalysis_job": _reanalysis_payload(_reanalysis_job),
            },
        )

    @app.get("/nouveautes", response_class=HTMLResponse)
    def nouveautes(request: Request):
        return templates.TemplateResponse(
            request,
            "nouveautes.html",
            {"news": news_mod.load_news(), "provider": settings.llm_provider},
        )

    @app.get("/plan-de-travail", response_class=HTMLResponse)
    def plan_de_travail(request: Request):
        plan = plan_public.load_public_plan(
            plan_public.PLAN_PATH,
            news_mod.news_titles_by_lot(news_mod.load_news().entries),
        )
        recent = plan_public.RECENT_DONE
        sections = [
            {
                "id": "en-cours",
                "title": "En cours",
                "intro": "Ce qui est en train d'être fait en ce moment.",
                "lots": plan.doing,
                "empty": "Rien en cours pour l'instant.",
            },
            {
                "id": "prevu",
                "title": "Prévu",
                "intro": "La suite, dans l'ordre du plan.",
                "lots": plan.todo,
                "empty": "Les prochains travaux seront annoncés ici.",
            },
            {
                "id": "livre",
                "title": "Récemment livré",
                "intro": (
                    f"Les {recent} derniers travaux terminés, sur {plan.counts['done']} au total."
                    if plan.counts["done"] > recent
                    else "Les derniers travaux terminés."
                ),
                "lots": plan.done,
                "empty": "Rien de livré pour l'instant.",
                "news": True,
            },
        ]

        def state_label(lot) -> str:
            """Ce que le groupe ne dit pas déjà ; vide sinon (pas de « En cours » répété)."""
            if lot.status == "done":
                return f"Livré le {format_day(lot.finished)}" if lot.finished else ""
            if lot.ready:
                return "Prêt, en attente de livraison"
            return ""

        return templates.TemplateResponse(
            request,
            "plan.html",
            {
                "plan": plan,
                "sections": sections,
                "summary": plan_public.plan_summary(plan.counts),
                "state_label": state_label,
                "steps_label": plan_public.steps_label,
                "provider": settings.llm_provider,
            },
        )

    def _perso_lists(items, today: str | None = None):
        """Éléments à traiter, dans l'ordre de la page (L26) : rendez-vous à venir (le plus
        proche en haut, puis ceux sans date), rendez-vous passés (le plus récent en haut),
        virements, relevés et échéances. Un rendez-vous sans date ni lieu n'est pas listé :
        rien à reporter, et souvent un faux positif d'un tri d'avant L26."""
        today = today or datetime.now().date().isoformat()
        rdv = [i for i in items if i.kind == "rdv" and not i.traite and usable_appointment(i)]
        upcoming = sorted(
            (i for i in rdv if not i.rdv_date or i.rdv_date >= today),
            key=lambda i: (not i.rdv_date, i.rdv_date, i.rdv_time, i.mail_date),
        )
        past = sorted(
            (i for i in rdv if i.rdv_date and i.rdv_date < today),
            key=lambda i: (i.rdv_date, i.rdv_time), reverse=True,
        )
        virements = sorted(
            (i for i in items if i.kind == "virement" and not i.traite),
            key=lambda i: (i.rdv_date or i.mail_date[:10], i.mail_date), reverse=True,
        )
        releves = sorted(
            (i for i in items if i.kind in ("releve", "echeance") and not i.traite),
            key=lambda i: i.mail_date, reverse=True,
        )
        return upcoming, past, virements, releves

    def _perso_run_state(run: dict | None) -> dict | None:
        """Un tri sans date de fin est en cours (L26) : la page le dit, avec sa progression,
        au lieu du bilan d'un tri fini. Sans nouvelles depuis PERSO_STALE_MINUTES, il a été
        interrompu (processus arrêté) et la page le dit aussi."""
        if run is None or run.get("finished_at"):
            return None
        now = datetime.now().astimezone()
        try:
            seen = datetime.fromisoformat(run.get("updated_at") or run["started_at"])
            if seen.tzinfo is None:
                seen = seen.astimezone()
        except ValueError:
            seen = now
        started = run["started_at"]
        start_time = started[11:16] if len(started) >= 16 else ""
        total, done = run.get("bytes_total") or 0, run.get("bytes_done") or 0
        percent = min(100, done * 100 // total) if total else None
        counts = (
            _plural(run.get("classified_count") or 0, "mail classé", "mails classés"),
            _plural(run.get("rdv_count") or 0, "rendez-vous", "rendez-vous"),
            _plural(run.get("virement_count") or 0, "virement", "virements"),
            _plural(run.get("releve_count") or 0, "relevé", "relevés"),
            _plural(run.get("echeance_count") or 0, "échéance", "échéances"),
        )
        found = f"{counts[0]} ; repérés pour l'instant : {', '.join(counts[1:4])} et {counts[4]}."
        if now - seen > timedelta(minutes=PERSO_STALE_MINUTES):
            return {
                "stale": True,
                "text": (
                    f"Le tri commencé le {format_weekday_day(started)} ne donne plus de nouvelles "
                    f"depuis {seen.hour} h {seen.minute:02d} : il a sans doute été interrompu "
                    f"({counts[0]} avant l'arrêt). Relancez-le : il reprend où il s'est arrêté."
                ),
                "percent": percent,
            }
        heure = f" à {int(start_time[:2])} h {start_time[3:5]}" if start_time else ""
        progress = f" — {percent} % des boîtes lus" if percent is not None else ""
        return {
            "stale": False,
            "text": f"Tri en cours, commencé le {format_weekday_day(started)}{heure}{progress}. {found}",
            "percent": percent,
        }

    @app.get("/tri-perso", response_class=HTMLResponse)
    def tri_perso(request: Request, fait: int | None = Query(None), etat: str = Query("1")):
        with connect(settings.db_path) as conn:
            items = perso_store.list_items(conn)
            last_run = perso_store.last_run(conn)
            skipped = perso_store.skipped_mails(conn)
        today = datetime.now().date().isoformat()
        rdv, rdv_past, virements, releves = _perso_lists(items, today)
        done = [i for i in items if i.traite and (i.kind != "rdv" or usable_appointment(i))]
        # L25 (revue UX, M1) : après « Marquer comme traité », un message dit ce qui a changé.
        flash = None
        if fait is not None:
            flash_item = next((i for i in items if i.id == fait), None)
            if flash_item is not None and flash_item.traite == (etat == "1"):
                flash = {"item": flash_item, "traite": flash_item.traite}
        provider = settings.llm_provider
        if provider == "ollama":
            classifier = f"Ollama · {settings.ollama_model}"
        elif provider == "mock":
            classifier = "les règles de démonstration, sans IA (LLM_PROVIDER=mock)"
        else:
            classifier = ""
        return templates.TemplateResponse(
            request,
            "tri_perso.html",
            {
                "rdv": rdv,
                "rdv_past": rdv_past,
                "running": _perso_run_state(last_run),
                "virements": virements,
                "releves": releves,
                "done": done,
                "last_run": last_run,
                "skipped": skipped,
                "flash": flash,
                "today": today,
                "refused": provider in PERSO_REFUSED_PROVIDERS,
                "classifier": classifier,
                "provider": provider,
                "ollama_url": settings.ollama_base_url,
                "ollama_model": settings.ollama_model,
                "max_attempts": perso_store.MAX_ATTEMPTS,
                "imap_enabled": settings.imap_enabled,
            },
        )

    @app.get("/api/tri-perso/statut")
    def tri_perso_statut():
        """Scrutée par static/tri-perso.js pendant un tri (L26) : le bandeau suit la
        progression, puis la page se recharge pour montrer le bilan."""
        with connect(settings.db_path) as conn:
            run = perso_store.last_run(conn)
        state = _perso_run_state(run)
        return {
            "running": bool(state and not state["stale"]),
            "stale": bool(state and state["stale"]),
            "text": state["text"] if state else "",
            "percent": state["percent"] if state else None,
            "run_id": run["id"] if run else None,
        }

    @app.get("/tri-perso/{item_id}/agenda.ics")
    def tri_perso_ics(item_id: int):
        with connect(settings.db_path) as conn:
            item = perso_store.get_item(conn, item_id)
        if item is None or item.kind != "rdv" or not item.rdv_date:
            raise HTTPException(status_code=404, detail="Aucun rendez-vous daté à cette adresse.")
        summary = item.objet if not item.organisme else f"{item.objet} · {item.organisme}"
        body = build_ics(IcsEvent(
            uid=f"tri-perso-{item.id}-{item.rdv_date}@jobmail.local",
            summary=summary,
            day=item.rdv_date,
            time=item.rdv_time,
            location=item.lieu,
        ))
        return Response(
            content=body.encode("utf-8"),
            media_type="text/calendar; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="rendez-vous-{item.rdv_date}.ics"'},
        )

    @app.post("/tri-perso/{item_id}/traite")
    def tri_perso_traite(item_id: int, traite: str = Form("1")):
        """Revient sur la page avec un message et une ancre : l'élément suivant de la liste
        (ou le précédent, ou le message s'il n'en reste aucun) après « Marquer comme traité »,
        l'élément lui-même après « Remettre à traiter » (revue UX L25, M1)."""
        done = traite == "1"
        with connect(settings.db_path) as conn:
            todo = [i.id for lst in _perso_lists(perso_store.list_items(conn)) for i in lst]
            if not perso_store.set_traite(conn, item_id, done):
                raise HTTPException(status_code=404, detail="Élément introuvable.")
        target = f"perso-{item_id}"
        if done:
            target = "perso-statut"
            if item_id in todo:
                pos = todo.index(item_id)
                rest = todo[pos + 1:] or todo[:pos][-1:]
                if rest:
                    target = f"perso-{rest[0]}"
        return RedirectResponse(
            url=f"/tri-perso?fait={item_id}&etat={'1' if done else '0'}#{target}", status_code=303
        )

    @app.get("/api/status")
    def api_status():
        with connect(settings.db_path) as conn:
            return _compute_stats(conn)

    @app.get("/api/shell-status")
    def api_shell_status():
        # L5/t2 — scrutée par static/shell-status.js à la place du rechargement de la page.
        return _shell_status(settings)

    @app.get("/api/thunderbird/bridge")
    def api_thunderbird_bridge():
        return _thunderbird_bridge_payload()

    @app.post("/api/thunderbird/bridge/event")
    def api_thunderbird_bridge_event(payload: dict):
        event = str(payload.get("event") or "")
        data = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
        return _record_thunderbird_bridge_event(event, data)

    @app.post("/api/thunderbird/import")
    def api_thunderbird_import(payload: dict):
        messages = payload.get("messages")
        if not isinstance(messages, list):
            raise HTTPException(status_code=400, detail="Le champ messages doit etre une liste.")
        if not messages:
            return {
                "fetched_count": 0,
                "new_count": 0,
                "job_related_count": 0,
                "extracted_count": 0,
                "sent_to_llm_count": 0,
                "skipped_non_job_count": 0,
            }

        raw_emails = []
        for message in messages:
            if not isinstance(message, dict):
                continue
            raw_email = _thunderbird_message_to_raw_email(message)
            if raw_email.subject or raw_email.body_text:
                raw_emails.append(raw_email)

        stats = run_pipeline(source=raw_emails, settings=settings, dry_run=False)
        result = {
            "fetched_count": stats.fetched,
            "new_count": stats.new,
            "job_related_count": stats.job_related,
            "extracted_count": stats.extracted,
            "sent_to_llm_count": stats.sent_to_llm,
            "skipped_non_job_count": stats.skipped_non_job,
        }
        _record_thunderbird_bridge_event("import", result)
        return result

    @app.post("/api/thunderbird/cleaner/scan")
    def api_thunderbird_cleaner_scan(payload: dict):
        messages = payload.get("messages")
        if not isinstance(messages, list):
            raise HTTPException(status_code=400, detail="Le champ messages doit etre une liste.")
        min_age_days = int(payload.get("minAgeDays") or settings.cleaner_min_age_days)
        min_age_days = max(1, min(365, min_age_days))

        candidates = []
        skipped_safety = 0
        skipped_too_recent = 0
        skipped_no_match = 0
        for message in messages:
            if not isinstance(message, dict):
                continue
            candidate = _thunderbird_cleaner_candidate(message, min_age_days=min_age_days)
            if candidate is None:
                received_at = _parse_thunderbird_date(message.get("date"))
                cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=min_age_days)
                if received_at >= cutoff:
                    skipped_too_recent += 1
                else:
                    skipped_no_match += 1
                continue
            if not candidate.get("candidate"):
                skipped_safety += 1
                continue
            candidates.append(candidate)

        result = {
            "scanned_count": len(messages),
            "candidate_count": len(candidates),
            "skipped_too_recent": skipped_too_recent,
            "skipped_safety": skipped_safety,
            "skipped_no_match": skipped_no_match,
            "candidates": candidates,
        }
        _record_thunderbird_bridge_event("cleaner_scan", result)
        return result

    @app.get("/api/thunderbird/cleaner/latest-request")
    def api_thunderbird_cleaner_latest_request():
        try:
            return _take_thunderbird_cleaner_request()
        except CleanerError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/thunderbird/cleaner/request")
    def api_thunderbird_cleaner_request(
        confirm_move: str = Form(""),
        selected_uid: list[str] = Form(default=[]),
    ):
        # L4/t5 : /cleaner confie SA sélection à l'extension. Thunderbird reste ouvert ici
        # (c'est lui qui déplace), donc pas de confirmation « Thunderbird est fermé ».
        if confirm_move != "yes":
            _clear_thunderbird_cleaner_request()
            raise HTTPException(status_code=400, detail="Confirmation obligatoire avant de confier la sélection à l'extension.")
        try:
            request = _confirm_thunderbird_cleaner_request(selected_uid)
        except CleanerError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return {
            "request_id": request["request_id"],
            "candidate_count": request["candidate_count"],
            "created_at": request["created_at"],
        }

    @app.post("/offers/reanalyze/start")
    def start_offer_reanalysis():
        global _reanalysis_job
        with _reanalysis_lock:
            if _reanalysis_job is not None and _reanalysis_job.status == "running":
                return _reanalysis_payload(_reanalysis_job)
            if not _llm_provider_available(settings):
                raise HTTPException(status_code=503, detail=f"Provider {settings.llm_provider!r} indisponible.")
            _reanalysis_job = ReanalysisJob(id=uuid.uuid4().hex)
            thread = threading.Thread(
                target=_run_reanalysis_job,
                args=(settings, _reanalysis_job),
                daemon=True,
            )
            thread.start()
            return _reanalysis_payload(_reanalysis_job)

    @app.get("/offers/reanalyze/status")
    def offer_reanalysis_status():
        return _reanalysis_payload(_reanalysis_job)

    @app.post("/offers/reanalyze/cancel")
    def cancel_offer_reanalysis():
        with _reanalysis_lock:
            if _reanalysis_job is not None and _reanalysis_job.status == "running":
                _reanalysis_job.cancel_requested = True
                return _reanalysis_payload(_reanalysis_job)
            return _reanalysis_payload(_reanalysis_job)

    @app.get("/cleaner", response_class=HTMLResponse)
    def cleaner(request: Request):
        return templates.TemplateResponse(
            request,
            "cleaner.html",
            _cleaner_context(request=request, settings=settings)
            | {"cleaner_initial_state": _cleaner_state_payload(settings)},
        )

    @app.get("/cleaner/state")
    def cleaner_state(source: str = Query("thunderbird")):
        if source not in {"thunderbird", "regex", "parsed_jobs", "duplicates", "imap"}:
            raise HTTPException(status_code=400, detail="Source de cleaner inconnue.")
        return _cleaner_state_payload(settings, source=source)

    @app.post("/cleaner/regex-rules")
    def cleaner_save_regex_rules(payload: dict):
        raw_rules = payload.get("rules", [])
        if not isinstance(raw_rules, list):
            raise HTTPException(status_code=400, detail="Format de regles invalide.")
        sender_values: list[str] = []
        subject_values: list[str] = []
        for item in raw_rules:
            if not isinstance(item, dict):
                continue
            sender_values.append(str(item.get("sender_regex", "")))
            subject_values.append(str(item.get("subject_regex", "")))
        regex_rules = _form_regex_rules(sender_values, subject_values, "", "")
        _save_regex_rules(settings, regex_rules)
        return {
            "saved": True,
            "regex_rules": [
                {"sender_regex": sender, "subject_regex": subject}
                for sender, subject in _display_regex_rules(regex_rules)
            ],
        }

    @app.post("/cleaner/backups/cleanup", response_class=HTMLResponse)
    def cleaner_backup_cleanup(
        request: Request,
        retention_days: int = Form(settings.cleaner_backup_retention_days),
        confirm_cleanup: str = Form(""),
    ):
        if confirm_cleanup != "yes":
            return templates.TemplateResponse(
                request,
                "cleaner.html",
                _cleaner_context(
                    request=request,
                settings=settings,
                backup_retention_days=retention_days,
                error="Confirmation obligatoire avant de nettoyer les backups.",
                ),
                status_code=400,
            )
        cleanup = delete_old_cleaner_backups(settings, retention_days=retention_days)
        return templates.TemplateResponse(
            request,
            "cleaner.html",
            _cleaner_context(
                request=request,
                settings=settings,
                backup_deleted_count=cleanup.deleted_count,
                backup_deleted_bytes=cleanup.deleted_bytes,
                backup_retention_days=retention_days,
            ),
        )

    @app.post("/cleaner/temp/cleanup", response_class=HTMLResponse)
    def cleaner_temp_cleanup(
        request: Request,
        confirm_temp_cleanup: str = Form(""),
    ):
        if confirm_temp_cleanup != "yes":
            return templates.TemplateResponse(
                request,
                "cleaner.html",
                _cleaner_context(
                    request=request,
                    settings=settings,
                    error="Confirmation obligatoire avant de deplacer les temporaires orphelins.",
                ),
                status_code=400,
            )
        destination = Path("/mnt/c/Users/Sylvain Ladoire/Documents/JobMail-Thunderbird-Backups")
        try:
            cleanup = move_orphan_cleaner_temp_files(settings, destination_root=destination)
        except CleanerError as e:
            return templates.TemplateResponse(
                request,
                "cleaner.html",
                _cleaner_context(request=request, settings=settings, error=str(e)),
                status_code=400,
            )
        return templates.TemplateResponse(
            request,
            "cleaner.html",
            _cleaner_context(
                request=request,
                settings=settings,
                temp_moved_count=cleanup.moved_count,
                temp_moved_bytes=cleanup.moved_bytes,
                temp_destination=str(cleanup.destination),
            ),
        )

    @app.get("/cleaner/jobs", response_class=HTMLResponse)
    def cleaner_jobs(request: Request):
        return templates.TemplateResponse(
            request,
            "cleaner.html",
            _cleaner_context(request=request, settings=settings, source="parsed_jobs")
            | {"cleaner_initial_state": _cleaner_state_payload(settings, source="parsed_jobs")},
        )

    @app.get("/cleaner/duplicates", response_class=HTMLResponse)
    def cleaner_duplicates(request: Request):
        return templates.TemplateResponse(
            request,
            "cleaner.html",
            _cleaner_context(request=request, settings=settings, source="duplicates")
            | {"cleaner_initial_state": _cleaner_state_payload(settings, source="duplicates")},
        )

    @app.post("/cleaner/scan", response_class=HTMLResponse)
    def cleaner_scan(
        request: Request,
        min_age_days: int = Form(settings.cleaner_min_age_days),
        max_mails: int = Form(settings.cleaner_max_mails),
        scan_offset: int = Form(0),
        source: str = Form("thunderbird"),
        sender_regex: str = Form(""),
        subject_regex: str = Form(""),
        sender_regex_rule: list[str] = Form(default=[]),
        subject_regex_rule: list[str] = Form(default=[]),
        export_csv: str = Form(""),
    ):
        regex_rules = _form_regex_rules(sender_regex_rule, subject_regex_rule, sender_regex, subject_regex)
        try:
            if source == "imap":
                report = scan_old_promotions(
                    settings,
                    min_age_days=min_age_days,
                    max_mails=max_mails,
                )
            elif source == "parsed_jobs":
                report = scan_parsed_job_mails(
                    settings,
                    min_age_days=min_age_days,
                    max_mails=max_mails,
                )
            elif source == "duplicates":
                report = scan_thunderbird_duplicates(
                    settings,
                    min_age_days=min_age_days,
                    max_mails=max_mails,
                )
            elif source == "regex":
                _save_regex_rules(settings, regex_rules)
                report = scan_thunderbird_regex(
                    settings,
                    sender_regex=sender_regex,
                    subject_regex=subject_regex,
                    regex_rules=regex_rules,
                    min_age_days=min_age_days,
                    max_mails=max_mails,
                )
            else:
                source = "thunderbird"
                report = scan_thunderbird_promotions(
                    settings,
                    min_age_days=min_age_days,
                    max_mails=max_mails,
                    skip_mails=max(0, scan_offset),
                )
        except CleanerError as e:
            return templates.TemplateResponse(
                request,
                "cleaner.html",
                _cleaner_context(
                    request=request,
                    settings=settings,
                    min_age_days=min_age_days,
                    max_mails=max_mails,
                    scan_offset=scan_offset,
                    source=source,
                    sender_regex=sender_regex,
                    subject_regex=subject_regex,
                    regex_rules=regex_rules,
                    error=str(e),
                ),
                status_code=400,
            )

        if export_csv:
            return Response(
                content=_report_to_csv(report),
                media_type="text/csv",
                headers={"Content-Disposition": "attachment; filename=jobmail-cleaner-report.csv"},
            )

        return templates.TemplateResponse(
            request,
            "cleaner.html",
            _cleaner_context(
                request=request,
                settings=settings,
                report=report,
                min_age_days=min_age_days,
                max_mails=max_mails,
                scan_offset=scan_offset,
                source=source,
                sender_regex=sender_regex,
                subject_regex=subject_regex,
                regex_rules=regex_rules,
            ),
        )

    @app.post("/cleaner/scan/start")
    def cleaner_scan_start(
        min_age_days: int = Form(settings.cleaner_min_age_days),
        max_mails: int = Form(settings.cleaner_max_mails),
        scan_offset: int = Form(0),
        source: str = Form("regex"),
        sender_regex: str = Form(""),
        subject_regex: str = Form(""),
        sender_regex_rule: list[str] = Form(default=[]),
        subject_regex_rule: list[str] = Form(default=[]),
    ):
        if source not in {"thunderbird", "regex", "parsed_jobs", "duplicates", "imap"}:
            raise HTTPException(status_code=400, detail="Source de scan inconnue.")

        regex_rules = _form_regex_rules(sender_regex_rule, subject_regex_rule, sender_regex, subject_regex)
        if source == "regex":
            _save_regex_rules(settings, regex_rules)
        job = CleanerScanJob(
            id=uuid.uuid4().hex,
            source=source,
            min_age_days=min_age_days,
            max_mails=max_mails,
            scan_offset=max(0, scan_offset),
            regex_rules=regex_rules,
        )
        with _cleaner_jobs_lock:
            _cleaner_jobs[job.id] = job
        # L4/t5 : un nouveau scan remet la sélection en jeu, la demande confiée à l'extension tombe.
        _clear_thunderbird_cleaner_request()

        def run_job() -> None:
            def progress(report: CleanerReport, mailbox: str) -> None:
                with _cleaner_jobs_lock:
                    job.scanned_count = report.scanned_count
                    job.candidate_count = report.candidate_count
                    job.skipped_too_recent = report.skipped_too_recent
                    job.skipped_safety = report.skipped_safety
                    job.skipped_no_match = report.skipped_no_match
                    job.current_mailbox = mailbox

            def should_cancel() -> bool:
                with _cleaner_jobs_lock:
                    return job.cancel_requested

            try:
                if source == "imap":
                    report = scan_old_promotions(
                        settings,
                        min_age_days=min_age_days,
                        max_mails=max_mails,
                        progress_callback=progress,
                        should_cancel=should_cancel,
                    )
                elif source == "parsed_jobs":
                    report = scan_parsed_job_mails(
                        settings,
                        min_age_days=min_age_days,
                        max_mails=max_mails,
                        progress_callback=progress,
                        should_cancel=should_cancel,
                    )
                elif source == "duplicates":
                    report = scan_thunderbird_duplicates(
                        settings,
                        min_age_days=min_age_days,
                        max_mails=max_mails,
                        progress_callback=progress,
                        should_cancel=should_cancel,
                    )
                elif source == "regex":
                    report = scan_thunderbird_regex(
                        settings,
                        sender_regex=sender_regex,
                        subject_regex=subject_regex,
                        regex_rules=regex_rules,
                        min_age_days=min_age_days,
                        max_mails=max_mails,
                        progress_callback=progress,
                        should_cancel=should_cancel,
                    )
                else:
                    report = scan_thunderbird_promotions(
                        settings,
                        min_age_days=min_age_days,
                        max_mails=max_mails,
                        skip_mails=max(0, scan_offset),
                        progress_callback=progress,
                        should_cancel=should_cancel,
                    )
            except CleanerError as e:
                with _cleaner_jobs_lock:
                    job.status = "error"
                    job.error = str(e)
                    job.finished_at = time.time()
                return
            except Exception as e:
                with _cleaner_jobs_lock:
                    job.status = "error"
                    job.error = f"Erreur inattendue pendant le scan: {e}"
                    job.finished_at = time.time()
                return
            with _cleaner_jobs_lock:
                job.report = report
                job.scanned_count = report.scanned_count
                job.candidate_count = report.candidate_count
                job.skipped_too_recent = report.skipped_too_recent
                job.skipped_safety = report.skipped_safety
                job.skipped_no_match = report.skipped_no_match
                job.current_mailbox = ""
                job.status = "cancelled" if job.cancel_requested else "done"
                job.finished_at = time.time()

        threading.Thread(target=run_job, daemon=True).start()
        return _job_payload(job)

    @app.get("/cleaner/scan/status/{job_id}")
    def cleaner_scan_status(job_id: str):
        with _cleaner_jobs_lock:
            job = _cleaner_jobs.get(job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="Scan introuvable.")
            return _job_payload(job)

    @app.post("/cleaner/scan/cancel/{job_id}")
    def cleaner_scan_cancel(job_id: str):
        with _cleaner_jobs_lock:
            job = _cleaner_jobs.get(job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="Scan introuvable.")
            if job.status != "running":
                return _job_payload(job)
            job.cancel_requested = True
            return _job_payload(job)

    @app.get("/cleaner/scan/result/{job_id}", response_class=HTMLResponse)
    def cleaner_scan_result(request: Request, job_id: str):
        with _cleaner_jobs_lock:
            job = _cleaner_jobs.get(job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="Scan introuvable.")
            if job.status == "error":
                return templates.TemplateResponse(
                    request,
                    "cleaner.html",
                    _cleaner_context(
                        request=request,
                        settings=settings,
                        min_age_days=job.min_age_days,
                        max_mails=job.max_mails,
                        scan_offset=job.scan_offset,
                        source=job.source,
                        regex_rules=job.regex_rules,
                        error=job.error,
                    ),
                    status_code=400,
                )
            if job.status == "cancelled":
                return templates.TemplateResponse(
                    request,
                    "cleaner.html",
                    _cleaner_context(
                        request=request,
                        settings=settings,
                        min_age_days=job.min_age_days,
                        max_mails=job.max_mails,
                        scan_offset=job.scan_offset,
                        source=job.source,
                        regex_rules=job.regex_rules,
                        error="Scan annule. Aucun deplacement n'a ete lance.",
                    ),
                    status_code=400,
                )
            if job.status != "done" or job.report is None:
                raise HTTPException(status_code=409, detail="Scan encore en cours.")
            report = job.report
            regex_rules = list(job.regex_rules)

        return templates.TemplateResponse(
            request,
            "cleaner.html",
            _cleaner_context(
                request=request,
                settings=settings,
                report=report,
                min_age_days=job.min_age_days,
                max_mails=job.max_mails,
                scan_offset=job.scan_offset,
                source=job.source,
                regex_rules=regex_rules,
                regex_job_id=job_id,
            ),
        )

    @app.get("/cleaner/scan/result-json/{job_id}")
    def cleaner_scan_result_json(job_id: str):
        with _cleaner_jobs_lock:
            job = _cleaner_jobs.get(job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="Scan introuvable.")
            if job.status == "error":
                raise HTTPException(status_code=400, detail=job.error)
            if job.status == "cancelled":
                raise HTTPException(status_code=400, detail="Scan annule. Aucun deplacement n'a ete lance.")
            if job.status != "done" or job.report is None:
                raise HTTPException(status_code=409, detail="Scan encore en cours.")
            return {
                "job_id": job.id,
                "source": job.source,
                "min_age_days": job.min_age_days,
                "max_mails": job.max_mails,
                "scan_offset": job.scan_offset,
                "regex_job_id": job.id if job.source == "regex" else "",
                "regex_rules": [
                    {"sender_regex": sender, "subject_regex": subject}
                    for sender, subject in _display_regex_rules(job.regex_rules)
                ],
                "delete_folder": settings.cleaner_delete_folder,
                "report": _report_payload(job.report),
            }

    @app.post("/cleaner/move-to-delete", response_class=HTMLResponse)
    def cleaner_move_to_delete(
        request: Request,
        min_age_days: int = Form(settings.cleaner_min_age_days),
        max_mails: int = Form(settings.cleaner_max_mails),
        selected_uid: list[str] = Form(default=[]),
        confirm_move: str = Form(""),
    ):
        if confirm_move != "yes":
            report = CleanerReport(
                scanned_count=len(selected_uid),
                candidates=[],
            )
            return templates.TemplateResponse(
                request,
                "cleaner.html",
                _cleaner_context(
                    request=request,
                    settings=settings,
                    report=report,
                    min_age_days=min_age_days,
                    max_mails=max_mails,
                    error="Confirmation obligatoire avant tout deplacement.",
                ),
                status_code=400,
            )
        try:
            moved_count, report = move_to_delete(
                settings,
                uids=_requested_move_uids(selected_uid),
                min_age_days=min_age_days,
                max_mails=max_mails,
            )
        except CleanerError as e:
            return templates.TemplateResponse(
                request,
                "cleaner.html",
                _cleaner_context(
                    request=request,
                    settings=settings,
                    min_age_days=min_age_days,
                    max_mails=max_mails,
                    error=str(e),
                ),
                status_code=400,
            )

        return templates.TemplateResponse(
            request,
            "cleaner.html",
            _cleaner_context(
                request=request,
                settings=settings,
                report=report,
                min_age_days=min_age_days,
                max_mails=max_mails,
                moved_count=moved_count,
            ),
        )

    @app.get("/cleaner/move-to-delete")
    def cleaner_move_to_delete_get():
        return RedirectResponse(url="/cleaner", status_code=303)

    @app.get("/cleaner/move-thunderbird-to-trash")
    def cleaner_move_thunderbird_to_trash_get():
        return RedirectResponse(url="/cleaner", status_code=303)

    @app.post("/cleaner/move-thunderbird-to-trash/start")
    def cleaner_move_thunderbird_to_trash_start(
        confirm_move: str = Form(""),
        confirm_thunderbird_closed: str = Form(""),
        source: str = Form("thunderbird"),
        regex_job_id: str = Form(""),
        selected_uid: list[str] = Form(default=[]),
        min_age_days: int = Form(settings.cleaner_min_age_days),
        max_mails: int = Form(settings.cleaner_max_mails),
    ):
        if confirm_move != "yes" or confirm_thunderbird_closed != "yes":
            raise HTTPException(status_code=400, detail="Confirmation obligatoire et Thunderbird doit etre ferme avant l'action.")

        scanned_uids: list[str] | None = None
        scan_report: CleanerReport | None = None
        regex_rules: list[tuple[str, str]] = []
        if source == "regex":
            job_context = _regex_job_move_context(regex_job_id) if regex_job_id else None
            if job_context is None:
                raise HTTPException(
                    status_code=400,
                    detail="Le resultat du scan n'est plus disponible. Relance un scan regex avant de deplacer.",
                )
            scanned_uids, scan_report, regex_rules, min_age_days, max_mails = job_context
        elif source not in {"thunderbird", "parsed_jobs", "duplicates"}:
            raise HTTPException(status_code=400, detail="Source Thunderbird inconnue.")
        try:
            selected_uids = _requested_move_uids(selected_uid, scanned_uids)
        except CleanerError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        move_job = CleanerMoveJob(
            id=uuid.uuid4().hex,
            source=source,
            total_count=len(selected_uids),
            min_age_days=min_age_days,
            max_mails=max_mails,
            regex_rules=regex_rules,
        )
        with _cleaner_move_jobs_lock:
            _cleaner_move_jobs[move_job.id] = move_job

        def run_move() -> None:
            def progress(moved: int) -> None:
                with _cleaner_move_jobs_lock:
                    move_job.moved_count = moved

            try:
                with _cleaner_move_jobs_lock:
                    cancelled = move_job.cancel_requested
                if cancelled:
                    with _cleaner_move_jobs_lock:
                        move_job.status = "cancelled"
                        move_job.finished_at = time.time()
                    return
                if source == "regex":
                    moved_count, report = move_scanned_regex_uids_to_trash(
                        settings,
                        uids=selected_uids,
                        min_age_days=min_age_days,
                        progress_callback=progress,
                    )
                    if scan_report is not None:
                        report.scanned_count = scan_report.scanned_count
                elif source == "parsed_jobs":
                    moved_count, report = move_parsed_jobs_to_trash(
                        settings,
                        uids=selected_uids,
                        min_age_days=min_age_days,
                        max_mails=max_mails,
                        progress_callback=progress,
                    )
                elif source == "duplicates":
                    moved_count, report = move_thunderbird_duplicates_to_trash(
                        settings,
                        uids=selected_uids,
                        min_age_days=min_age_days,
                        progress_callback=progress,
                    )
                else:
                    moved_count, report = move_thunderbird_to_trash(
                        settings,
                        uids=selected_uids,
                        min_age_days=min_age_days,
                        max_mails=max_mails,
                        progress_callback=progress,
                    )
            except CleanerError as e:
                with _cleaner_move_jobs_lock:
                    move_job.status = "error"
                    move_job.error = str(e)
                    move_job.finished_at = time.time()
                return
            except Exception as e:
                with _cleaner_move_jobs_lock:
                    move_job.status = "error"
                    move_job.error = f"Erreur inattendue pendant le deplacement: {e}"
                    move_job.finished_at = time.time()
                return
            with _cleaner_move_jobs_lock:
                move_job.status = "done"
                move_job.moved_count = moved_count
                move_job.report = report
                move_job.finished_at = time.time()

        threading.Thread(target=run_move, daemon=True).start()
        return _move_job_payload(move_job)

    @app.get("/cleaner/move/status/{job_id}")
    def cleaner_move_status(job_id: str):
        with _cleaner_move_jobs_lock:
            job = _cleaner_move_jobs.get(job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="Déplacement introuvable.")
            return _move_job_payload(job)

    @app.post("/cleaner/move/cancel/{job_id}")
    def cleaner_move_cancel(job_id: str):
        with _cleaner_move_jobs_lock:
            job = _cleaner_move_jobs.get(job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="Déplacement introuvable.")
            if job.status != "running":
                return _move_job_payload(job)
            job.cancel_requested = True
            return _move_job_payload(job)

    @app.get("/cleaner/move/status/{job_id}/result", response_class=HTMLResponse)
    def cleaner_move_result(request: Request, job_id: str):
        with _cleaner_move_jobs_lock:
            job = _cleaner_move_jobs.get(job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="Déplacement introuvable.")
            if job.status == "error":
                return templates.TemplateResponse(
                    request,
                    "cleaner.html",
                    _cleaner_context(
                        request=request,
                        settings=settings,
                        min_age_days=job.min_age_days,
                        max_mails=job.max_mails,
                        source=job.source,
                        regex_rules=job.regex_rules,
                        error=job.error,
                    ),
                    status_code=400,
                )
            if job.status == "cancelled":
                return templates.TemplateResponse(
                    request,
                    "cleaner.html",
                    _cleaner_context(
                        request=request,
                        settings=settings,
                        min_age_days=job.min_age_days,
                        max_mails=job.max_mails,
                        source=job.source,
                        regex_rules=job.regex_rules,
                        error="Deplacement annule avant modification Thunderbird.",
                    ),
                    status_code=400,
                )
            if job.status != "done" or job.report is None:
                raise HTTPException(status_code=409, detail="Deplacement encore en cours.")
            report = job.report
            regex_rules = list(job.regex_rules)

        return templates.TemplateResponse(
            request,
            "cleaner.html",
            _cleaner_context(
                request=request,
                settings=settings,
                report=report,
                min_age_days=job.min_age_days,
                max_mails=job.max_mails,
                source=job.source,
                regex_rules=regex_rules,
                moved_count=job.moved_count,
                moved_destination="corbeille Thunderbird",
            ),
        )

    @app.get("/cleaner/move/status/{job_id}/result-json")
    def cleaner_move_result_json(job_id: str):
        with _cleaner_move_jobs_lock:
            job = _cleaner_move_jobs.get(job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="Déplacement introuvable.")
            if job.status == "error":
                raise HTTPException(status_code=400, detail=job.error)
            if job.status == "cancelled":
                raise HTTPException(status_code=400, detail="Deplacement annule avant modification Thunderbird.")
            if job.status != "done" or job.report is None:
                raise HTTPException(status_code=409, detail="Deplacement encore en cours.")
            return {
                "moved_count": job.moved_count,
                "moved_destination": "corbeille Thunderbird",
                "source": job.source,
                "min_age_days": job.min_age_days,
                "max_mails": job.max_mails,
                "regex_rules": [
                    {"sender_regex": sender, "subject_regex": subject}
                    for sender, subject in _display_regex_rules(job.regex_rules)
                ],
                "report": _report_payload(job.report),
            }

    @app.post("/cleaner/move-thunderbird-to-trash", response_class=HTMLResponse)
    def cleaner_move_thunderbird_to_trash(
        request: Request,
        min_age_days: int = Form(settings.cleaner_min_age_days),
        max_mails: int = Form(settings.cleaner_max_mails),
        selected_uid: list[str] = Form(default=[]),
        confirm_move: str = Form(""),
        confirm_thunderbird_closed: str = Form(""),
        source: str = Form("thunderbird"),
        sender_regex: str = Form(""),
        subject_regex: str = Form(""),
        sender_regex_rule: list[str] = Form(default=[]),
        subject_regex_rule: list[str] = Form(default=[]),
        regex_job_id: str = Form(""),
    ):
        regex_rules = _form_regex_rules(sender_regex_rule, subject_regex_rule, sender_regex, subject_regex)
        if confirm_move != "yes" or confirm_thunderbird_closed != "yes":
            return templates.TemplateResponse(
                request,
                "cleaner.html",
                _cleaner_context(
                    request=request,
                    settings=settings,
                    min_age_days=min_age_days,
                    max_mails=max_mails,
                    source=source,
                    sender_regex=sender_regex,
                    subject_regex=subject_regex,
                    regex_rules=regex_rules,
                    error="Confirmation obligatoire et Thunderbird doit etre ferme avant l'action.",
                ),
                status_code=400,
            )
        try:
            if source == "parsed_jobs":
                moved_count, report = move_parsed_jobs_to_trash(
                    settings,
                    uids=_requested_move_uids(selected_uid),
                    min_age_days=min_age_days,
                    max_mails=max_mails,
                )
            elif source == "duplicates":
                moved_count, report = move_thunderbird_duplicates_to_trash(
                    settings,
                    uids=_requested_move_uids(selected_uid),
                    min_age_days=min_age_days,
                )
            elif source == "regex":
                _save_regex_rules(settings, regex_rules)
                job_context = _regex_job_move_context(regex_job_id) if regex_job_id else None
                if job_context is None:
                    raise CleanerError(
                        "Le resultat du scan n'est plus disponible. Relance un scan regex avant de deplacer."
                    )
                scanned_uids, scan_report, regex_rules, min_age_days, max_mails = job_context
                moved_count, report = move_scanned_regex_uids_to_trash(
                    settings,
                    uids=_requested_move_uids(selected_uid, scanned_uids),
                    min_age_days=min_age_days,
                )
                report.scanned_count = scan_report.scanned_count
            else:
                moved_count, report = move_thunderbird_to_trash(
                    settings,
                    uids=_requested_move_uids(selected_uid),
                    min_age_days=min_age_days,
                    max_mails=max_mails,
                )
        except CleanerError as e:
            return templates.TemplateResponse(
                request,
                "cleaner.html",
                _cleaner_context(
                    request=request,
                    settings=settings,
                    min_age_days=min_age_days,
                    max_mails=max_mails,
                    source=source,
                    sender_regex=sender_regex,
                    subject_regex=subject_regex,
                    regex_rules=regex_rules,
                    regex_job_id=regex_job_id,
                    error=str(e),
                ),
                status_code=400,
            )

        return templates.TemplateResponse(
            request,
            "cleaner.html",
            _cleaner_context(
                request=request,
                settings=settings,
                report=report,
                min_age_days=min_age_days,
                max_mails=max_mails,
                source=source,
                sender_regex=sender_regex,
                subject_regex=subject_regex,
                regex_rules=regex_rules,
                regex_job_id=regex_job_id,
                moved_count=moved_count,
            ),
        )

    def _offer_not_found(request: Request) -> HTMLResponse:
        # L3/t1 : une page en français dans le gabarit, avec un chemin de retour, plutôt que le
        # JSON brut {"detail": "Offer not found"} (Nielsen 9).
        return templates.TemplateResponse(
            request,
            "not_found.html",
            {"provider": settings.llm_provider, "imap_enabled": settings.imap_enabled},
            status_code=404,
        )

    @app.get("/offers/{offer_id}", response_class=HTMLResponse)
    def offer_detail(request: Request, offer_id: int):
        with connect(settings.db_path) as conn:
            offer = get_offer(conn, offer_id, with_body=True)
        if offer is None:
            return _offer_not_found(request)
        return templates.TemplateResponse(
            request,
            "offer.html",
            {
                "offer": offer,
                "recruiter_email": _extract_email(offer.extraction.recruiter or offer.sender),
                "offer_links": extract_offer_links(
                    offer.body_text,
                    offer.body_html,
                    preferred_terms=build_preferred_offer_terms(
                        offer.extraction.title,
                        offer.extraction.company,
                        offer.subject,
                    ),
                    preferred_url=offer.extraction.offer_url,
                ),
                "all_statuses": [s.value for s in OfferStatus],
                "provider": settings.llm_provider,
                "imap_enabled": settings.imap_enabled,
            },
        )

    @app.post("/offers/{offer_id}/status")
    def set_status(
        request: Request,
        offer_id: int,
        status: str = Form(...),
        return_to: str = Form(""),
    ):
        try:
            new_status = OfferStatus(status)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        with connect(settings.db_path) as conn:
            if get_offer(conn, offer_id) is None:
                return _offer_not_found(request)
            update_status(conn, offer_id, new_status)
        # If invoked from the dashboard inline buttons, preserve the active
        # filter set by sending the user back to the same URL.
        target = return_to if return_to.startswith("/") else f"/offers/{offer_id}"
        return RedirectResponse(url=target, status_code=303)

    @app.post("/refresh")
    def refresh():
        _start_refresh_job(settings)
        return RedirectResponse(url="/?refreshing=1", status_code=303)

    @app.post("/refresh/start")
    def refresh_start():
        job = _start_refresh_job(settings)
        return JSONResponse(_refresh_payload(job))

    @app.get("/refresh/status")
    def refresh_status():
        return JSONResponse(_refresh_payload(_refresh_job))

    return app


app = create_app()
