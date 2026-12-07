"""Base SQLite locale : demandes, emails échangés, choix des brokers, réglages internes."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id            INTEGER PRIMARY KEY,
    slug          TEXT NOT NULL,
    broker_name   TEXT NOT NULL,
    email         TEXT NOT NULL,
    language      TEXT NOT NULL,
    reference     TEXT NOT NULL UNIQUE,
    round         INTEGER NOT NULL,
    status        TEXT NOT NULL,      -- sent | reminded | replied | no_response | bounced | done
    sent_at       TEXT NOT NULL,      -- date ISO
    message_id    TEXT NOT NULL,
    body          TEXT NOT NULL,
    reminder_at   TEXT,
    reminder_message_id TEXT,
    replied_at    TEXT,
    reply_from    TEXT,
    reply_subject TEXT,
    reply_excerpt TEXT,
    closed_at     TEXT,
    note          TEXT
);
CREATE INDEX IF NOT EXISTS idx_requests_slug ON requests(slug);

-- Tous les emails échangés avec les brokers (suivi centralisé)
CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY,
    request_id  INTEGER NOT NULL REFERENCES requests(id),
    slug        TEXT NOT NULL,
    direction   TEXT NOT NULL,        -- out | in
    kind        TEXT NOT NULL,        -- request | reminder | reply | bounce
    at          TEXT NOT NULL,        -- date ISO
    sender      TEXT NOT NULL,
    recipient   TEXT NOT NULL,
    subject     TEXT NOT NULL,
    body        TEXT NOT NULL,
    message_id  TEXT NOT NULL UNIQUE,
    category    TEXT,                 -- réponses : deleted | no_data | confirm_link | more_info | id | refused | form | ack | other
    summary     TEXT,                 -- résumé en français de la réponse
    action_hint TEXT,                 -- action recommandée à l'utilisateur
    action_url  TEXT,                 -- lien utile extrait (confirmation ou formulaire)
    analyzed_by TEXT                  -- rules | ollama | gemini | openai_compat | manual
);
CREATE INDEX IF NOT EXISTS idx_messages_slug ON messages(slug);

-- Brokers désactivés par l'utilisateur (absents = activés) + mode de demande (full | keep_account)
CREATE TABLE IF NOT EXISTS broker_prefs (
    slug    TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL,
    mode    TEXT NOT NULL DEFAULT 'full'
);

-- Brokers ajoutés depuis l'interface
CREATE TABLE IF NOT EXISTS custom_brokers (
    slug     TEXT PRIMARY KEY,
    name     TEXT NOT NULL,
    email    TEXT NOT NULL,
    web      TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT 'fr'
);

-- Démarches à faire soi-même (formulaire web ou courrier)
CREATE TABLE IF NOT EXISTS manual_tasks (
    slug        TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    medium      TEXT NOT NULL,        -- webform | letter
    url         TEXT NOT NULL DEFAULT '',
    address     TEXT NOT NULL DEFAULT '',
    categories  TEXT NOT NULL DEFAULT '',
    language    TEXT NOT NULL DEFAULT 'en',
    origin      TEXT NOT NULL,        -- list (liste publique) | reply (demandé dans une réponse) | custom (ajout)
    reason      TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    done_at     TEXT,
    enabled     INTEGER,              -- NULL = réglage par défaut
    note        TEXT,
    id_wall     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS manual_events (
    id    INTEGER PRIMARY KEY,
    slug  TEXT NOT NULL,
    at    TEXT NOT NULL,
    kind  TEXT NOT NULL,              -- added | done | reopened
    note  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_manual_events_slug ON manual_events(slug);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Adresses email corrigées par l'utilisateur ou retrouvées après un rebond (pour tout broker)
CREATE TABLE IF NOT EXISTS broker_email_overrides (
    slug       TEXT PRIMARY KEY,
    email      TEXT NOT NULL,
    source     TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

-- Suggestions automatiques de remplacement pour les brokers en rebond (adresse invalide)
CREATE TABLE IF NOT EXISTS bounce_suggestions (
    slug       TEXT PRIMARY KEY,
    email      TEXT NOT NULL DEFAULT '',
    source     TEXT NOT NULL DEFAULT '',
    form_url   TEXT NOT NULL DEFAULT '',
    checked_at TEXT NOT NULL
);

-- Règles d'apprentissage local du moteur hors-ligne (sans données personnelles)
CREATE TABLE IF NOT EXISTS learned_rules (
    id         INTEGER PRIMARY KEY,
    category   TEXT NOT NULL,
    phrase     TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
"""

