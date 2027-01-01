"""Per-bot local SQLite session index with FTS5 dual-tokenizer search.

Borrowed design from Hermes Agent (hermes_state.py:254/:283): unicode61 for
Latin + trigram for CJK substring matching, both backed by external-content
FTS5 tables synchronised via triggers.

Used to answer queries like "what did we talk about vLLM last month" without
roundtripping to Firestore (which has no text index). One SQLite file per bot
at ~/.closecrab/sessions/{bot_name}.db.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from pathlib import Path
from typing import Iterable

log = logging.getLogger("closecrab.session_search")

_DEFAULT_DIR = Path.home() / ".closecrab" / "sessions"


# ---------- Quality filter (shared by index_turn write path + cleanup script) ----------

_API_ERROR_RE = re.compile(r"^\s*(?:API Error|Usage Policy)", re.I)
_PROBE_RE = re.compile(
    r"\[cycle\s+\d+|HEALTH_CHECK|\[smoke\]|\[probe\]|\[test\]|BUNNY_HEALTH",
    re.I,
)
_GREETING_RE = re.compile(
    r"^(?:hi+|嗨+|hello+|hey+|哈喽|哈啰|哈罗|你好|您好|在吗|在不在|早|早上好|晚安|晚上好|"
    r"嘿|喂|哟|哈|hi chris|hey chris)"
    r"[\s!?。.！？~～]*$",
    re.I,
)
_ACK_RE = re.compile(
    r"^(?:好|好的|好啊|好吧|嗯+|对|对的|是|是的|收到|明白|了解|懂了|知道了|"
    r"继续|动手|执行|下一步|完成|搞定|可以|没问题|没事|没事儿|"
    r"ok+|okay|got\s*it|sure|yeah|yep|yup|nope|done|cool|nice|great|"
    r"thanks|thx|ty|嗯嗯|对对|是是|赞|👍|❤|❤️|✅|🎉|🚀|"
    r"加油|辛苦|辛苦了|谢谢|多谢|👌)"
    r"[\s!?。.！？~～]*$",
    re.I,
)
_INBOX_ECHO_RE = re.compile(r"\[from:\s*Bitable Inbox\][^\n]*\[.*?·已完成\]", re.I)


def _is_substantive(text: str, role: str) -> bool:
    """Return True if a turn carries enough information to deserve indexing.

    role-aware:
      * user — keep short queries (e.g. "为什么 fail?"); threshold 10 chars.
      * assistant — short replies ("好的", "试试") add noise to recall; require 80 chars.

    Common rejects (both roles): empty, API Error, bot probes, pure greetings/ACKs,
    inbox self-echo notifications.
    """
    s = (text or "").strip()
    if not s:
        return False
    if _API_ERROR_RE.search(s):
        return False
    if _PROBE_RE.search(s):
        return False
    if _INBOX_ECHO_RE.search(s):
        return False
    if _GREETING_RE.match(s):
        return False
    if _ACK_RE.match(s):
        return False
    if role == "user":
        return len(s) >= 10
    return len(s) >= 80

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages(
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  ts            INTEGER NOT NULL,
  bot_name      TEXT NOT NULL,
  user_id       TEXT NOT NULL,
  channel       TEXT NOT NULL,
  role          TEXT NOT NULL,
  text          TEXT NOT NULL,
  log_id        TEXT,
  info_density  REAL DEFAULT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_ts       ON messages(ts);
CREATE INDEX IF NOT EXISTS idx_messages_bot_user ON messages(bot_name, user_id);
CREATE INDEX IF NOT EXISTS idx_messages_log_id   ON messages(log_id);
"""

_FTS_MAIN = """
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
  text,
  content='messages',
  content_rowid='id',
  tokenize='unicode61 remove_diacritics 2'
);
"""

_FTS_TRIGRAM = """
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts_trigram USING fts5(
  text,
  content='messages',
  content_rowid='id',
  tokenize='trigram'
);
"""

_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
  INSERT INTO messages_fts(rowid, text) VALUES (new.id, new.text);
  INSERT INTO messages_fts_trigram(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, text)
    VALUES('delete', old.id, old.text);
  INSERT INTO messages_fts_trigram(messages_fts_trigram, rowid, text)
    VALUES('delete', old.id, old.text);
END;
"""


def _connect(db_path: Path) -> sqlite3.Connection:
    """Open SQLite with sensible defaults (WAL + 5s busy timeout)."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


