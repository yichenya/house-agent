"""按 data_governance.json 的保留期限清理历史输出与 SQLite 评论台账。"""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path


APP_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = APP_DIR / "output"
STATE_DB_PATH = APP_DIR / "state.db"
CONFIG_PATH = APP_DIR / "data_governance.json"
LOG_FORMAT = "%(asctime)s | %(levelname)s | %(message)s"
logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt="%Y-%m-%d %H:%M:%S")
LOGGER = logging.getLogger("purge_data")


def main() -> None:
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    days = int(config["retention_days"])
    if days < 1:
        raise ValueError("retention_days 必须大于 0")
    cutoff = datetime.now() - timedelta(days=days)
    removed_files = 0
    for path in OUTPUT_DIR.glob("*"):
        if path.is_file() and datetime.fromtimestamp(path.stat().st_mtime) < cutoff:
            path.unlink()
            removed_files += 1
    removed_rows = 0
    if STATE_DB_PATH.exists():
        connection = sqlite3.connect(STATE_DB_PATH)
        cursor = connection.execute("DELETE FROM comments WHERE last_seen_at < ?", (cutoff.isoformat(timespec="seconds"),))
        removed_rows = cursor.rowcount
        connection.execute("DELETE FROM video_runs WHERE created_at < ?", (cutoff.isoformat(timespec="seconds"),))
        connection.commit()
        connection.close()
    LOGGER.info("已按 %s 天保留策略清理：输出文件=%s，评论台账记录=%s", days, removed_files, removed_rows)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        LOGGER.exception("数据清理异常：%s", error)
        sys.exit(1)