OPEN_STATUSES = ("sent", "reminded")
REQUEST_COLUMNS = frozenset({
    "slug", "broker_name", "email", "language", "reference", "round", "status",
    "sent_at", "message_id", "body", "reminder_at", "reminder_message_id",
    "replied_at", "reply_from", "reply_subject", "reply_excerpt", "closed_at", "note",
})


def connect(path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    # bases créées par une version précédente : colonnes ajoutées depuis
    cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)")}
    added_col = False
    for col in ("category", "summary", "action_hint", "action_url", "analyzed_by"):
        if col not in cols:
            conn.execute(f"ALTER TABLE messages ADD COLUMN {col} TEXT")
            added_col = True
    bp_cols = {r[1] for r in conn.execute("PRAGMA table_info(broker_prefs)")}
    if "mode" not in bp_cols:
        conn.execute("ALTER TABLE broker_prefs ADD COLUMN mode TEXT NOT NULL DEFAULT 'full'")
        added_col = True
    mt_cols = {r[1] for r in conn.execute("PRAGMA table_info(manual_tasks)")}
    if "id_wall" not in mt_cols:
        conn.execute("ALTER TABLE manual_tasks ADD COLUMN id_wall INTEGER NOT NULL DEFAULT 0")
        added_col = True
    if added_col:
        conn.commit()
    return conn


def latest_by_slug(conn) -> dict[str, sqlite3.Row]:
    rows = conn.execute(
        "SELECT * FROM requests r WHERE round = "
        "(SELECT MAX(round) FROM requests WHERE slug = r.slug)"
    ).fetchall()
    return {r["slug"]: r for r in rows}


def open_requests(conn) -> list[sqlite3.Row]:
    q = "SELECT * FROM requests WHERE status IN (%s)" % ",".join("?" * len(OPEN_STATUSES))
    return conn.execute(q, OPEN_STATUSES).fetchall()


def update(conn, request_id: int, **fields) -> None:
    if not fields:
        return
    unknown = set(fields) - REQUEST_COLUMNS
    if unknown:
        raise ValueError(f"Colonnes non autorisées : {', '.join(sorted(unknown))}")
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE requests SET {cols} WHERE id = ?", (*fields.values(), request_id))
    conn.commit()


def fallback_message_id(*parts: str) -> str:
    return "<" + hashlib.sha256("|".join(parts).encode()).hexdigest()[:32] + "@ghost-in-town>"


def add_message(conn, request_id: int, slug: str, direction: str, kind: str, at: str,
                sender: str, recipient: str, subject: str, body: str, message_id: str,
                category: str | None = None, summary: str | None = None,
                action_hint: str | None = None, action_url: str | None = None,
                analyzed_by: str | None = None) -> bool:
    """Enregistre un email ; renvoie False s'il était déjà connu."""
    message_id = message_id or fallback_message_id(sender, subject, at, body[:200])
    cur = conn.execute(
        "INSERT OR IGNORE INTO messages (request_id, slug, direction, kind, at, sender, recipient,"
        " subject, body, message_id, category, summary, action_hint, action_url, analyzed_by)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (request_id, slug, direction, kind, at, sender, recipient, subject, body, message_id,
         category, summary, action_hint, action_url, analyzed_by),
    )
    conn.commit()
    return cur.rowcount == 1


def message_known(conn, message_id: str) -> bool:
    return conn.execute("SELECT 1 FROM messages WHERE message_id = ?", (message_id,)).fetchone() is not None


def enabled_choices(conn) -> dict[str, bool]:
    """Choix explicites de l'utilisateur (slug -> activé). Absent = réglage par défaut."""
    return {r[0]: bool(r[1]) for r in conn.execute("SELECT slug, enabled FROM broker_prefs")}