class SessionIndex:
    """Per-bot SQLite + FTS5 index. Idempotent, fire-and-forget safe."""

    def __init__(self, bot_name: str, db_dir: Path | None = None):
        self.bot_name = bot_name
        self.db_path = (db_dir or _DEFAULT_DIR) / f"{bot_name}.db"
        self._initialized = False
        self._conn: "sqlite3.Connection | None" = None

    def _get_conn(self) -> "sqlite3.Connection":
        """常驻连接: 首次打开后复用, 避免每次查询重新 open 文件。"""
        if self._conn is None:
            self._conn = _connect(self.db_path)
        return self._conn

    def init_db(self) -> None:
        """Create tables + FTS + triggers. Safe to call repeatedly.

        Also runs idempotent schema migrations for columns added later
        (e.g. info_density). New columns must be ADD COLUMN with a default
        so old rows stay readable.
        """
        if self._initialized:
            return
        conn = self._get_conn()
        with conn:
            conn.executescript(_SCHEMA)
            conn.execute(_FTS_MAIN)
            conn.execute(_FTS_TRIGRAM)
            conn.executescript(_TRIGGERS)
            # Migrate: add info_density if missing on an older db
            cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
            if "info_density" not in cols:
                conn.execute(
                    "ALTER TABLE messages ADD COLUMN info_density REAL DEFAULT NULL"
                )
                log.info("Migrated messages: added info_density column")
        self._initialized = True
        log.info("Session index ready: %s", self.db_path)

    def index_turn(
        self,
        user_id: str,
        channel: str,
        user_text: str,
        assistant_text: str,
        log_id: str | None = None,
        ts: int | None = None,
        info_density_user: float | None = None,
        info_density_assistant: float | None = None,
    ) -> None:
        """Index one conversational turn (user + assistant) as two rows.

        ``info_density_*`` are optional 0..1 scores produced by an LLM judge
        (see ``info_scorer.score_turn``). When ``None`` the column stays NULL
        and recall treats it as the neutral 0.5 — callers can populate it
        later via :meth:`update_density_by_log_id`.

        Fire-and-forget: caller wraps in try/except — failure here must not
        block the firestore finalize path.
        """
        self.init_db()
        ts = ts or int(time.time())
        rows: list[tuple] = []
        if user_text and _is_substantive(user_text, "user"):
            rows.append((ts, self.bot_name, user_id, channel, "user",
                         user_text, log_id, info_density_user))
        if assistant_text and _is_substantive(assistant_text, "assistant"):
            rows.append((ts, self.bot_name, user_id, channel, "assistant",
                         assistant_text, log_id, info_density_assistant))
        if not rows:
            return
        conn = self._get_conn()
        with conn:
            conn.executemany(
                "INSERT INTO messages(ts, bot_name, user_id, channel, role, "
                "text, log_id, info_density) VALUES (?,?,?,?,?,?,?,?)",
                rows,
            )

    def update_density_by_log_id(
        self,
        log_id: str,
        info_density_user: float | None = None,
        info_density_assistant: float | None = None,
    ) -> int:
        """Set info_density for the (user, assistant) rows of a single turn.

        Returns the number of rows updated. Silently skips ``None`` scores
        so a half-failed scorer (e.g. only user side parsed) still writes
        what it has. Called by the background fire-and-forget scorer task
        after the turn has been inserted with NULL density.
        """
        self.init_db()
        updated = 0
        conn = self._get_conn()
        with conn:
            if info_density_user is not None:
                cur = conn.execute(
                    "UPDATE messages SET info_density = ? "
                    "WHERE log_id = ? AND role = 'user'",
                    (float(info_density_user), log_id),
                )
                updated += cur.rowcount
            if info_density_assistant is not None:
                cur = conn.execute(
                    "UPDATE messages SET info_density = ? "
                    "WHERE log_id = ? AND role = 'assistant'",
                    (float(info_density_assistant), log_id),
                )
                updated += cur.rowcount
        return updated

    def update_density_by_row_id(self, row_id: int, density: float) -> int:
        """Direct row-id update used by the backfill script."""
        self.init_db()
        conn = self._get_conn()
        with conn:
            cur = conn.execute(
                "UPDATE messages SET info_density = ? WHERE id = ?",
                (float(density), int(row_id)),
            )
            return cur.rowcount

    def search(
        self,
        query: str,
        days: int | None = None,
        user_id: str | None = None,
        role: str | None = None,
        limit: int = 20,
    ) -> list[dict]:
        """Search both FTS5 indexes and merge results, dedupe by row id.

        Order: most recent first. Trigram results are sorted in by ts after
        unicode61 results — unicode61 typically gives better ranking for
        Latin queries, trigram catches CJK substrings unicode61 would miss.
        """
        self.init_db()
        query = query.strip()
        if not query:
            return []

        clauses: list[str] = []
        params: list = []
        if days is not None:
            clauses.append("m.ts >= ?")
            params.append(int(time.time()) - days * 86400)
        if user_id:
            clauses.append("m.user_id = ?")
            params.append(user_id)
        if role:
            clauses.append("m.role = ?")
            params.append(role)
        where_extra = (" AND " + " AND ".join(clauses)) if clauses else ""

        # FTS5 MATCH syntax: wrap query in double quotes for phrase matching
        # to bypass FTS5 operator interpretation of `:` `-` `(` etc.
        match_arg = '"' + query.replace('"', '""') + '"'

        def _fts_query(fts_table: str) -> list[dict]:
            sql = (
                f"SELECT m.id, m.ts, m.bot_name, m.user_id, m.channel, "
                f"m.role, m.text, m.log_id, m.info_density "
                f"FROM {fts_table} f JOIN messages m ON m.id = f.rowid "
                f"WHERE f.text MATCH ?{where_extra} "
                f"ORDER BY m.ts DESC LIMIT ?"
            )
            conn = self._get_conn()
            with conn:
                conn.row_factory = sqlite3.Row
                cur = conn.execute(sql, [match_arg, *params, limit])
                return [dict(r) for r in cur.fetchall()]

        # Some FTS5 queries fail on one tokenizer but work on the other
        # (e.g. trigram requires queries ≥3 chars). Tolerate per-table errors.
        rows: list[dict] = []
        for table in ("messages_fts", "messages_fts_trigram"):
            try:
                rows.extend(_fts_query(table))
            except sqlite3.OperationalError as e:
                log.debug("FTS5 query on %s failed: %s", table, e)

        # Fallback: short CJK queries (<3 chars) produce no trigrams and
        # unicode61 won't match CJK substrings either — drop to LIKE %x%.
        if not rows and len(query) < 3:
            sql = (
                "SELECT id, ts, bot_name, user_id, channel, role, text, log_id, "
                "info_density "
                "FROM messages m WHERE text LIKE ?"
                + where_extra + " ORDER BY ts DESC LIMIT ?"
            )
            conn = self._get_conn()
            with conn:
                conn.row_factory = sqlite3.Row
                cur = conn.execute(
                    sql, [f"%{query}%", *params, limit]
                )
                rows.extend(dict(r) for r in cur.fetchall())

        # Dedupe by row id; preserve recency order
        seen: set[int] = set()
        unique: list[dict] = []
        for r in sorted(rows, key=lambda x: -x["ts"]):
            if r["id"] in seen:
                continue
            seen.add(r["id"])
            unique.append(r)
            if len(unique) >= limit:
                break
        return unique

    def total_docs(self) -> int:
        """Total indexed message count — the denominator N for IDF weighting."""
        self.init_db()
        conn = self._get_conn()
        with conn:
            row = conn.execute("SELECT COUNT(*) FROM messages").fetchone()
            return int(row[0]) if row else 0

    def document_frequency(self, term: str) -> int:
        """Number of messages containing ``term`` — the df for IDF weighting.

        Queries the unicode61 FTS table first (better for Latin/whole-word
        terms), falling back to the trigram table only if unicode61 errors
        (e.g. an FTS5 syntax edge). A genuine 0 from unicode61 is returned as
        0 — it means the term really doesn't appear, not that we should retry
        on trigram. Returns 0 on total failure so the caller's IDF math
        degrades gracefully instead of crashing recall.
        """
        self.init_db()
        term = (term or "").strip()
        if not term:
            return 0
        match_arg = '"' + term.replace('"', '""') + '"'
        conn = self._get_conn()
        with conn:
            for table in ("messages_fts", "messages_fts_trigram"):
                try:
                    row = conn.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE text MATCH ?",
                        (match_arg,),
                    ).fetchone()
                    return int(row[0]) if row else 0
                except sqlite3.OperationalError:
                    continue
        return 0

    def stats(self) -> dict:
        self.init_db()
        conn = self._get_conn()
        with conn:
            conn.row_factory = sqlite3.Row
            total = conn.execute(
                "SELECT COUNT(*) AS c FROM messages"
            ).fetchone()["c"]
            earliest = conn.execute(
                "SELECT MIN(ts) AS t FROM messages"
            ).fetchone()["t"]
            latest = conn.execute(
                "SELECT MAX(ts) AS t FROM messages"
            ).fetchone()["t"]
            by_role = conn.execute(
                "SELECT role, COUNT(*) AS c FROM messages GROUP BY role"
            ).fetchall()
        return {
            "bot": self.bot_name,
            "db_path": str(self.db_path),
            "total_rows": total,
            "earliest_ts": earliest,
            "latest_ts": latest,
            "by_role": {r["role"]: r["c"] for r in by_role},
        }


__all__ = ["SessionIndex", "_is_substantive"]
