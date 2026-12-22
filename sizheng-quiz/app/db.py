"""SQLite storage layer: connections, schema, question bank import."""

from __future__ import annotations

import importlib.resources
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

SCHEMA_VERSION = 3
BUSY_TIMEOUT_MS = 5000

# ---- question banks --------------------------------------------------------

BANK_SIZHENG = "sizheng"
BANK_HISTORY = "history"
DEFAULT_BANK = BANK_SIZHENG

# code -> (显示名, 包内资源路径, 排序)
BANK_DEFS = {
    BANK_SIZHENG: {
        "title": "思想道德与法治",
        "resource": "data/questions.json",
        "order": 0,
    },
    BANK_HISTORY: {
        "title": "中国近现代史纲要",
        "resource": "data/questions_history.json",
        "order": 1,
    },
}

BANK_CODES = tuple(sorted(BANK_DEFS, key=lambda c: BANK_DEFS[c]["order"]))


def is_valid_bank(code) -> bool:
    return isinstance(code, str) and code in BANK_DEFS


def normalize_bank(raw) -> str:
    """Return a valid bank code; unknown/missing values fall back to the default."""
    return raw if is_valid_bank(raw) else DEFAULT_BANK


ANSWER_RECORDS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS answer_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    qid TEXT NOT NULL REFERENCES questions(id),
    mode TEXT NOT NULL CHECK (mode IN ('sequential', 'review', 'exam')),
    selected TEXT NOT NULL,
    is_correct INTEGER NOT NULL CHECK (is_correct IN (0, 1)),
    answered_at INTEGER NOT NULL,
    attempt_id TEXT UNIQUE
);
"""

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    applied_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS auth (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    kdf TEXT NOT NULL,
    params_json TEXT NOT NULL,
    salt BLOB NOT NULL,
    dk BLOB NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    created_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    ip TEXT,
    user_agent TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);

CREATE TABLE IF NOT EXISTS login_failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ip TEXT NOT NULL,
    attempted_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_login_failures_ip ON login_failures(ip, attempted_at);
CREATE INDEX IF NOT EXISTS idx_login_failures_ts ON login_failures(attempted_at);

CREATE TABLE IF NOT EXISTS questions (
    id TEXT PRIMARY KEY,
    bank TEXT NOT NULL DEFAULT 'sizheng',
    type TEXT NOT NULL CHECK (type IN ('single', 'multi')),
    chapter_code TEXT NOT NULL,
    chapter_title TEXT NOT NULL,
    chapter_order INTEGER NOT NULL,
    section_order INTEGER NOT NULL,
    number INTEGER NOT NULL,
    global_order INTEGER NOT NULL,
    stem TEXT NOT NULL,
    options_json TEXT NOT NULL,
    answer_keys TEXT NOT NULL,
    source_ref TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    imported_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS answer_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    qid TEXT NOT NULL REFERENCES questions(id),
    mode TEXT NOT NULL CHECK (mode IN ('sequential', 'review', 'exam')),
    selected TEXT NOT NULL,
    is_correct INTEGER NOT NULL CHECK (is_correct IN (0, 1)),
    answered_at INTEGER NOT NULL,
    attempt_id TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_answer_records_qid ON answer_records(qid);

CREATE TABLE IF NOT EXISTS question_stats (
    qid TEXT PRIMARY KEY REFERENCES questions(id),
    attempts INTEGER NOT NULL DEFAULT 0,
    correct_count INTEGER NOT NULL DEFAULT 0,
    wrong_count INTEGER NOT NULL DEFAULT 0,
    last_correct INTEGER,
    last_selected TEXT,
    last_answered_at INTEGER
);

CREATE TABLE IF NOT EXISTS exams (
    id TEXT PRIMARY KEY,
    bank TEXT NOT NULL DEFAULT 'sizheng',
    title TEXT NOT NULL,
    chapter_codes TEXT NOT NULL,
    duration_sec INTEGER NOT NULL,
    question_count INTEGER NOT NULL,
    single_ratio INTEGER NOT NULL,
    multi_ratio INTEGER NOT NULL,
    single_count INTEGER NOT NULL,
    multi_count INTEGER NOT NULL,
    score_scale INTEGER NOT NULL DEFAULT 100,
    status TEXT NOT NULL CHECK (status IN ('in_progress', 'submitted', 'abandoned')),
    started_at INTEGER NOT NULL,
    deadline_at INTEGER NOT NULL,
    submitted_at INTEGER,
    submit_reason TEXT,
    score REAL,
    correct_count INTEGER NOT NULL DEFAULT 0,
    wrong_count INTEGER NOT NULL DEFAULT 0,
    unanswered_count INTEGER NOT NULL DEFAULT 0,
    answered_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS exam_questions (
    exam_id TEXT NOT NULL REFERENCES exams(id) ON DELETE CASCADE,
    qid TEXT NOT NULL REFERENCES questions(id),
    position INTEGER NOT NULL,
    PRIMARY KEY (exam_id, qid),
    UNIQUE (exam_id, position)
);
CREATE TABLE IF NOT EXISTS exam_answers (
    exam_id TEXT NOT NULL REFERENCES exams(id) ON DELETE CASCADE,
    qid TEXT NOT NULL REFERENCES questions(id),
    selected TEXT NOT NULL,
    answered_at INTEGER NOT NULL,
    is_correct INTEGER,
    PRIMARY KEY (exam_id, qid)
);
CREATE TABLE IF NOT EXISTS wrong_items (
    qid TEXT PRIMARY KEY REFERENCES questions(id),
    practice_wrong INTEGER NOT NULL DEFAULT 0,
    exam_wrong INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'mastered')),
    added_at INTEGER NOT NULL,
    last_wrong_at INTEGER NOT NULL,
    last_wrong_selected TEXT,
    wrong_count INTEGER NOT NULL DEFAULT 0,
    practice_wrong_count INTEGER NOT NULL DEFAULT 0,
    exam_wrong_count INTEGER NOT NULL DEFAULT 0,
    correct_streak INTEGER NOT NULL DEFAULT 0,
    review_count INTEGER NOT NULL DEFAULT 0,
    lapse_count INTEGER NOT NULL DEFAULT 0,
    mastery_stage INTEGER NOT NULL DEFAULT 0,
    last_review_at INTEGER,
    due_at INTEGER,
    mastered_at INTEGER,
    mastered_by TEXT,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS redo_rounds (
    id TEXT PRIMARY KEY,
    bank TEXT NOT NULL DEFAULT 'sizheng',
    created_at INTEGER NOT NULL,
    scope TEXT NOT NULL,
    limit_count INTEGER NOT NULL,
    qids_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS redo_round_answers (
    round_id TEXT NOT NULL REFERENCES redo_rounds(id) ON DELETE CASCADE,
    qid TEXT NOT NULL,
    answered_at INTEGER NOT NULL,
    PRIMARY KEY (round_id, qid)
);

CREATE TABLE IF NOT EXISTS progress (
    bank TEXT PRIMARY KEY,
    last_qid TEXT REFERENCES questions(id),
    last_mode TEXT NOT NULL DEFAULT 'sequential',
    updated_at INTEGER
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    kind TEXT NOT NULL,
    qid TEXT,
    mode TEXT
);
"""


