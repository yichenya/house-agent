"""将本机最新采集、AI 评级和客户评分结果一次性同步到云端状态台账。"""

from __future__ import annotations

import csv
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from state_store import StateStore


APP_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = APP_DIR / "output"
STATE_DB_PATH = APP_DIR / "state.db"
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
LOGGER = logging.getLogger("migrate_local_outputs")


def newest(pattern: str) -> Path | None:
    files = list(OUTPUT_DIR.glob(pattern))
    return max(files, key=lambda item: item.stat().st_mtime) if files else None


def read_json_rows(path: Path | None) -> list[dict[str, Any]]:
    if not path:
        return []
    rows = json.loads(path.read_text(encoding="utf-8"))
    return [dict(row) for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def read_csv_rows(path: Path | None) -> list[dict[str, Any]]:
    if not path:
        return []
    with path.open(encoding="utf-8-sig", newline="") as file:
        return list(csv.DictReader(file))


def integer(value: Any) -> int:
    try:
        return int(str(value or 0))
    except ValueError:
        return 0


def main() -> None:
    comments_path = newest("douyin_comments_*.json")
    ai_path = newest("ai_intention_rated_*.json")
    leads_path = newest("customer_leads_*.csv")
    stats_path = newest("collection_video_stats_*.csv")
    comments = read_json_rows(comments_path)
    ai_rows = read_json_rows(ai_path)
    lead_rows = read_csv_rows(leads_path)
    stat_rows = read_csv_rows(stats_path)
    if not any((comments, ai_rows, lead_rows, stat_rows)):
        raise FileNotFoundError("output 目录没有可迁移的历史导出文件")
    run_id = f"migration-{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    store = StateStore(STATE_DB_PATH)
    try:
        inserted, updated = store.upsert_comments(comments, run_id)
        for row in stat_rows:
            store.record_video_run(
                run_id, str(row.get("video_id", "")), integer(row.get("discovered_count")),
                integer(row.get("exported_count")), str(row.get("skipped_reason", "")), integer(row.get("retry_count")),
            )
        store.upsert_ai_ratings(ai_rows)
        store.upsert_customer_leads(lead_rows)
    finally:
        store.close()
    LOGGER.info("历史数据迁移完成：评论新增=%s，评论更新=%s，AI评级=%s，客户评分=%s，视频统计=%s", inserted, updated, len(ai_rows), len(lead_rows), len(stat_rows))


if __name__ == "__main__":
    main()
