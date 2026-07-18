"""采集状态 SQLite 台账：评论跨运行去重与视频运行统计。"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any


class StateStore:
    def __init__(self, path: Path) -> None:
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS comments (
                video_id TEXT NOT NULL,
                comment_id TEXT NOT NULL,
                nickname TEXT NOT NULL DEFAULT '',
                user_id TEXT NOT NULL DEFAULT '',
                comment TEXT NOT NULL DEFAULT '',
                create_time TEXT NOT NULL DEFAULT '',
                like_count TEXT NOT NULL DEFAULT '',
                reply_count TEXT NOT NULL DEFAULT '',
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                first_run_id TEXT NOT NULL,
                last_run_id TEXT NOT NULL,
                PRIMARY KEY (video_id, comment_id)
            );
            CREATE TABLE IF NOT EXISTS video_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                video_id TEXT NOT NULL,
                discovered_count INTEGER NOT NULL,
                exported_count INTEGER NOT NULL,
                skipped_reason TEXT NOT NULL DEFAULT '',
                retry_count INTEGER NOT NULL DEFAULT 0,
                previous_exported_count INTEGER,
                delta_count INTEGER,
                delta_ratio REAL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_video_runs_video_time ON video_runs(video_id, id DESC);
            """
        )
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()

    def upsert_comments(self, rows: list[dict[str, str]], run_id: str) -> tuple[int, int]:
        now = datetime.now().isoformat(timespec="seconds")
        inserted = 0
        updated = 0
        for row in rows:
            exists = self.connection.execute(
                "SELECT 1 FROM comments WHERE video_id = ? AND comment_id = ?",
                (row["video_id"], row["comment_id"]),
            ).fetchone()
            self.connection.execute(
                """
                INSERT INTO comments (
                    video_id, comment_id, nickname, user_id, comment, create_time, like_count, reply_count,
                    first_seen_at, last_seen_at, first_run_id, last_run_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(video_id, comment_id) DO UPDATE SET
                    nickname = excluded.nickname, user_id = excluded.user_id, comment = excluded.comment,
                    create_time = excluded.create_time, like_count = excluded.like_count,
                    reply_count = excluded.reply_count, last_seen_at = excluded.last_seen_at,
                    last_run_id = excluded.last_run_id
                """,
                (
                    row["video_id"], row["comment_id"], row.get("nickname", ""), row.get("user_id", ""),
                    row.get("comment", ""), row.get("create_time", ""), row.get("like_count", ""), row.get("reply_count", ""),
                    now, now, run_id, run_id,
                ),
            )
            inserted += int(exists is None)
            updated += int(exists is not None)
        self.connection.commit()
        return inserted, updated

    def record_video_run(
        self, run_id: str, video_id: str, discovered_count: int, exported_count: int, skipped_reason: str, retry_count: int
    ) -> dict[str, Any]:
        previous = self.connection.execute(
            "SELECT exported_count FROM video_runs WHERE video_id = ? ORDER BY id DESC LIMIT 1", (video_id,)
        ).fetchone()
        previous_count = int(previous["exported_count"]) if previous else None
        delta_count = exported_count - previous_count if previous_count is not None else None
        delta_ratio = (delta_count / previous_count) if previous_count else None
        created_at = datetime.now().isoformat(timespec="seconds")
        self.connection.execute(
            """
            INSERT INTO video_runs (
                run_id, video_id, discovered_count, exported_count, skipped_reason, retry_count,
                previous_exported_count, delta_count, delta_ratio, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (run_id, video_id, discovered_count, exported_count, skipped_reason, retry_count, previous_count, delta_count, delta_ratio, created_at),
        )
        self.connection.commit()
        unstable = bool(previous_count is not None and abs(delta_count or 0) >= 3 and abs(delta_ratio or 0) > 0.20)
        return {
            "run_id": run_id, "video_id": video_id, "discovered_count": discovered_count,
            "exported_count": exported_count, "skipped_reason": skipped_reason, "retry_count": retry_count,
            "previous_exported_count": previous_count if previous_count is not None else "",
            "delta_count": delta_count if delta_count is not None else "",
            "delta_ratio": round(delta_ratio, 4) if delta_ratio is not None else "",
            "quantity_unstable": unstable, "created_at": created_at,
        }
