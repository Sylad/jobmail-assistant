"""Tables du tri perso, à part de celles des offres d'emploi.

- `perso_mbox_state` : curseur propre au tri perso (critère 1), indépendant de celui du
  `fetch` des offres ; un tri ne fait pas sauter de mails à l'autre.
- `perso_seen` : empreinte (SHA-256) de chaque mail déjà classé, pour qu'une relance —
  même après un compactage Thunderbird qui remet le curseur à zéro — ne crée aucun doublon
  et ne repasse pas le mail au modèle. Seule l'empreinte est gardée, pas l'identifiant.
- `perso_items` : seulement les champs extraits et nettoyés, jamais le corps ni le sujet
  d'un mail.
- `perso_runs` : chaque tri (début, fin, nombres, erreur), pour que la page dise ce qui a
  été fait et qu'un échec se voie.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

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

CREATE TABLE IF NOT EXISTS perso_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mail_key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('rdv', 'releve')),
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
);

CREATE TABLE IF NOT EXISTS perso_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    classifier TEXT NOT NULL DEFAULT '',
    read_count INTEGER NOT NULL DEFAULT 0,
    classified_count INTEGER NOT NULL DEFAULT 0,
    rdv_count INTEGER NOT NULL DEFAULT 0,
    releve_count INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT ''
);
"""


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


def start_run(conn: sqlite3.Connection, *, started_at: str, classifier: str) -> int:
    cur = conn.execute(
        "INSERT INTO perso_runs (started_at, classifier) VALUES (?, ?)", (started_at, classifier)
    )
    return int(cur.lastrowid)


def finish_run(conn: sqlite3.Connection, run_id: int, finished_at: str, counts: dict) -> None:
    """`counts` : read, classified, rdv, releve (entiers) et error (texte, vide si tout va bien)."""
    conn.execute(
        """
        UPDATE perso_runs SET finished_at = ?, read_count = ?, classified_count = ?,
            rdv_count = ?, releve_count = ?, error = ?
        WHERE id = ?
        """,
        (finished_at, counts.get("read", 0), counts.get("classified", 0), counts.get("rdv", 0),
         counts.get("releve", 0), counts.get("error", ""), run_id),
    )


def last_run(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute("SELECT * FROM perso_runs ORDER BY id DESC LIMIT 1").fetchone()
    return None if row is None else dict(row)