APP_DIR_NAME = "sizheng-quiz-v3"


def default_data_dir() -> Path:
    """Return the default user data directory.

    XDG_DATA_HOME wins on every platform. Otherwise Windows uses
    %LOCALAPPDATA%\\sizheng-quiz-v3 and other platforms use
    $HOME/.local/share/sizheng-quiz-v3. The ``-v3`` suffix keeps this build's
    data separate from the legacy single-bank app (``sizheng-quiz``).
    """
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg).expanduser() / APP_DIR_NAME
    if os.name == "nt" or sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            base = Path(local).expanduser()
        else:
            base = Path.home() / "AppData" / "Local"
        return base / APP_DIR_NAME
    return Path.home() / ".local" / "share" / APP_DIR_NAME


def ensure_data_dir(data_dir: Path) -> Path:
    """Create the user data directory with 0700 permissions."""
    data_dir = Path(data_dir).expanduser()
    data_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    try:
        os.chmod(data_dir, 0o700)
    except OSError:
        pass
    return data_dir


def connect(db_path) -> sqlite3.Connection:
    """Open a fresh connection with the required PRAGMAs.

    isolation_level=None puts sqlite3 in autocommit mode so callers can issue
    explicit BEGIN IMMEDIATE / COMMIT / ROLLBACK transactions.
    """
    conn = sqlite3.connect(str(db_path), timeout=BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = %d" % BUSY_TIMEOUT_MS)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def get_setting(conn: sqlite3.Connection, key: str):
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row is not None else None


def set_setting(conn: sqlite3.Connection, key: str, value) -> None:
    conn.execute(
        "INSERT INTO settings(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, None if value is None else str(value)),
    )


def _questions_resource_bytes(bank: str = DEFAULT_BANK) -> bytes:
    resource = BANK_DEFS[normalize_bank(bank)]["resource"]
    parts = resource.split("/")
    return importlib.resources.files("app").joinpath(*parts).read_bytes()


def load_questions_data(override_path=None, bank: str = DEFAULT_BANK) -> dict:
    """Load a bank JSON from override / SZ_QUIZ_QUESTIONS_JSON / package data.

    The override path and the SZ_QUIZ_QUESTIONS_JSON environment variable only
    apply to the default bank so existing test fixtures keep working; every
    other bank is always read from its own packaged resource.
    """
    bank = normalize_bank(bank)
    path = None
    if bank == DEFAULT_BANK:
        path = override_path
        if path is None:
            path = os.environ.get("SZ_QUIZ_QUESTIONS_JSON") or None
    if path:
        raw = Path(path).expanduser().read_bytes()
    else:
        raw = _questions_resource_bytes(bank)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("questions"), list):
        raise ValueError("questions.json: top-level object with 'questions' list expected")
    return data