def disabled_slugs(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT slug FROM broker_prefs WHERE enabled = 0")}


def set_enabled(conn, slugs, enabled: bool) -> None:
    conn.executemany("INSERT INTO broker_prefs (slug, enabled) VALUES (?, ?) "
                     "ON CONFLICT(slug) DO UPDATE SET enabled = excluded.enabled",
                     [(s, int(enabled)) for s in slugs])
    conn.commit()


def get_meta(conn, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(conn, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
    conn.commit()


def email_overrides(conn) -> dict[str, dict]:
    rows = conn.execute("SELECT slug, email, source, updated_at FROM broker_email_overrides").fetchall()
    return {r["slug"]: dict(r) for r in rows}


def set_email_override(conn, slug: str, email: str, source: str = "", updated_at: str = "") -> None:
    from datetime import date as _date
    when = updated_at or _date.today().isoformat()
    conn.execute(
        "INSERT INTO broker_email_overrides (slug, email, source, updated_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(slug) DO UPDATE SET email = excluded.email, source = excluded.source, "
        "updated_at = excluded.updated_at",
        (slug, email.strip(), source, when),
    )
    conn.execute("UPDATE custom_brokers SET email = ? WHERE slug = ?", (email.strip(), slug))
    conn.execute("DELETE FROM bounce_suggestions WHERE slug = ?", (slug,))
    conn.commit()


def save_bounce_suggestion(conn, slug: str, email: str, source: str, form_url: str = "",
                           checked_at: str = "") -> None:
    from datetime import date as _date
    when = checked_at or _date.today().isoformat()
    conn.execute(
        "INSERT INTO bounce_suggestions (slug, email, source, form_url, checked_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(slug) DO UPDATE SET email = excluded.email, source = excluded.source, "
        "form_url = excluded.form_url, checked_at = excluded.checked_at",
        (slug, (email or "").strip(), source or "", (form_url or "").strip(), when),
    )
    conn.commit()


def bounce_suggestions(conn) -> dict[str, dict]:
    rows = conn.execute("SELECT slug, email, source, form_url, checked_at FROM bounce_suggestions").fetchall()
    return {r["slug"]: dict(r) for r in rows}


def clear_bounce_suggestion(conn, slug: str) -> None:
    conn.execute("DELETE FROM bounce_suggestions WHERE slug = ?", (slug,))
    conn.commit()


def request_modes(conn) -> dict[str, str]:
    """Mode de demande par broker : 'full' (effacement total) ou 'keep_account' (pub/tiers sans fermer le compte)."""
    return {r[0]: r[1] for r in conn.execute("SELECT slug, mode FROM broker_prefs WHERE mode != 'full'")}


def set_request_mode(conn, slug: str, mode: str) -> None:
    if mode not in ("full", "keep_account"):
        raise ValueError("Mode invalide (attendu : full ou keep_account).")
    row = conn.execute("SELECT enabled FROM broker_prefs WHERE slug = ?", (slug,)).fetchone()
    if row is None:
        conn.execute("INSERT INTO broker_prefs (slug, enabled, mode) VALUES (?, 0, ?)", (slug, mode))
    else:
        conn.execute("UPDATE broker_prefs SET mode = ? WHERE slug = ?", (mode, slug))
    conn.commit()


def learned_rules(conn) -> list[dict]:
    rows = conn.execute("SELECT id, category, phrase, created_at FROM learned_rules ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


def add_learned_rule(conn, category: str, phrase: str, created_at: str = "") -> int:
    from datetime import date as _date
    when = created_at or _date.today().isoformat()
    conn.execute(
        "INSERT INTO learned_rules (category, phrase, created_at) VALUES (?, ?, ?) "
        "ON CONFLICT(phrase) DO UPDATE SET category = excluded.category, created_at = excluded.created_at",
        (category, phrase, when),
    )
    conn.commit()
    row = conn.execute("SELECT id FROM learned_rules WHERE phrase = ?", (phrase,)).fetchone()
    return int(row["id"])


def delete_learned_rule(conn, rule_id: int) -> None:
    conn.execute("DELETE FROM learned_rules WHERE id = ?", (int(rule_id),))
    conn.commit()


def shareable_learned_rules(conn) -> list[str]:
    return [f"{r['category']}: {r['phrase']}" for r in learned_rules(conn)]
