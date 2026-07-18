"""采集状态台账：优先使用 PostgreSQL，未配置时回退至本地 SQLite。"""

from __future__ import annotations

import logging
import os
import sqlite3
import tomllib
import json
from datetime import datetime
from pathlib import Path
from typing import Any


LOGGER = logging.getLogger("douyin_comment_exporter")


class StateStore:
    """按 (video_id, comment_id) 跨运行去重，并保存视频采集统计。

    设置 DATABASE_URL 后使用 Supabase PostgreSQL；没有设置时继续兼容 state.db。
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.database_url = self._database_url(path)
        self.is_postgres = bool(self.database_url)
        if self.is_postgres:
            try:
                import psycopg
                from psycopg.rows import dict_row
            except ImportError as error:
                raise RuntimeError("已配置 DATABASE_URL，但缺少 psycopg；请运行 pip install -r requirements.txt") from error
            self.connection = psycopg.connect(self.database_url, row_factory=dict_row)
            LOGGER.info("状态台账已连接 Supabase PostgreSQL（连接信息已隐藏）")
        else:
            self.connection = sqlite3.connect(path)
            self.connection.row_factory = sqlite3.Row
            LOGGER.info("未配置 DATABASE_URL，状态台账使用本地 SQLite：%s", path)
        self._initialize_schema()

    @staticmethod
    def _database_url(path: Path) -> str:
        value = os.getenv("DATABASE_URL", "").strip()
        if value:
            return value
        secrets_path = path.parent / ".streamlit" / "secrets.toml"
        if not secrets_path.exists():
            return ""
        try:
            config = tomllib.loads(secrets_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as error:
            raise RuntimeError(f"无法读取数据库配置文件 {secrets_path}：{error}") from error
        return str(config.get("DATABASE_URL", "")).strip()

    def _initialize_schema(self) -> None:
        if self.is_postgres:
            schema = """
                CREATE TABLE IF NOT EXISTS comments (
                    video_id TEXT NOT NULL, comment_id TEXT NOT NULL, nickname TEXT NOT NULL DEFAULT '',
                    user_id TEXT NOT NULL DEFAULT '', comment TEXT NOT NULL DEFAULT '', create_time TEXT NOT NULL DEFAULT '',
                    like_count TEXT NOT NULL DEFAULT '', reply_count TEXT NOT NULL DEFAULT '', first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL, first_run_id TEXT NOT NULL, last_run_id TEXT NOT NULL,
                    PRIMARY KEY (video_id, comment_id)
                );
                CREATE TABLE IF NOT EXISTS video_runs (
                    id BIGSERIAL PRIMARY KEY, run_id TEXT NOT NULL, video_id TEXT NOT NULL, discovered_count INTEGER NOT NULL,
                    exported_count INTEGER NOT NULL, skipped_reason TEXT NOT NULL DEFAULT '', retry_count INTEGER NOT NULL DEFAULT 0,
                    previous_exported_count INTEGER, delta_count INTEGER, delta_ratio DOUBLE PRECISION, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_video_runs_video_time ON video_runs(video_id, id DESC);
                CREATE TABLE IF NOT EXISTS human_feedback (
                    comment_id TEXT PRIMARY KEY, corrected_grade TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ai_ratings (
                    video_id TEXT NOT NULL, comment_id TEXT NOT NULL, payload TEXT NOT NULL, updated_at TEXT NOT NULL,
                    PRIMARY KEY (video_id, comment_id)
                );
                CREATE TABLE IF NOT EXISTS customer_leads (
                    user_id TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT NOT NULL
                );
            """
            with self.connection.cursor() as cursor:
                for statement in schema.split(";"):
                    if statement.strip():
                        cursor.execute(statement)
            self.connection.commit()
            return
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS comments (
                video_id TEXT NOT NULL, comment_id TEXT NOT NULL, nickname TEXT NOT NULL DEFAULT '',
                user_id TEXT NOT NULL DEFAULT '', comment TEXT NOT NULL DEFAULT '', create_time TEXT NOT NULL DEFAULT '',
                like_count TEXT NOT NULL DEFAULT '', reply_count TEXT NOT NULL DEFAULT '', first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL, first_run_id TEXT NOT NULL, last_run_id TEXT NOT NULL, PRIMARY KEY (video_id, comment_id)
            );
            CREATE TABLE IF NOT EXISTS video_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, video_id TEXT NOT NULL, discovered_count INTEGER NOT NULL,
                exported_count INTEGER NOT NULL, skipped_reason TEXT NOT NULL DEFAULT '', retry_count INTEGER NOT NULL DEFAULT 0,
                previous_exported_count INTEGER, delta_count INTEGER, delta_ratio REAL, created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_video_runs_video_time ON video_runs(video_id, id DESC);
            CREATE TABLE IF NOT EXISTS human_feedback (
                comment_id TEXT PRIMARY KEY, corrected_grade TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ai_ratings (
                video_id TEXT NOT NULL, comment_id TEXT NOT NULL, payload TEXT NOT NULL, updated_at TEXT NOT NULL,
                PRIMARY KEY (video_id, comment_id)
            );
            CREATE TABLE IF NOT EXISTS customer_leads (
                user_id TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            """
        )
        self.connection.commit()

    def _execute(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        if self.is_postgres:
            with self.connection.cursor() as cursor:
                cursor.execute(sql.replace("?", "%s"), params)
                return cursor.fetchall() if cursor.description else None
        return self.connection.execute(sql, params)

    @staticmethod
    def _one(result: Any) -> Any:
        if hasattr(result, "fetchone"):
            return result.fetchone()
        return result[0] if result else None

    def close(self) -> None:
        self.connection.close()

    def counts(self) -> tuple[int, int]:
        comments = self._one(self._execute("SELECT COUNT(*) AS total FROM comments"))
        videos = self._one(self._execute("SELECT COUNT(DISTINCT video_id) AS total FROM video_runs"))
        return int(comments["total"]), int(videos["total"])

    def upsert_comments(self, rows: list[dict[str, str]], run_id: str) -> tuple[int, int]:
        now = datetime.now().isoformat(timespec="seconds")
        inserted = updated = 0
        for row in rows:
            exists = self._one(self._execute("SELECT 1 FROM comments WHERE video_id = ? AND comment_id = ?", (row["video_id"], row["comment_id"])))
            self._execute(
                """INSERT INTO comments (video_id, comment_id, nickname, user_id, comment, create_time, like_count, reply_count, first_seen_at, last_seen_at, first_run_id, last_run_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(video_id, comment_id) DO UPDATE SET nickname = excluded.nickname, user_id = excluded.user_id,
                comment = excluded.comment, create_time = excluded.create_time, like_count = excluded.like_count,
                reply_count = excluded.reply_count, last_seen_at = excluded.last_seen_at, last_run_id = excluded.last_run_id""",
                (row["video_id"], row["comment_id"], row.get("nickname", ""), row.get("user_id", ""), row.get("comment", ""),
                 row.get("create_time", ""), row.get("like_count", ""), row.get("reply_count", ""), now, now, run_id, run_id),
            )
            inserted += int(exists is None)
            updated += int(exists is not None)
        self.connection.commit()
        return inserted, updated

    def record_video_run(self, run_id: str, video_id: str, discovered_count: int, exported_count: int, skipped_reason: str, retry_count: int) -> dict[str, Any]:
        previous = self._one(self._execute("SELECT exported_count FROM video_runs WHERE video_id = ? ORDER BY id DESC LIMIT 1", (video_id,)))
        previous_count = int(previous["exported_count"]) if previous else None
        delta_count = exported_count - previous_count if previous_count is not None else None
        delta_ratio = (delta_count / previous_count) if previous_count else None
        created_at = datetime.now().isoformat(timespec="seconds")
        self._execute(
            """INSERT INTO video_runs (run_id, video_id, discovered_count, exported_count, skipped_reason, retry_count, previous_exported_count, delta_count, delta_ratio, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (run_id, video_id, discovered_count, exported_count, skipped_reason, retry_count, previous_count, delta_count, delta_ratio, created_at),
        )
        self.connection.commit()
        unstable = bool(previous_count is not None and abs(delta_count or 0) >= 3 and abs(delta_ratio or 0) > 0.20)
        return {"run_id": run_id, "video_id": video_id, "discovered_count": discovered_count, "exported_count": exported_count,
                "skipped_reason": skipped_reason, "retry_count": retry_count, "previous_exported_count": previous_count if previous_count is not None else "",
                "delta_count": delta_count if delta_count is not None else "", "delta_ratio": round(delta_ratio, 4) if delta_ratio is not None else "",
                "quantity_unstable": unstable, "created_at": created_at}

    def save_feedback(self, comment_id: str, corrected_grade: str, note: str) -> None:
        updated_at = datetime.now().isoformat(timespec="seconds")
        self._execute(
            """INSERT INTO human_feedback (comment_id, corrected_grade, note, updated_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(comment_id) DO UPDATE SET corrected_grade = excluded.corrected_grade, note = excluded.note, updated_at = excluded.updated_at""",
            (comment_id, corrected_grade, note, updated_at),
        )
        self.connection.commit()

    def feedback_ids(self) -> set[str]:
        result = self._execute("SELECT comment_id FROM human_feedback")
        if hasattr(result, "fetchall"):
            return {str(row["comment_id"]) for row in result.fetchall()}
        return {str(row["comment_id"]) for row in result}

    def upsert_ai_ratings(self, rows: list[dict[str, Any]]) -> None:
        updated_at = datetime.now().isoformat(timespec="seconds")
        for row in rows:
            video_id = str(row.get("video_id", ""))
            comment_id = str(row.get("comment_id", ""))
            if not video_id or not comment_id:
                continue
            self._execute(
                """INSERT INTO ai_ratings (video_id, comment_id, payload, updated_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(video_id, comment_id) DO UPDATE SET payload = excluded.payload, updated_at = excluded.updated_at""",
                (video_id, comment_id, json.dumps(row, ensure_ascii=False, default=str), updated_at),
            )
        self.connection.commit()

    def upsert_customer_leads(self, rows: list[dict[str, Any]]) -> None:
        updated_at = datetime.now().isoformat(timespec="seconds")
        for row in rows:
            user_id = str(row.get("user_id", ""))
            if not user_id:
                continue
            self._execute(
                """INSERT INTO customer_leads (user_id, payload, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET payload = excluded.payload, updated_at = excluded.updated_at""",
                (user_id, json.dumps(row, ensure_ascii=False, default=str), updated_at),
            )
        self.connection.commit()

    def ai_ratings(self) -> list[dict[str, Any]]:
        result = self._execute("SELECT payload FROM ai_ratings ORDER BY updated_at DESC")
        rows = result.fetchall() if hasattr(result, "fetchall") else result
        return [json.loads(row["payload"]) for row in rows]

    def customer_leads(self) -> list[dict[str, Any]]:
        result = self._execute("SELECT payload FROM customer_leads ORDER BY updated_at DESC")
        rows = result.fetchall() if hasattr(result, "fetchall") else result
        return [json.loads(row["payload"]) for row in rows]

    def latest_video_runs(self) -> list[dict[str, Any]]:
        result = self._execute("SELECT * FROM video_runs ORDER BY id DESC")
        rows = result.fetchall() if hasattr(result, "fetchall") else result
        latest: dict[str, dict[str, Any]] = {}
        for row in rows:
            item = dict(row)
            latest.setdefault(str(item["video_id"]), item)
        return list(latest.values())
