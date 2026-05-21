"""
SQLite schema & helpers for the paper-reading system.
Tables:
  - papers           : paper metadata + reading status
  - reading_activity : timeline of user actions on each paper
  - notes            : per-paper notes (markdown)
  - preferences      : key/value store for prompt, categories, etc.
"""

import sqlite3
import os
from contextlib import contextmanager
from datetime import datetime

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "papers.db")


SCHEMA = """
CREATE TABLE IF NOT EXISTS papers (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    arxiv_id        TEXT UNIQUE,
    title           TEXT NOT NULL,
    authors         TEXT,
    abstract        TEXT,
    url             TEXT,
    pdf_url         TEXT,
    categories      TEXT,
    published_date  TEXT,
    source          TEXT DEFAULT 'manual',  -- arxiv, scholar, manual
    added_date      TEXT DEFAULT (datetime('now')),
    status          TEXT DEFAULT 'to_read', -- to_read, reading, read, archived
    rating          INTEGER,                -- 1..5
    tags            TEXT                    -- comma-separated
);

CREATE TABLE IF NOT EXISTS reading_activity (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id     INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    activity     TEXT NOT NULL,   -- added, started, finished, noted, rated, status_changed
    detail       TEXT,
    timestamp    TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS notes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id    INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    content     TEXT,
    updated_at  TEXT DEFAULT (datetime('now')),
    UNIQUE(paper_id)
);

CREATE TABLE IF NOT EXISTS preferences (
    key    TEXT PRIMARY KEY,
    value  TEXT
);

CREATE INDEX IF NOT EXISTS idx_activity_paper ON reading_activity(paper_id);
CREATE INDEX IF NOT EXISTS idx_papers_status ON papers(status);
"""


DEFAULT_PREFERENCES = {
    "prompt": (
        "I am a researcher in Machine Learning Systems with strong interest in "
        "Retrieval-Augmented Generation (RAG), long-term memory for LLM agents, "
        "agentic frameworks, efficient inference, and the systems infrastructure "
        "that makes large-model agents practical at scale. "
        "Recommend papers that advance these areas, especially work combining "
        "system design (serving, KV-cache, vector DBs, scheduling) with agent "
        "capabilities (planning, tool-use, memory consolidation, RAG retrieval)."
    ),
    "keywords": (
        "retrieval augmented generation, RAG, agent memory, long-term memory, "
        "LLM agents, tool use, vector database, KV cache, LLM inference, "
        "machine learning systems, efficient serving, agentic workflow"
    ),
    "arxiv_categories": "cs.AI,cs.CL,cs.LG,cs.IR,cs.DC,cs.DB",
    "max_recommendations": "15",
    "days_back": "3",
}


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    """Create tables and seed default preferences if missing."""
    with get_conn() as conn:
        conn.executescript(SCHEMA)
        existing = {row["key"] for row in conn.execute("SELECT key FROM preferences")}
        for k, v in DEFAULT_PREFERENCES.items():
            if k not in existing:
                conn.execute(
                    "INSERT INTO preferences (key, value) VALUES (?, ?)", (k, v)
                )


# ---------- Papers ----------

def list_papers(status=None, search=None, limit=500):
    sql = "SELECT * FROM papers"
    args = []
    conds = []
    if status and status != "all":
        conds.append("status = ?")
        args.append(status)
    if search:
        conds.append("(title LIKE ? OR authors LIKE ? OR abstract LIKE ? OR tags LIKE ?)")
        s = f"%{search}%"
        args.extend([s, s, s, s])
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY added_date DESC LIMIT ?"
    args.append(limit)
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


def get_paper(paper_id):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM papers WHERE id = ?", (paper_id,)).fetchone()
        return dict(row) if row else None


def find_paper_by_arxiv(arxiv_id):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM papers WHERE arxiv_id = ?", (arxiv_id,)).fetchone()
        return dict(row) if row else None


def find_paper_by_url(url):
    if not url:
        return None
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM papers WHERE url = ?", (url,)).fetchone()
        return dict(row) if row else None


