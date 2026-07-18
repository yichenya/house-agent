"""第三层：按客户聚合 AI 与规则信号，输出最终购房线索评级。"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from state_store import StateStore


APP_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = APP_DIR / "output"
STATE_DB_PATH = APP_DIR / "state.db"
GOVERNANCE_PATH = APP_DIR / "data_governance.json"
LOG_FORMAT = "%(asctime)s | %(levelname)s | %(message)s"
BEHAVIOR_POINTS = {
    "asks_price": 20,
    "down_payment_or_mortgage": 20,
    "mentions_budget": 20,
    "mentions_layout": 15,
    "asks_location": 10,
    "contact_request": 25,
    "viewing_request": 35,
    "continuous_comment": 10,
}


def setup_logging() -> logging.Logger:
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt="%Y-%m-%d %H:%M:%S")
    return logging.getLogger("lead_scorer")


LOGGER = setup_logging()


def as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "是"}
    return bool(value)


def review_ratio_limit() -> float:
    try:
        return float(json.loads(GOVERNANCE_PATH.read_text(encoding="utf-8")).get("max_review_ratio", 0.2))
    except (OSError, json.JSONDecodeError, ValueError):
        return 0.2


def latest_ai_file() -> Path:
    files = sorted(OUTPUT_DIR.glob("ai_intention_rated_*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    if not files:
        raise FileNotFoundError("请先运行 ai_intention_rater.py，生成第二层 AI 结果")
    return files[0]


def parse_comment_time(value: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(str(value)), tz=timezone.utc).astimezone()
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def score_to_grade(score: float) -> str:
    if score >= 75:
        return "A"
    if score >= 50:
        return "B"
    if score >= 25:
        return "C"
    return "D"


def customer_key(row: dict[str, Any]) -> str:
    """缺失 user_id 时不把不同匿名评论误合并。"""
    user_id = str(row.get("user_id") or "").strip()
    return user_id or f"anonymous:{row.get('comment_id', 'unknown')}"


def any_signal(rows: list[dict[str, Any]], *names: str) -> bool:
    return any(as_bool(row.get(name, False)) for row in rows for name in names)


def build_lead(user_id: str, rows: list[dict[str, Any]], source_name: str) -> dict[str, Any]:
    hard_invalid = any_signal(rows, "rule_hard_invalid", "ai_ad_or_peer")
    max_ai_score = max(int(row.get("ai_intent_score", 0) or 0) for row in rows)
    actions: list[str] = []
    behavior_raw = 0

    def add_signal(name: str, present: bool) -> None:
        nonlocal behavior_raw
        if present:
            behavior_raw += BEHAVIOR_POINTS[name]
            actions.append(name)

    add_signal("asks_price", any_signal(rows, "asks_price"))
    add_signal("down_payment_or_mortgage", any_signal(rows, "down_payment_question", "mortgage_question", "ai_down_payment_question", "ai_mortgage_question"))
    add_signal("mentions_budget", any_signal(rows, "mentions_budget") or any(row.get("ai_budget_min") is not None or row.get("ai_budget_max") is not None for row in rows))
    add_signal("mentions_layout", any_signal(rows, "mentions_layout") or any(row.get("ai_bedroom_count") is not None for row in rows))
    add_signal("asks_location", any_signal(rows, "asks_location") or any(bool(row.get("ai_target_district")) for row in rows))
    add_signal("contact_request", any_signal(rows, "contact_request", "ai_contact_request"))
    add_signal("viewing_request", any_signal(rows, "asks_viewing", "ai_viewing_request"))
    if len(rows) >= 2:
        add_signal("continuous_comment", True)

    latest_time = max((parse_comment_time(row.get("create_time")) for row in rows), default=None)
    recent_7_days = bool(latest_time and (datetime.now().astimezone() - latest_time).days <= 7)
    explicit_not_consider = any_signal(rows, "explicit_not_consider", "ai_explicit_not_consider")
    negative_sentiment = any_signal(rows, "negative_question", "ai_negative_sentiment")
    behavior_score = min(100, behavior_raw)
    recency_score = 100 if recent_7_days else 0
    lead_score = max(0, min(100, round(max_ai_score * 0.60 + behavior_score * 0.25 + recency_score * 0.15 - (40 if explicit_not_consider else 0))))
    grade = "D" if hard_invalid else score_to_grade(lead_score)
    review_reasons: list[str] = []
    for row in rows:
        if as_bool(row.get("needs_manual_review", False)):
            review_reasons.extend(filter(None, str(row.get("manual_review_reasons", "")).split("；")))
    if 68 <= lead_score <= 74 and not hard_invalid:
        review_reasons.append("客户综合评分处于 A 级边界（68～74）")
    review_reasons = list(dict.fromkeys(review_reasons))
    latest_comment = max(rows, key=lambda row: int(str(row.get("create_time") or 0).isdigit() and row.get("create_time") or 0))
    return {
        "user_id": user_id,
        "nickname": latest_comment.get("nickname", ""),
        "comment_count": len(rows),
        "latest_comment_time": latest_time.isoformat() if latest_time else "",
        "max_ai_intent_score": max_ai_score,
        "behavior_raw_points": behavior_raw,
        "behavior_score": behavior_score,
        "recent_7_days": recent_7_days,
        "explicit_not_consider": explicit_not_consider,
        "negative_sentiment": negative_sentiment,
        "hard_invalid": hard_invalid,
        "behavior_signals": "；".join(actions),
        "lead_score": lead_score,
        "final_grade": grade,
        "needs_manual_review": bool(review_reasons),
        "manual_review_reasons": "；".join(review_reasons),
        "latest_comment": latest_comment.get("comment", ""),
        "source_file": source_name,
    }


def export_leads(leads: list[dict[str, Any]], source: Path) -> tuple[Path, Path]:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path = OUTPUT_DIR / f"customer_leads_{stamp}.csv"
    review_path = OUTPUT_DIR / f"customer_manual_review_queue_{stamp}.csv"
    fields = [
        "user_id", "nickname", "comment_count", "latest_comment_time", "max_ai_intent_score", "behavior_raw_points",
        "behavior_score", "recent_7_days", "explicit_not_consider", "negative_sentiment", "hard_invalid", "behavior_signals",
        "lead_score", "final_grade", "needs_manual_review", "manual_review_reasons", "latest_comment", "source_file",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(leads)
    review_rows = [lead for lead in leads if lead["needs_manual_review"]]
    with review_path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(review_rows)
    counts = Counter(lead["final_grade"] for lead in leads)
    review_ratio = len(review_rows) / len(leads) if leads else 0.0
    LOGGER.info("客户综合评级完成：客户=%s，A=%s，B=%s，C=%s，D=%s，人工复核=%s，review_ratio=%.1f%%", len(leads), counts["A"], counts["B"], counts["C"], counts["D"], len(review_rows), review_ratio * 100)
    limit = review_ratio_limit()
    if review_ratio > limit:
        LOGGER.warning("客户人工复核比例 %.1f%% 超过 %.1f%%；按当前策略继续导出并入队", review_ratio * 100, limit * 100)
    store = StateStore(STATE_DB_PATH)
    try:
        store.upsert_customer_leads(leads)
    finally:
        store.close()
    LOGGER.info("客户评分已同步到状态台账：%s 位客户", len(leads))
    LOGGER.info("已导出：客户评级=%s，人工复核=%s", csv_path, review_path)
    return csv_path, review_path


def main() -> None:
    parser = argparse.ArgumentParser(description="按客户聚合购房线索评分")
    parser.add_argument("input_file", nargs="?", type=Path, help="第二层 ai_intention_rated JSON；不填则读取最新文件")
    args = parser.parse_args()
    source = args.input_file or latest_ai_file()
    if not source.is_absolute():
        source = (Path.cwd() / source).resolve()
    rows = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        raise ValueError("第二层结果必须是 JSON 数组")
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if isinstance(row, dict):
            grouped[customer_key(row)].append(row)
    LOGGER.info("开始客户综合评级：评论=%s，客户=%s，文件=%s", len(rows), len(grouped), source)
    leads = sorted((build_lead(user_id, comments, source.name) for user_id, comments in grouped.items()), key=lambda lead: lead["lead_score"], reverse=True)
    export_leads(leads, source)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        LOGGER.exception("客户综合评级程序异常：%s", error)
        sys.exit(1)
