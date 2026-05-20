from __future__ import annotations

import sqlite3
from pathlib import Path


class StateStore:
    def __init__(self, sqlite_path: str | Path):
        self.sqlite_path = str(sqlite_path)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.sqlite_path)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        Path(self.sqlite_path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS posted_dynamics (
                    dynamic_id TEXT PRIMARY KEY,
                    posted_at INTEGER NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS delivery_status (
                    item_type TEXT NOT NULL,
                    item_key TEXT NOT NULL,
                    web_sent_at INTEGER NOT NULL DEFAULT 0,
                    chat_sent_at INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(item_type, item_key)
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS live_status (
                    uid INTEGER PRIMARY KEY,
                    is_live INTEGER NOT NULL,
                    last_title TEXT,
                    room_id TEXT,
                    updated_at INTEGER NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS live_session_stats (
                    uid INTEGER PRIMARY KEY,
                    session_started_at INTEGER NOT NULL,
                    peak_online INTEGER NOT NULL,
                    last_online INTEGER NOT NULL,
                    peak_contrib_score INTEGER NOT NULL,
                    last_contrib_score INTEGER NOT NULL,
                    total_contrib_increase INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS live_audio_segments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    uid INTEGER NOT NULL,
                    captured_at INTEGER NOT NULL,
                    room_title TEXT,
                    room_url TEXT,
                    transcript TEXT NOT NULL
                );
                """
            )
            # ensure file_path column exists for archived audio files
            cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(live_audio_segments);").fetchall() if len(row) > 1}
            if "file_path" not in cols:
                try:
                    conn.execute("ALTER TABLE live_audio_segments ADD COLUMN file_path TEXT;")
                except Exception:
                    pass
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_live_audio_segments_uid_time
                ON live_audio_segments(uid, captured_at DESC);
                """
            )
            cols = {
                str(row[1])
                for row in conn.execute("PRAGMA table_info(live_session_stats);").fetchall()
                if len(row) > 1
            }
            if "total_contrib_increase" not in cols:
                conn.execute(
                    "ALTER TABLE live_session_stats ADD COLUMN total_contrib_increase INTEGER NOT NULL DEFAULT 0;"
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS replied_chat_messages (
                    fingerprint TEXT PRIMARY KEY,
                    replied_at INTEGER NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS favorability (
                    sender_token TEXT PRIMARY KEY,
                    score INTEGER NOT NULL,
                    interactions INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS fan_stats_hourly (
                    uid INTEGER NOT NULL,
                    snapshot_hour INTEGER NOT NULL,
                    follower_count INTEGER NOT NULL,
                    uname TEXT,
                    recorded_at INTEGER NOT NULL,
                    PRIMARY KEY(uid, snapshot_hour)
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_schedule_posts (
                    post_date TEXT PRIMARY KEY,
                    posted_at INTEGER NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS live_danmaku_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    uid INTEGER NOT NULL,
                    room_id TEXT,
                    transcript_hash TEXT NOT NULL,
                    danmaku_text TEXT NOT NULL,
                    sent_at INTEGER NOT NULL,
                    UNIQUE(uid, transcript_hash)
                );
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_live_danmaku_events_uid_time
                ON live_danmaku_events(uid, sent_at DESC);
                """
            )

    def has_posted(self, dynamic_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM posted_dynamics WHERE dynamic_id = ? LIMIT 1;",
                (dynamic_id,),
            ).fetchone()
        return row is not None

    def mark_posted(self, dynamic_id: str, posted_at: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO posted_dynamics(dynamic_id, posted_at) VALUES (?, ?);",
                (dynamic_id, posted_at),
            )

    def has_delivery_side(self, item_type: str, item_key: str, side: str) -> bool:
        column = "web_sent_at" if side == "web" else "chat_sent_at"
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {column} FROM delivery_status WHERE item_type = ? AND item_key = ? LIMIT 1;",
                (item_type, item_key),
            ).fetchone()
        return bool(row and int(row[0]) > 0)

    def has_delivery_complete(self, item_type: str, item_key: str, desired_targets: set[str]) -> bool:
        desired = {side for side in desired_targets if side in {"web", "chat"}}
        if not desired:
            return True

        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT web_sent_at, chat_sent_at
                FROM delivery_status
                WHERE item_type = ? AND item_key = ?
                LIMIT 1;
                """,
                (item_type, item_key),
            ).fetchone()
        if row is None:
            return False
        web_done = int(row[0]) > 0
        chat_done = int(row[1]) > 0
        return ("web" not in desired or web_done) and ("chat" not in desired or chat_done)

    def mark_delivery_side(self, item_type: str, item_key: str, side: str, sent_at: int) -> None:
        if side not in {"web", "chat"}:
            raise ValueError(f"unknown side: {side}")

        web_sent_at = int(sent_at) if side == "web" else 0
        chat_sent_at = int(sent_at) if side == "chat" else 0
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO delivery_status(item_type, item_key, web_sent_at, chat_sent_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(item_type, item_key) DO UPDATE SET
                    web_sent_at = CASE
                        WHEN excluded.web_sent_at > 0 THEN excluded.web_sent_at
                        ELSE delivery_status.web_sent_at
                    END,
                    chat_sent_at = CASE
                        WHEN excluded.chat_sent_at > 0 THEN excluded.chat_sent_at
                        ELSE delivery_status.chat_sent_at
                    END;
                """,
                (item_type, item_key, web_sent_at, chat_sent_at),
            )

    def get_live_state(self, uid: int) -> bool | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT is_live FROM live_status WHERE uid = ? LIMIT 1;",
                (uid,),
            ).fetchone()
        if row is None:
            return None
        return bool(int(row[0]))

    def set_live_state(
        self,
        uid: int,
        is_live: bool,
        last_title: str | None,
        room_id: str | None,
        updated_at: int,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO live_status(uid, is_live, last_title, room_id, updated_at)
                VALUES (?, ?, ?, ?, ?);
                """,
                (uid, 1 if is_live else 0, last_title, room_id, updated_at),
            )

    def upsert_live_session_stats(
        self,
        uid: int,
        session_started_at: int,
        peak_online: int,
        last_online: int,
        peak_contrib_score: int,
        last_contrib_score: int,
        total_contrib_increase: int,
        updated_at: int,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO live_session_stats(
                    uid,
                    session_started_at,
                    peak_online,
                    last_online,
                    peak_contrib_score,
                    last_contrib_score,
                    total_contrib_increase,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    uid,
                    int(session_started_at),
                    int(peak_online),
                    int(last_online),
                    int(peak_contrib_score),
                    int(last_contrib_score),
                    int(total_contrib_increase),
                    int(updated_at),
                ),
            )

    def get_live_session_stats(self, uid: int) -> tuple[int, int, int, int, int, int, int] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    session_started_at,
                    peak_online,
                    last_online,
                    peak_contrib_score,
                    last_contrib_score,
                    total_contrib_increase,
                    updated_at
                FROM live_session_stats
                WHERE uid = ?
                LIMIT 1;
                """,
                (uid,),
            ).fetchone()
        if row is None:
            return None
        return (
            int(row[0]),
            int(row[1]),
            int(row[2]),
            int(row[3]),
            int(row[4]),
            int(row[5]),
            int(row[6]),
        )

    def clear_live_session_stats(self, uid: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM live_session_stats WHERE uid = ?;",
                (uid,),
            )

    def append_live_audio_segment(
        self,
        uid: int,
        captured_at: int,
        room_title: str | None,
        room_url: str | None,
        transcript: str,
        file_path: str | None = None,
    ) -> None:
        text = str(transcript or "").strip()
        if not text:
            return
        with self._connect() as conn:
            # include file_path if provided (and column exists)
            cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(live_audio_segments);").fetchall() if len(row) > 1}
            if "file_path" in cols:
                conn.execute(
                    """
                    INSERT INTO live_audio_segments(uid, captured_at, room_title, room_url, transcript, file_path)
                    VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (int(uid), int(captured_at), room_title, room_url, text, file_path),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO live_audio_segments(uid, captured_at, room_title, room_url, transcript)
                    VALUES (?, ?, ?, ?, ?);
                    """,
                    (int(uid), int(captured_at), room_title, room_url, text),
                )

    def has_live_danmaku_event(self, uid: int, transcript_hash: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1
                FROM live_danmaku_events
                WHERE uid = ? AND transcript_hash = ?
                LIMIT 1;
                """,
                (int(uid), str(transcript_hash)),
            ).fetchone()
        return row is not None

    def get_latest_live_danmaku_sent_at(self, uid: int) -> int | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT sent_at
                FROM live_danmaku_events
                WHERE uid = ?
                ORDER BY sent_at DESC
                LIMIT 1;
                """,
                (int(uid),),
            ).fetchone()
        if row is None:
            return None
        return int(row[0])

    def mark_live_danmaku_event(
        self,
        uid: int,
        room_id: str | None,
        transcript_hash: str,
        danmaku_text: str,
        sent_at: int,
    ) -> None:
        text = str(danmaku_text or "").strip()
        if not text:
            return
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO live_danmaku_events(
                    uid,
                    room_id,
                    transcript_hash,
                    danmaku_text,
                    sent_at
                ) VALUES (?, ?, ?, ?, ?);
                """,
                (int(uid), room_id, str(transcript_hash), text, int(sent_at)),
            )

    def delete_live_audio_segments_before(self, uid: int, before_ts: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM live_audio_segments WHERE uid = ? AND captured_at < ?;",
                (int(uid), int(before_ts)),
            )

    def get_recent_live_audio_segments(
        self,
        uid: int,
        limit: int = 6,
    ) -> list[tuple[int, str | None, str | None, str]]:
        with self._connect() as conn:
            # select file_path if available
            cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(live_audio_segments);").fetchall() if len(row) > 1}
            if "file_path" in cols:
                rows = conn.execute(
                    """
                    SELECT captured_at, room_title, room_url, transcript, file_path
                    FROM live_audio_segments
                    WHERE uid = ?
                    ORDER BY captured_at DESC, id DESC
                    LIMIT ?;
                    """,
                    (int(uid), max(1, int(limit))),
                ).fetchall()
                return [
                    (int(row[0]), row[1], row[2], str(row[3] or ""), row[4])
                    for row in rows
                ]
            else:
                rows = conn.execute(
                    """
                    SELECT captured_at, room_title, room_url, transcript
                    FROM live_audio_segments
                    WHERE uid = ?
                    ORDER BY captured_at DESC, id DESC
                    LIMIT ?;
                    """,
                    (int(uid), max(1, int(limit))),
                ).fetchall()
                return [
                    (int(row[0]), row[1], row[2], str(row[3] or ""))
                    for row in rows
                ]

    def has_replied_chat_message(self, fingerprint: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM replied_chat_messages WHERE fingerprint = ? LIMIT 1;",
                (fingerprint,),
            ).fetchone()
        return row is not None

    def mark_replied_chat_message(self, fingerprint: str, replied_at: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO replied_chat_messages(fingerprint, replied_at) VALUES (?, ?);",
                (fingerprint, replied_at),
            )

    def upsert_fan_stat_hourly(
        self,
        uid: int,
        snapshot_hour: int,
        follower_count: int,
        uname: str,
        recorded_at: int,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO fan_stats_hourly(
                    uid, snapshot_hour, follower_count, uname, recorded_at
                ) VALUES (?, ?, ?, ?, ?);
                """,
                (uid, snapshot_hour, follower_count, uname, recorded_at),
            )

    def get_latest_fan_stat(self, uid: int) -> tuple[int, int, str] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT snapshot_hour, follower_count, COALESCE(uname, '')
                FROM fan_stats_hourly
                WHERE uid = ?
                ORDER BY snapshot_hour DESC
                LIMIT 1;
                """,
                (uid,),
            ).fetchone()
        if row is None:
            return None
        return (int(row[0]), int(row[1]), str(row[2] or ""))

    def get_prev_fan_stat(self, uid: int, before_hour: int) -> tuple[int, int, str] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT snapshot_hour, follower_count, COALESCE(uname, '')
                FROM fan_stats_hourly
                WHERE uid = ? AND snapshot_hour < ?
                ORDER BY snapshot_hour DESC
                LIMIT 1;
                """,
                (uid, int(before_hour)),
            ).fetchone()
        if row is None:
            return None
        return (int(row[0]), int(row[1]), str(row[2] or ""))

    def get_fan_stat_at_or_before(self, uid: int, hour_bucket: int) -> tuple[int, int, str] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT snapshot_hour, follower_count, COALESCE(uname, '')
                FROM fan_stats_hourly
                WHERE uid = ? AND snapshot_hour <= ?
                ORDER BY snapshot_hour DESC
                LIMIT 1;
                """,
                (uid, int(hour_bucket)),
            ).fetchone()
        if row is None:
            return None
        return (int(row[0]), int(row[1]), str(row[2] or ""))

    def get_favorability(self, sender_token: str) -> tuple[int, int]:
        token = str(sender_token or "").strip()
        if not token:
            return (0, 0)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT score, interactions
                FROM favorability
                WHERE sender_token = ?
                LIMIT 1;
                """,
                (token,),
            ).fetchone()
        if row is None:
            return (0, 0)
        return (int(row[0]), int(row[1]))

    def update_favorability(
        self,
        sender_token: str,
        delta: int,
        updated_at: int,
        min_score: int | None = None,
        max_score: int | None = None,
    ) -> tuple[int, int]:
        token = str(sender_token or "").strip()
        if not token:
            return (0, 0)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT score, interactions
                FROM favorability
                WHERE sender_token = ?
                LIMIT 1;
                """,
                (token,),
            ).fetchone()
            score = int(row[0]) if row else 0
            interactions = int(row[1]) if row else 0
            score += int(delta)
            interactions += 1
            if min_score is not None:
                score = max(int(min_score), score)
            if max_score is not None:
                score = min(int(max_score), score)
            conn.execute(
                """
                INSERT OR REPLACE INTO favorability(sender_token, score, interactions, updated_at)
                VALUES (?, ?, ?, ?);
                """,
                (token, int(score), int(interactions), int(updated_at)),
            )
        return (int(score), int(interactions))

    def set_favorability(
        self,
        sender_token: str,
        score: int,
        updated_at: int,
    ) -> tuple[int, int]:
        token = str(sender_token or "").strip()
        if not token:
            return (0, 0)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT interactions
                FROM favorability
                WHERE sender_token = ?
                LIMIT 1;
                """,
                (token,),
            ).fetchone()
            interactions = int(row[0]) if row else 0
            conn.execute(
                """
                INSERT OR REPLACE INTO favorability(sender_token, score, interactions, updated_at)
                VALUES (?, ?, ?, ?);
                """,
                (token, int(score), int(interactions), int(updated_at)),
            )
        return (int(score), int(interactions))

    def has_daily_schedule_posted(self, post_date: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM daily_schedule_posts WHERE post_date = ? LIMIT 1;",
                (post_date,),
            ).fetchone()
        return row is not None

    def mark_daily_schedule_posted(self, post_date: str, posted_at: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO daily_schedule_posts(post_date, posted_at) VALUES (?, ?);",
                (post_date, int(posted_at)),
            )

    def get_fan_stat_series(self, uid: int) -> list[tuple[int, int, str]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT snapshot_hour, follower_count, COALESCE(uname, '')
                FROM fan_stats_hourly
                WHERE uid = ?
                ORDER BY snapshot_hour ASC;
                """,
                (uid,),
            ).fetchall()
        out: list[tuple[int, int, str]] = []
        for row in rows:
            out.append((int(row[0]), int(row[1]), str(row[2] or "")))
        return out
