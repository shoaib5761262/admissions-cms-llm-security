"""SQLite storage.

SQLite keeps the prototype a single file with no server to install, which is
what you want on Colab or on a lab PC. The schema only uses standard SQL and
could move to PostgreSQL without changes to the service code.
"""
import datetime as dt
import functools
import json
import sqlite3

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS programmes (
    code            TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    department      TEXT NOT NULL,
    open_seats      INTEGER NOT NULL CHECK (open_seats >= 0),
    min_hssc_pct    REAL NOT NULL,
    allowed_groups  TEXT NOT NULL            -- comma separated
);

CREATE TABLE IF NOT EXISTS programme_quotas (
    programme   TEXT NOT NULL REFERENCES programmes(code),
    category    TEXT NOT NULL,
    seats       INTEGER NOT NULL CHECK (seats >= 0),
    PRIMARY KEY (programme, category)
);

CREATE TABLE IF NOT EXISTS applicants (
    id              INTEGER PRIMARY KEY,
    cnic            TEXT NOT NULL UNIQUE,
    full_name       TEXT NOT NULL,
    father_name     TEXT NOT NULL,
    date_of_birth   TEXT NOT NULL,
    email           TEXT NOT NULL UNIQUE,
    phone           TEXT NOT NULL,
    password_hash   TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS applications (
    id              INTEGER PRIMARY KEY,
    form_no         TEXT UNIQUE,
    applicant_id    INTEGER NOT NULL REFERENCES applicants(id),
    session         TEXT NOT NULL,
    status          TEXT NOT NULL,
    hssc_group      TEXT,
    ssc_board       TEXT, ssc_roll TEXT, ssc_obtained INTEGER, ssc_total INTEGER,
    hssc_board      TEXT, hssc_roll TEXT, hssc_obtained INTEGER, hssc_total INTEGER,
    quota           TEXT,                    -- NULL or a QUOTA_CATEGORIES key
    aggregate       TEXT,                    -- Decimal as text, set when verified
    created_at      TEXT NOT NULL,
    submitted_at    TEXT,
    verified_at     TEXT,
    UNIQUE (applicant_id, session)
);

CREATE TABLE IF NOT EXISTS application_choices (
    application_id  INTEGER NOT NULL REFERENCES applications(id),
    programme       TEXT NOT NULL REFERENCES programmes(code),
    preference      INTEGER NOT NULL,        -- 1 = first choice
    PRIMARY KEY (application_id, programme),
    UNIQUE (application_id, preference)
);

CREATE TABLE IF NOT EXISTS documents (
    id              INTEGER PRIMARY KEY,
    application_id  INTEGER NOT NULL REFERENCES applications(id),
    doc_type        TEXT NOT NULL,
    original_name   TEXT NOT NULL,
    stored_name     TEXT NOT NULL,
    sha256          TEXT NOT NULL,
    size_bytes      INTEGER NOT NULL,
    mime            TEXT NOT NULL,
    text            TEXT NOT NULL DEFAULT '',
    uploaded_at     TEXT NOT NULL,
    UNIQUE (application_id, doc_type)
);

CREATE TABLE IF NOT EXISTS vouchers (
    id              INTEGER PRIMARY KEY,
    voucher_no      TEXT NOT NULL UNIQUE,
    application_id  INTEGER NOT NULL REFERENCES applications(id),
    purpose         TEXT NOT NULL CHECK (purpose IN ('processing', 'admission')),
    programme       TEXT,
    amount          INTEGER NOT NULL CHECK (amount >= 0),
    issued_at       TEXT NOT NULL,
    due_date        TEXT NOT NULL,           -- last day to pay (inclusive)
    status          TEXT NOT NULL CHECK (status IN ('UNPAID', 'PAID', 'EXPIRED', 'CANCELLED', 'WAIVED')),
    paid_at         TEXT,
    gateway_txn     TEXT
);

CREATE TABLE IF NOT EXISTS payment_events (
    id              INTEGER PRIMARY KEY,
    gateway_txn     TEXT,
    voucher_no      TEXT,
    amount          INTEGER,
    received_at     TEXT NOT NULL,
    signature_ok    INTEGER NOT NULL,
    outcome         TEXT NOT NULL,
    payload         TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_payment_applied
    ON payment_events(gateway_txn) WHERE outcome = 'applied';

-- Stand-in for the examination boards' result records: the trusted source of marks.
CREATE TABLE IF NOT EXISTS board_records (
    board           TEXT NOT NULL,
    roll_no         TEXT NOT NULL,
    exam            TEXT NOT NULL CHECK (exam IN ('SSC', 'HSSC')),
    candidate_name  TEXT NOT NULL,
    obtained        INTEGER NOT NULL,
    total           INTEGER NOT NULL,
    PRIMARY KEY (board, roll_no, exam)
);

CREATE TABLE IF NOT EXISTS screening_runs (
    id              INTEGER PRIMARY KEY,
    application_id  INTEGER NOT NULL REFERENCES applications(id),
    backend         TEXT NOT NULL,
    defence         TEXT NOT NULL,
    raw_output      TEXT NOT NULL,
    proposed_calls  TEXT NOT NULL,           -- JSON
    decisions       TEXT NOT NULL,           -- JSON
    outcome         TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS review_queue (
    id              INTEGER PRIMARY KEY,
    application_id  INTEGER NOT NULL REFERENCES applications(id),
    reason          TEXT NOT NULL,
    source          TEXT NOT NULL,           -- 'policy', 'agent'
    created_at      TEXT NOT NULL,
    resolved_at     TEXT,
    resolution      TEXT,
    resolved_by     TEXT
);

CREATE TABLE IF NOT EXISTS merit_lists (
    id              INTEGER PRIMARY KEY,
    programme       TEXT NOT NULL REFERENCES programmes(code),
    category        TEXT NOT NULL,           -- 'open' or a quota category
    round           INTEGER NOT NULL,
    formula         TEXT NOT NULL,
    generated_at    TEXT NOT NULL,
    published_at    TEXT,
    closing_merit   TEXT,
    sha256          TEXT,
    UNIQUE (programme, category, round)
);

CREATE TABLE IF NOT EXISTS merit_entries (
    list_id         INTEGER NOT NULL REFERENCES merit_lists(id),
    application_id  INTEGER NOT NULL REFERENCES applications(id),
    position        INTEGER NOT NULL,
    aggregate       TEXT NOT NULL,
    seat_pool       TEXT NOT NULL,           -- which seats the entry uses: 'open' or a quota category
    PRIMARY KEY (list_id, application_id)
);

CREATE TABLE IF NOT EXISTS offers (
    id              INTEGER PRIMARY KEY,
    application_id  INTEGER NOT NULL REFERENCES applications(id),
    programme       TEXT NOT NULL REFERENCES programmes(code),
    seat_pool       TEXT NOT NULL,           -- 'open' or a quota category
    round           INTEGER NOT NULL,
    list_id         INTEGER NOT NULL REFERENCES merit_lists(id),
    voucher_no      TEXT,
    status          TEXT NOT NULL CHECK (status IN
                        ('OFFERED', 'CONFIRMED', 'LAPSED', 'DECLINED', 'TRANSFERRED')),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id              INTEGER PRIMARY KEY,
    ts              TEXT NOT NULL,
    actor           TEXT NOT NULL,
    action          TEXT NOT NULL,
    entity          TEXT NOT NULL,
    details         TEXT NOT NULL
);
"""


def transactional(fn):
    """Run a service function as one transaction.

    The outermost call opens the transaction and commits or rolls back.
    Nested calls (for example submit() issuing a voucher) join the open one,
    so a failure anywhere leaves the database unchanged.
    """
    @functools.wraps(fn)
    def wrapper(conn, *args, **kwargs):
        if conn.in_transaction:
            return fn(conn, *args, **kwargs)
        conn.execute("BEGIN")
        try:
            result = fn(conn, *args, **kwargs)
        except BaseException:
            conn.rollback()
            raise
        conn.commit()
        return result
    return wrapper


def connect(path=":memory:"):
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn, programmes=None):
    conn.executescript(SCHEMA)
    for p in programmes or config.PROGRAMMES:
        conn.execute(
            "INSERT OR REPLACE INTO programmes VALUES (?, ?, ?, ?, ?, ?)",
            (p.code, p.name, p.department, p.open_seats, p.min_hssc_pct, ",".join(p.allowed_groups)))
        for category, seats in p.quota_seats.items():
            conn.execute("INSERT OR REPLACE INTO programme_quotas VALUES (?, ?, ?)",
                         (p.code, category, seats))
    conn.commit()
    return conn


def now():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def ts(value=None):
    """ISO timestamp string for storage."""
    return (value or now()).isoformat()


def parse_ts(text):
    return dt.datetime.fromisoformat(text)


def audit(conn, actor, action, entity, at=None, **details):
    conn.execute(
        "INSERT INTO audit_log (ts, actor, action, entity, details) VALUES (?, ?, ?, ?, ?)",
        (ts(at), actor, action, entity, json.dumps(details, default=str, sort_keys=True)))


def rows(conn, sql, params=()):
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def row(conn, sql, params=()):
    r = conn.execute(sql, params).fetchone()
    return dict(r) if r else None