def _normalize_question(q: dict, bank: str = DEFAULT_BANK) -> dict:
    if not isinstance(q, dict):
        raise ValueError("questions.json: question entry must be an object")
    qid = q.get("id")
    if not isinstance(qid, str) or not qid:
        raise ValueError("questions.json: question missing id")
    qtype = q.get("type")
    if qtype not in ("single", "multi"):
        raise ValueError("questions.json: invalid type for %s" % qid)
    options = q.get("options")
    if not isinstance(options, list) or not options:
        raise ValueError("questions.json: invalid options for %s" % qid)
    clean_options = []
    for opt in options:
        if not isinstance(opt, dict) or not isinstance(opt.get("key"), str) or not isinstance(opt.get("text"), str):
            raise ValueError("questions.json: invalid option for %s" % qid)
        clean_options.append({"key": opt["key"], "text": opt["text"]})
    answer_keys = q.get("answer_keys")
    if not isinstance(answer_keys, list) or not answer_keys:
        raise ValueError("questions.json: invalid answer_keys for %s" % qid)
    keys = sorted({str(k).upper() for k in answer_keys})
    return {
        "id": qid,
        "bank": bank,
        "type": qtype,
        "chapter_code": str(q.get("chapter_code", "")),
        "chapter_title": str(q.get("chapter_title", "")),
        "chapter_order": int(q.get("chapter_order", 0)),
        "section_order": int(q.get("section_order", 0)),
        "number": int(q.get("number", 0)),
        "global_order": int(q.get("global_order", 0)),
        "stem": str(q.get("stem", "")),
        "options_json": json.dumps(clean_options, ensure_ascii=False, separators=(",", ":")),
        "answer_keys": "".join(keys),
        "source_ref": q.get("source_ref"),
    }


def bank_setting_key(key: str, bank: str) -> str:
    """Return the settings key used to store ``key`` for ``bank``."""
    return "%s:%s" % (key, normalize_bank(bank))


def get_bank_setting(conn: sqlite3.Connection, key: str, bank: str = DEFAULT_BANK):
    """Read a per-bank setting, falling back to the legacy un-suffixed key."""
    bank = normalize_bank(bank)
    value = get_setting(conn, bank_setting_key(key, bank))
    if value is None and bank == DEFAULT_BANK:
        value = get_setting(conn, key)
    return value