def add_paper(data):
    """Insert a paper. data is a dict.  Returns paper_id."""
    fields = [
        "arxiv_id", "title", "authors", "abstract", "url", "pdf_url",
        "categories", "published_date", "source", "status", "rating", "tags",
    ]
    values = [data.get(f) for f in fields]
    # Dedup: arxiv_id first (canonical), then URL (for blogs without an arxiv id).
    if data.get("arxiv_id"):
        existing = find_paper_by_arxiv(data["arxiv_id"])
        if existing:
            return existing["id"]
    if data.get("url"):
        existing = find_paper_by_url(data["url"])
        if existing:
            return existing["id"]
    with get_conn() as conn:
        cur = conn.execute(
            f"INSERT INTO papers ({','.join(fields)}) VALUES ({','.join('?'*len(fields))})",
            values,
        )
        pid = cur.lastrowid
        conn.execute(
            "INSERT INTO reading_activity (paper_id, activity, detail) VALUES (?, ?, ?)",
            (pid, "added", f"Added from {data.get('source','manual')}"),
        )
    return pid


def update_paper(paper_id, fields):
    """Update arbitrary fields. Logs activity for status/rating changes."""
    allowed = {"title", "authors", "abstract", "url", "pdf_url",
               "categories", "published_date", "status", "rating", "tags"}
    sets, args = [], []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k} = ?")
            args.append(v)
    if not sets:
        return
    args.append(paper_id)
    with get_conn() as conn:
        conn.execute(f"UPDATE papers SET {','.join(sets)} WHERE id = ?", args)
        if "status" in fields:
            conn.execute(
                "INSERT INTO reading_activity (paper_id, activity, detail) VALUES (?, ?, ?)",
                (paper_id, "status_changed", f"-> {fields['status']}"),
            )
        if "rating" in fields:
            conn.execute(
                "INSERT INTO reading_activity (paper_id, activity, detail) VALUES (?, ?, ?)",
                (paper_id, "rated", f"{fields['rating']}/5"),
            )


def delete_paper(paper_id):
    with get_conn() as conn:
        conn.execute("DELETE FROM papers WHERE id = ?", (paper_id,))


# ---------- Notes ----------

def get_note(paper_id):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM notes WHERE paper_id = ?", (paper_id,)).fetchone()
        return dict(row) if row else None


def upsert_note(paper_id, content):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO notes (paper_id, content, updated_at)
               VALUES (?, ?, datetime('now'))
               ON CONFLICT(paper_id) DO UPDATE SET
                 content = excluded.content,
                 updated_at = datetime('now')""",
            (paper_id, content),
        )
        conn.execute(
            "INSERT INTO reading_activity (paper_id, activity, detail) VALUES (?, ?, ?)",
            (paper_id, "noted", f"{len(content)} chars"),
        )


# ---------- Activity ----------

def list_activity(limit=50, paper_id=None):
    with get_conn() as conn:
        if paper_id:
            rows = conn.execute(
                """SELECT a.*, p.title FROM reading_activity a
                   JOIN papers p ON p.id = a.paper_id
                   WHERE a.paper_id = ?
                   ORDER BY a.timestamp DESC LIMIT ?""",
                (paper_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT a.*, p.title FROM reading_activity a
                   JOIN papers p ON p.id = a.paper_id
                   ORDER BY a.timestamp DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]


def activity_stats():
    """Return aggregate stats for the dashboard."""
    with get_conn() as conn:
        total = conn.execute("SELECT COUNT(*) c FROM papers").fetchone()["c"]
        read = conn.execute("SELECT COUNT(*) c FROM papers WHERE status='read'").fetchone()["c"]
        reading = conn.execute("SELECT COUNT(*) c FROM papers WHERE status='reading'").fetchone()["c"]
        to_read = conn.execute("SELECT COUNT(*) c FROM papers WHERE status='to_read'").fetchone()["c"]
        last7 = conn.execute(
            "SELECT COUNT(*) c FROM reading_activity WHERE timestamp >= datetime('now','-7 day')"
        ).fetchone()["c"]
        return {
            "total": total, "read": read, "reading": reading,
            "to_read": to_read, "activity_last_7d": last7,
        }


# ---------- Preferences ----------

def get_preferences():
    with get_conn() as conn:
        rows = conn.execute("SELECT key, value FROM preferences").fetchall()
        return {r["key"]: r["value"] for r in rows}


def update_preferences(updates):
    with get_conn() as conn:
        for k, v in updates.items():
            conn.execute(
                """INSERT INTO preferences (key, value) VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                (k, v),
            )


if __name__ == "__main__":
    init_db()
    print(f"Initialized DB at {DB_PATH}")
    print("Stats:", activity_stats())
