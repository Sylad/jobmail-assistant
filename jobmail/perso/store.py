"""Tables du tri perso, à part de celles des offres d'emploi.

- `perso_mbox_state` : curseur propre au tri perso (critère 1), indépendant de celui du
  `fetch` des offres ; un tri ne fait pas sauter de mails à l'autre.
- `perso_seen` : empreinte (SHA-256) de chaque mail déjà classé, pour qu'une relance —
  même après un compactage Thunderbird qui remet le curseur à zéro — ne crée aucun doublon
  et ne repasse pas le mail au modèle. Seule l'empreinte est gardée, pas l'identifiant.
- `perso_items` : seulement les champs extraits et nettoyés, jamais le corps ni le sujet
  d'un mail. Pour un virement (kind « virement », argent reçu) : `rdv_date` est la date du
  virement, `objet` vaut « reçu » ou « annoncé », jamais de montant. Pour une échéance ou un
  prélèvement d'un organisme de crédit (kind « echeance », L26) : `rdv_date` est sa date.
- `perso_runs` : chaque tri (début, fin, nombres, erreur), pour que la page dise ce qui a
  été fait et qu'un échec se voie.
- `perso_failures` : mails que le modèle n'a pas su lire (réponse illisible, délai dépassé),
  avec le nombre d'essais ; au bout de `MAX_ATTEMPTS`, le mail est sauté (marqué vu) et la
  page le signale par sa date et son expéditeur nettoyé, sans rien d'autre du mail.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

# Organismes de crédit : leurs avis d'échéance ou de prélèvement ne sont jamais des virements
# (L26). Une seule liste, celle du classement, sert aussi à la migration.
from .sanitize import CREDITORS

_ITEMS_COLUMNS = """
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mail_key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('rdv', 'releve', 'virement', 'echeance')),
    mail_date TEXT NOT NULL,
    organisme TEXT NOT NULL DEFAULT '',
    objet TEXT NOT NULL DEFAULT '',
    rdv_date TEXT NOT NULL DEFAULT '',
    rdv_time TEXT NOT NULL DEFAULT '',
    lieu TEXT NOT NULL DEFAULT '',
    sante INTEGER NOT NULL DEFAULT 0,
    traite INTEGER NOT NULL DEFAULT 0,
    traite_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS perso_mbox_state (
    path TEXT PRIMARY KEY,
    last_offset INTEGER NOT NULL DEFAULT 0,
    last_size INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS perso_seen (
    mail_key TEXT PRIMARY KEY,
    seen_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS perso_items (""" + _ITEMS_COLUMNS + """);

CREATE TABLE IF NOT EXISTS perso_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    classifier TEXT NOT NULL DEFAULT '',
    read_count INTEGER NOT NULL DEFAULT 0,
    classified_count INTEGER NOT NULL DEFAULT 0,
    rdv_count INTEGER NOT NULL DEFAULT 0,
    releve_count INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    error_kind TEXT NOT NULL DEFAULT '',
    error_detail TEXT NOT NULL DEFAULT '',
    virement_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    skipped_count INTEGER NOT NULL DEFAULT 0,
    bytes_total INTEGER NOT NULL DEFAULT 0,
    bytes_done INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT,
    echeance_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS perso_failures (
    mail_key TEXT PRIMARY KEY,
    attempts INTEGER NOT NULL DEFAULT 0,
    mail_date TEXT NOT NULL DEFAULT '',
    expediteur TEXT NOT NULL DEFAULT '',
    skipped_at TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

# Essais du modèle sur un même mail avant de le sauter (un par tri).
MAX_ATTEMPTS = 3

_RUN_COLUMNS = {
    "error_kind": "TEXT NOT NULL DEFAULT ''",
    "error_detail": "TEXT NOT NULL DEFAULT ''",
    "virement_count": "INTEGER NOT NULL DEFAULT 0",
    "failed_count": "INTEGER NOT NULL DEFAULT 0",
    "skipped_count": "INTEGER NOT NULL DEFAULT 0",
    "bytes_total": "INTEGER NOT NULL DEFAULT 0",
    "bytes_done": "INTEGER NOT NULL DEFAULT 0",
    "updated_at": "TEXT",
    "echeance_count": "INTEGER NOT NULL DEFAULT 0",
}



@dataclass(slots=True)
class PersoItem:
    id: int
    kind: str
    mail_date: str
    organisme: str
    objet: str
    rdv_date: str
    rdv_time: str
    lieu: str
    sante: bool
    traite: bool


def init_perso_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    _migrate(conn)


def _migrate(conn: sqlite3.Connection) -> None:
    """Bases créées avant les virements et les mails sautés (L25, 01-12), puis avant les
    échéances et la progression d'un tri (L26, 02-12)."""
    (items_sql,) = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'perso_items'"
    ).fetchone()
    if "'echeance'" not in items_sql:
        # SQLite ne modifie pas un CHECK : table recréée, lignes recopiées telles quelles.
        conn.executescript(
            "ALTER TABLE perso_items RENAME TO perso_items_old;"
            f"CREATE TABLE perso_items ({_ITEMS_COLUMNS});"
            "INSERT INTO perso_items SELECT * FROM perso_items_old;"
            "DROP TABLE perso_items_old;"
        )
    have = {row[1] for row in conn.execute("PRAGMA table_info(perso_runs)")}
    for name, decl in _RUN_COLUMNS.items():
        if name not in have:
            conn.execute(f"ALTER TABLE perso_runs ADD COLUMN {name} {decl}")
    # Un « virement » d'un organisme de crédit, gardé par un tri d'avant L26, est une échéance.
    creditors = sorted(CREDITORS)
    marks = ", ".join("?" for _ in creditors)
    conn.execute(
        f"UPDATE perso_items SET kind = 'echeance', objet = '' "
        f"WHERE kind = 'virement' AND organisme IN ({marks})",
        creditors,
    )
    _recount_deadlines(conn)


def _utc(iso: str) -> str:
    """Heure ISO d'un tri (avec fuseau) au format de `created_at` (UTC, SQLite)."""
    moment = datetime.fromisoformat(iso)
    if moment.tzinfo is None:
        moment = moment.astimezone()
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _recount_deadlines(conn: sqlite3.Connection) -> None:
    """Bilan d'un tri d'avant L26 (revue UX m2) : il comptait en virements les avis des
    organismes de crédit, devenus des échéances. Ses échéances sont les lignes de type
    « echeance » enregistrées pendant le tri ; elles quittent le compte des virements.

    Un tri d'après L26 compte lui-même ses échéances : seul un tri fini sans aucune échéance
    comptée est repris, et une fois repris il en a, donc la réparation ne joue qu'une fois."""
    runs = conn.execute(
        "SELECT id, started_at, finished_at FROM perso_runs "
        "WHERE finished_at IS NOT NULL AND echeance_count = 0 AND virement_count > 0"
    ).fetchall()
    for run_id, started_at, finished_at in runs:
        try:
            window = (_utc(started_at), _utc(finished_at))
        except ValueError:
            continue
        (count,) = conn.execute(
            "SELECT COUNT(*) FROM perso_items WHERE kind = 'echeance' AND created_at BETWEEN ? AND ?",
            window,
        ).fetchone()
        if count:
            conn.execute(
                "UPDATE perso_runs SET echeance_count = ?, virement_count = MAX(0, virement_count - ?) "
                "WHERE id = ?",
                (count, count, run_id),
            )


def get_cursor(conn: sqlite3.Connection, path: str) -> dict | None:
    row = conn.execute(
        "SELECT last_offset, last_size FROM perso_mbox_state WHERE path = ?", (path,)
    ).fetchone()
    return None if row is None else {"last_offset": row[0], "last_size": row[1]}


def set_cursor(conn: sqlite3.Connection, path: str, *, last_offset: int, last_size: int) -> None:
    conn.execute(
        """
        INSERT INTO perso_mbox_state (path, last_offset, last_size, updated_at)
        VALUES (?, ?, ?, datetime('now'))
        ON CONFLICT(path) DO UPDATE SET
            last_offset = excluded.last_offset,
            last_size = excluded.last_size,
            updated_at = excluded.updated_at
        """,
        (path, last_offset, last_size),
    )


def is_seen(conn: sqlite3.Connection, mail_key: str) -> bool:
    return conn.execute("SELECT 1 FROM perso_seen WHERE mail_key = ?", (mail_key,)).fetchone() is not None


def mark_seen(conn: sqlite3.Connection, mail_key: str) -> None:
    conn.execute("INSERT OR IGNORE INTO perso_seen (mail_key) VALUES (?)", (mail_key,))


ITEM_FIELDS = ("kind", "mail_date", "organisme", "objet", "rdv_date", "rdv_time", "lieu", "sante")


def insert_item(conn: sqlite3.Connection, mail_key: str, item: dict) -> bool:
    """`item` : champs de ITEM_FIELDS (kind et mail_date obligatoires)."""
    values = {"organisme": "", "objet": "", "rdv_date": "", "rdv_time": "", "lieu": "", "sante": False, **item}
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO perso_items
            (mail_key, kind, mail_date, organisme, objet, rdv_date, rdv_time, lieu, sante)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (mail_key, *(values[f] for f in ITEM_FIELDS[:-1]), int(values["sante"])),
    )
    return cur.rowcount == 1


def _row(row: sqlite3.Row) -> PersoItem:
    return PersoItem(
        id=row["id"], kind=row["kind"], mail_date=row["mail_date"], organisme=row["organisme"],
        objet=row["objet"], rdv_date=row["rdv_date"], rdv_time=row["rdv_time"], lieu=row["lieu"],
        sante=bool(row["sante"]), traite=bool(row["traite"]),
    )


def list_items(conn: sqlite3.Connection) -> list[PersoItem]:
    rows = conn.execute(
        "SELECT * FROM perso_items ORDER BY kind, rdv_date = '', rdv_date, rdv_time, mail_date DESC, id"
    ).fetchall()
    return [_row(r) for r in rows]


def get_item(conn: sqlite3.Connection, item_id: int) -> PersoItem | None:
    row = conn.execute("SELECT * FROM perso_items WHERE id = ?", (item_id,)).fetchone()
    return None if row is None else _row(row)


def set_traite(conn: sqlite3.Connection, item_id: int, traite: bool) -> bool:
    cur = conn.execute(
        "UPDATE perso_items SET traite = ?, traite_at = CASE WHEN ? THEN datetime('now') END WHERE id = ?",
        (int(traite), int(traite), item_id),
    )
    return cur.rowcount == 1


def record_failure(conn: sqlite3.Connection, mail_key: str, *, mail_date: str, expediteur: str) -> int:
    """Un essai raté de plus pour ce mail ; rend le nombre d'essais ratés."""
    conn.execute(
        """
        INSERT INTO perso_failures (mail_key, attempts, mail_date, expediteur) VALUES (?, 1, ?, ?)
        ON CONFLICT(mail_key) DO UPDATE SET attempts = attempts + 1, updated_at = datetime('now')
        """,
        (mail_key, mail_date, expediteur),
    )
    return int(conn.execute(
        "SELECT attempts FROM perso_failures WHERE mail_key = ?", (mail_key,)
    ).fetchone()[0])


def mark_skipped(conn: sqlite3.Connection, mail_key: str) -> None:
    conn.execute(
        "UPDATE perso_failures SET skipped_at = datetime('now') WHERE mail_key = ?", (mail_key,)
    )
    mark_seen(conn, mail_key)


def clear_failure(conn: sqlite3.Connection, mail_key: str) -> None:
    conn.execute("DELETE FROM perso_failures WHERE mail_key = ? AND skipped_at IS NULL", (mail_key,))


def skipped_mails(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT mail_date, expediteur, attempts FROM perso_failures "
        "WHERE skipped_at IS NOT NULL ORDER BY mail_date DESC"
    ).fetchall()
    return [{"mail_date": r[0], "expediteur": r[1], "attempts": r[2]} for r in rows]


def start_run(conn: sqlite3.Connection, *, started_at: str, classifier: str) -> int:
    cur = conn.execute(
        "INSERT INTO perso_runs (started_at, classifier, updated_at) VALUES (?, ?, ?)",
        (started_at, classifier, started_at),
    )
    return int(cur.lastrowid)


def finish_run(conn: sqlite3.Connection, run_id: int, finished_at: str, counts: dict) -> None:
    """`counts` : read, classified, rdv, releve, virement, echeance, failed, skipped (entiers) ; error
    (phrase française finie par un point, vide si tout va bien), error_kind (« ollama »,
    « boites » ou vide) et error_detail (texte technique, affiché en petit)."""
    conn.execute(
        """
        UPDATE perso_runs SET finished_at = ?, read_count = ?, classified_count = ?,
            rdv_count = ?, releve_count = ?, virement_count = ?, failed_count = ?,
            skipped_count = ?, echeance_count = ?, error = ?, error_kind = ?, error_detail = ?
        WHERE id = ?
        """,
        (finished_at, counts.get("read", 0), counts.get("classified", 0), counts.get("rdv", 0),
         counts.get("releve", 0), counts.get("virement", 0), counts.get("failed", 0),
         counts.get("skipped", 0), counts.get("echeance", 0), counts.get("error", ""), counts.get("error_kind", ""),
         counts.get("error_detail", ""), run_id),
    )


def update_progress(conn: sqlite3.Connection, run_id: int, progress: dict) -> None:
    """Progression d'un tri en cours, pour que la page dise « Tri en cours » (L26).

    `progress` : updated_at (heure ISO), bytes_total et bytes_done (octets des boîtes à lire
    et déjà lus), et les nombres du moment (mêmes clés que `finish_run`)."""
    conn.execute(
        """
        UPDATE perso_runs SET updated_at = ?, bytes_total = ?, bytes_done = ?, read_count = ?,
            classified_count = ?, rdv_count = ?, releve_count = ?, virement_count = ?,
            echeance_count = ?
        WHERE id = ? AND finished_at IS NULL
        """,
        (progress.get("updated_at"), progress.get("bytes_total", 0), progress.get("bytes_done", 0),
         *(progress.get(k, 0) for k in ("read", "classified", "rdv", "releve", "virement", "echeance")),
         run_id),
    )


def last_run(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute("SELECT * FROM perso_runs ORDER BY id DESC LIMIT 1").fetchone()
    return None if row is None else dict(row)