def import_questions(conn: sqlite3.Connection, data: dict, bank: str = DEFAULT_BANK,
                     now: int | None = None) -> dict:
    """Import/refresh one question bank in a single BEGIN IMMEDIATE transaction.

    Questions are upserted by id; questions of *this* bank absent from the JSON
    are kept but marked active=0 so historical records stay valid. Other banks
    are never touched.
    """
    if now is None:
        now = int(time.time())
    bank = normalize_bank(bank)
    questions = [_normalize_question(q, bank) for q in data["questions"]]
    bank_version = str(data.get("bank_version") or "")

    conn.execute("BEGIN IMMEDIATE")
    try:
        old_version = get_bank_setting(conn, "bank_version", bank)
        ids = [q["id"] for q in questions]
        # Guard against id collisions across banks (questions.id is a global PK).
        if ids:
            placeholders = ",".join("?" * len(ids))
            clash = conn.execute(
                "SELECT id, bank FROM questions WHERE bank <> ? AND id IN (%s) LIMIT 1"
                % placeholders,
                [bank] + ids,
            ).fetchone()
            if clash is not None:
                raise ValueError(
                    "question id %s already belongs to bank %s" % (clash["id"], clash["bank"])
                )
        conn.execute("UPDATE questions SET active = 0 WHERE bank = ?", (bank,))
        conn.executemany(
            """
            INSERT INTO questions (
                id, bank, type, chapter_code, chapter_title, chapter_order, section_order,
                number, global_order, stem, options_json, answer_keys, source_ref,
                active, imported_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT(id) DO UPDATE SET
                bank = excluded.bank,
                type = excluded.type,
                chapter_code = excluded.chapter_code,
                chapter_title = excluded.chapter_title,
                chapter_order = excluded.chapter_order,
                section_order = excluded.section_order,
                number = excluded.number,
                global_order = excluded.global_order,
                stem = excluded.stem,
                options_json = excluded.options_json,
                answer_keys = excluded.answer_keys,
                source_ref = excluded.source_ref,
                active = 1,
                imported_at = excluded.imported_at
            """,
            [
                (
                    q["id"], q["bank"], q["type"], q["chapter_code"], q["chapter_title"],
                    q["chapter_order"], q["section_order"], q["number"],
                    q["global_order"], q["stem"], q["options_json"],
                    q["answer_keys"], q["source_ref"], now,
                )
                for q in questions
            ],
        )
        set_setting(conn, bank_setting_key("bank_version", bank), bank_version)
        set_setting(conn, bank_setting_key("question_count", bank), str(len(questions)))
        set_setting(conn, bank_setting_key("imported_at", bank), str(now))
        if bank == DEFAULT_BANK:
            # Legacy un-suffixed keys kept for older readers.
            set_setting(conn, "bank_version", bank_version)
            set_setting(conn, "question_count", str(len(questions)))
            set_setting(conn, "imported_at", str(now))
        conn.execute(
            "INSERT OR IGNORE INTO progress(bank, last_qid, last_mode, updated_at) "
            "VALUES (?, NULL, 'sequential', NULL)",
            (bank,),
        )
        changed = old_version is None or old_version != bank_version
        if changed:
            conn.execute(
                "INSERT INTO events(ts, kind, qid, mode) VALUES (?, 'bank_import', NULL, ?)",
                (now, bank),
            )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return {
        "bank": bank,
        "bank_version": bank_version,
        "question_count": len(questions),
        "previous_bank_version": old_version,
        "bank_changed": changed,
    }


def _answer_records_allows_exam(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'answer_records'"
    ).fetchone()
    if row is None:
        return True
    sql = (row["sql"] or "").lower()
    return "'exam'" in sql or '"exam"' in sql


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    if not _table_exists(conn, table):
        return False
    rows = conn.execute("PRAGMA table_info(%s)" % table).fetchall()
    return any(row["name"] == column for row in rows)


def _ensure_bank_columns(conn: sqlite3.Connection) -> None:
    """Add the ``bank`` column to legacy tables (schema v2 -> v3)."""
    for table in ("questions", "exams", "redo_rounds"):
        if _table_exists(conn, table) and not _column_exists(conn, table, "bank"):
            conn.execute(
                "ALTER TABLE %s ADD COLUMN bank TEXT NOT NULL DEFAULT '%s'"
                % (table, DEFAULT_BANK)
            )


def _ensure_progress_table(conn: sqlite3.Connection) -> None:
    """Rebuild the single-row v2 progress table as one row per bank (v3)."""
    if not _table_exists(conn, "progress"):
        return
    if not _column_exists(conn, "progress", "id"):
        return  # already the per-bank shape
    conn.execute("ALTER TABLE progress RENAME TO progress_v2")
    conn.execute(
        """
        CREATE TABLE progress (
            bank TEXT PRIMARY KEY,
            last_qid TEXT REFERENCES questions(id),
            last_mode TEXT NOT NULL DEFAULT 'sequential',
            updated_at INTEGER
        )
        """
    )
    conn.execute(
        "INSERT OR IGNORE INTO progress(bank, last_qid, last_mode, updated_at) "
        "SELECT ?, last_qid, COALESCE(last_mode, 'sequential'), updated_at "
        "FROM progress_v2 WHERE id = 1",
        (DEFAULT_BANK,),
    )
    conn.execute("DROP TABLE progress_v2")


