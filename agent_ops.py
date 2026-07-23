"""供 OpenClaw 调用的受控业务入口，不执行用户提供的任意 Shell 命令。"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from state_store import StateStore


APP_DIR = Path(__file__).resolve().parent
STATE_DB_PATH = APP_DIR / "state.db"
LOG_FORMAT = "%(asctime)s | %(levelname)s | %(message)s"
logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt="%Y-%m-%d %H:%M:%S")
LOGGER = logging.getLogger("house_agent_ops")


def run_script(script_name: str) -> None:
    """仅运行项目内固定脚本，且继承当前虚拟环境解释器。"""
    script_path = APP_DIR / script_name
    LOGGER.info("开始执行受控任务：%s", script_name)
    subprocess.run([sys.executable, str(script_path)], cwd=APP_DIR, check=True)
    LOGGER.info("受控任务完成：%s", script_name)


def status_summary(include_leads: bool = False) -> dict[str, Any]:
    store = StateStore(STATE_DB_PATH)
    try:
        comment_count, video_count = store.counts()
        ai_rows = store.ai_ratings()
        leads = store.customer_leads()
    finally:
        store.close()
    grades = Counter(str(row.get("ai_intent_grade", "X")) for row in ai_rows)
    review_count = sum(str(row.get("needs_manual_review", "")).lower() == "true" for row in ai_rows)
    result: dict[str, Any] = {
        "unique_comments": comment_count,
        "videos": video_count,
        "ai_ratings": len(ai_rows),
        "ai_grade_counts": dict(grades),
        "manual_review_count": review_count,
        "manual_review_ratio": round(review_count / len(ai_rows), 4) if ai_rows else 0.0,
        "customer_leads": len(leads),
        "a_grade_leads": sum(str(row.get("final_grade", "")) == "A" for row in leads),
        "b_grade_leads": sum(str(row.get("final_grade", "")) == "B" for row in leads),
    }
    if include_leads:
        result["top_leads"] = [
            {
                "lead_score": row.get("lead_score", 0),
                "final_grade": row.get("final_grade", ""),
                "comment_count": row.get("comment_count", 0),
            }
            for row in sorted(leads, key=lambda row: float(row.get("lead_score", 0) or 0), reverse=True)[:10]
        ]
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="OpenClaw 购房线索系统受控操作入口")
    parser.add_argument("action", choices=["status", "daily-report", "rate", "collect"], help="允许的固定业务动作")
    parser.add_argument("--confirm-collection", action="store_true", help="确认启动需要人工登录的抖音采集")
    args = parser.parse_args()

    if args.action == "status":
        print(json.dumps(status_summary(), ensure_ascii=False))
        return
    if args.action == "daily-report":
        print(json.dumps(status_summary(include_leads=True), ensure_ascii=False))
        return
    if args.action == "rate":
        run_script("intention_rater.py")
        run_script("ai_intention_rater.py")
        run_script("lead_scorer.py")
        print(json.dumps(status_summary(include_leads=True), ensure_ascii=False))
        return
    if not args.confirm_collection:
        parser.error("采集会打开抖音浏览器并要求人工登录；仅在用户明确确认后传入 --confirm-collection")
    LOGGER.warning("即将启动抖音采集。请在本机浏览器完成登录，并在运行窗口按 Enter 继续。")
    run_script("douyin_comment_exporter.py")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        LOGGER.error("受控任务失败：退出码=%s", error.returncode)
        raise SystemExit(error.returncode) from error
    except Exception as error:
        LOGGER.exception("受控任务异常：%s", error)
        raise SystemExit(1) from error