def _ensure_bank_indexes(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_questions_bank_active_order "
        "ON questions(bank, active, global_order)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_questions_bank_chapter "
        "ON questions(bank, chapter_code, section_order, number)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_exams_bank ON exams(bank, status, started_at)"
    )


def _migrate_schema(conn: sqlite3.Connection, now: int) -> None:
    """Idempotently upgrade an existing database to schema v3."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not _answer_records_allows_exam(conn):
            # Rebuild answer_records so the mode CHECK accepts 'exam'.
            conn.execute("ALTER TABLE answer_records RENAME TO answer_records_v1")
            conn.execute(ANSWER_RECORDS_TABLE_SQL)
            conn.execute(
                "INSERT INTO answer_records(id, qid, mode, selected, is_correct, answered_at, attempt_id) "
                "SELECT id, qid, mode, selected, is_correct, answered_at, attempt_id "
                "FROM answer_records_v1 ORDER BY id"
            )
            conn.execute("DROP TABLE answer_records_v1")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_answer_records_qid ON answer_records(qid)")

        if _table_exists(conn, "wrong_book"):
            conn.execute(
                """
                INSERT OR IGNORE INTO wrong_items (
                    qid, practice_wrong, exam_wrong, status, added_at, last_wrong_at,
                    last_wrong_selected, wrong_count, practice_wrong_count,
                    exam_wrong_count, correct_streak, review_count, lapse_count,
                    mastery_stage, last_review_at, due_at, mastered_at, mastered_by,
                    updated_at
                )
                SELECT w.qid, 1, 0, 'active', w.added_at, w.last_wrong_at,
                       (SELECT s.last_selected FROM question_stats s WHERE s.qid = w.qid),
                       w.wrong_count, w.wrong_count, 0, 0, 0, 0, 0,
                       NULL, NULL, NULL, NULL, COALESCE(w.last_wrong_at, ?)
                FROM wrong_book w
                WHERE EXISTS (SELECT 1 FROM questions q WHERE q.id = w.qid)
                """,
                (now,),
            )
            conn.execute("DROP TABLE wrong_book")

        _ensure_bank_columns(conn)
        _ensure_progress_table(conn)
        _ensure_bank_indexes(conn)

        conn.execute(
            "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (?, ?)",
            (SCHEMA_VERSION, now),
        )
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def init_db(db_path, questions_path=None, now: int | None = None, banks=None) -> dict:
    """Create schema if needed and import every question bank.

    ``questions_path`` (and SZ_QUIZ_QUESTIONS_JSON) only override the default
    bank, keeping existing single-bank callers and tests working. When such an
    override is in play the other banks are *not* imported at all, so a caller
    that supplies its own question set never mixes it with the bundled banks.
    Pass ``banks`` (an iterable of bank codes) to select the import explicitly.
    """
    if now is None:
        now = int(time.time())
    db_path = Path(db_path)
    if banks:
        codes = tuple(normalize_bank(b) for b in banks)
    elif questions_path is not None or os.environ.get("SZ_QUIZ_QUESTIONS_JSON"):
        codes = (DEFAULT_BANK,)
    else:
        codes = BANK_CODES
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        _migrate_schema(conn, now)
        infos = {}
        for code in codes:
            data = load_questions_data(questions_path if code == DEFAULT_BANK else None, bank=code)
            infos[code] = import_questions(conn, data, bank=code, now=now)
        info = dict(infos.get(DEFAULT_BANK) or next(iter(infos.values())))
        info["banks"] = infos
        return info
    finally:
        conn.close()


def record_event(conn: sqlite3.Connection, kind: str, qid=None, mode=None, ts: int | None = None) -> None:
    if ts is None:
        ts = int(time.time())
    conn.execute(
        "INSERT INTO events(ts, kind, qid, mode) VALUES (?, ?, ?, ?)",
        (ts, kind, qid, mode),
    )


def checkpoint(db_path) -> None:
    """Flush WAL into the main database file (best effort, used on shutdown)."""
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
    except sqlite3.Error:
        pass
