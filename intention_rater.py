"""第一层：从购房评论中提取确定性规则特征。"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any


APP_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = APP_DIR / "output"
PROJECT_ALIASES_PATH = APP_DIR / "project_aliases.json"
LOG_FORMAT = "%(asctime)s | %(levelname)s | %(message)s"

FEATURE_KEYWORDS = {
    "asks_price": ("多少钱", "价格", "房价", "总价", "单价", "优惠", "折扣"),
    "asks_viewing": ("预约看房", "想看房", "带看", "看房"),
    "asks_location": ("在哪里", "地址", "位置", "售楼处", "哪个区", "附近"),
    "mentions_budget": ("预算", "万以内", "万左右", "首付", "总价"),
    "down_payment_question": ("首付",),
    "mortgage_question": ("月供", "贷款", "按揭"),
    "mentions_layout": ("三房", "两房", "一房", "四房", "几室", "户型", "面积"),
    "mentions_facility": ("地铁", "学区", "现房", "交付", "产权", "物业", "停车"),
    "contact_request": ("联系方式", "怎么联系", "留个电话", "留个微信", "电话", "微信"),
    "purchase_action": ("怎么买", "怎么购买", "怎么卖", "怎么卖的", "如何购买", "下单", "认筹", "交定金"),
    "negative_question": ("骗人", "假的", "套路", "不靠谱", "太贵", "坑"),
    "explicit_not_consider": ("不考虑", "不买了", "不想买", "算了", "买不起"),
    "ad_or_peer": ("加微信", "兼职", "赚钱", "互关", "同业", "同行", "引流"),
}
INVALID_WORDS = ("哈哈", "路过", "打卡", "垃圾", "滚", "傻", "妈的", "操", "sb", "666")


def setup_logging() -> logging.Logger:
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt="%Y-%m-%d %H:%M:%S")
    return logging.getLogger("intention_rater")


LOGGER = setup_logging()


def normalized(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or "")).lower()


def is_emoji_or_punctuation_only(text: str) -> bool:
    return not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", text)


def load_project_aliases() -> tuple[str, ...]:
    """读取业务方维护的楼盘简称，避免写死在代码中。"""
    try:
        data = json.loads(PROJECT_ALIASES_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(f"楼盘简称配置无效：{PROJECT_ALIASES_PATH}") from error
    aliases = data.get("aliases", []) if isinstance(data, dict) else []
    if not isinstance(aliases, list) or not all(isinstance(alias, str) for alias in aliases):
        raise RuntimeError("project_aliases.json 的 aliases 必须是字符串数组")
    return tuple(alias.strip() for alias in aliases if alias.strip())


def extract_rule_features(comment: Any, project_aliases: tuple[str, ...] = ()) -> dict[str, Any]:
    """规则层只产出可审阅特征；仅无效/广告内容会被硬性拦截。"""
    raw_text = str(comment or "").strip()
    text = normalized(raw_text)
    features = {name: any(keyword in text for keyword in keywords) for name, keywords in FEATURE_KEYWORDS.items()}
    invalid_reason = ""
    if not text or is_emoji_or_punctuation_only(raw_text):
        invalid_reason = "空白、表情或标点内容"
    else:
        matched_invalid = next((word for word in INVALID_WORDS if word in text), "")
        if matched_invalid:
            invalid_reason = f"命中无效词：{matched_invalid}"
    hard_invalid = bool(invalid_reason or features["ad_or_peer"])
    matched_aliases = [alias for alias in project_aliases if alias.lower() in text]
    if hard_invalid:
        suggested_grade, reason = "D", invalid_reason or "命中广告或同行引流特征"
    elif features["asks_viewing"] or features["contact_request"] or features["purchase_action"]:
        suggested_grade, reason = "A", "命中明确购房行动特征"
    elif any(features[name] for name in ("asks_price", "mentions_budget", "down_payment_question", "mortgage_question", "asks_location")):
        suggested_grade, reason = "B", "命中购房咨询特征"
    elif any(features[name] for name in ("mentions_layout", "mentions_facility")):
        suggested_grade, reason = "C", "命中购房偏好特征"
    else:
        suggested_grade, reason = "X", "未命中确定性购房特征"
    return {
        **features,
        "rule_hard_invalid": hard_invalid,
        "rule_project_aliases": "；".join(matched_aliases),
        "rule_suggested_grade": suggested_grade,
        "rule_reason": reason,
    }


def load_rows(input_path: Path) -> list[dict[str, Any]]:
    if input_path.suffix.lower() == ".json":
        data = json.loads(input_path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("JSON 顶层必须是评论数组")
        return [dict(row) for row in data if isinstance(row, dict)]
    if input_path.suffix.lower() == ".csv":
        with input_path.open(encoding="utf-8-sig", newline="") as file:
            return list(csv.DictReader(file))
    raise ValueError("只支持 JSON 或 CSV 评论文件")


def latest_comment_file() -> Path:
    files = sorted(OUTPUT_DIR.glob("douyin_comments_*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    if not files:
        raise FileNotFoundError("output 目录中没有 douyin_comments_*.json 评论文件")
    return files[0]


def export_ratings(rows: list[dict[str, Any]], source_path: Path) -> tuple[Path, Path]:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    json_path = OUTPUT_DIR / f"intention_rated_{stamp}.json"
    csv_path = OUTPUT_DIR / f"intention_rated_{stamp}.csv"
    json_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    base_fields = ["video_id", "comment_id", "nickname", "user_id", "comment", "create_time"]
    feature_fields = [*FEATURE_KEYWORDS, "rule_hard_invalid", "rule_project_aliases", "rule_suggested_grade", "rule_reason", "source_file"]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=[*base_fields, *feature_fields], extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    counts = Counter(row["rule_suggested_grade"] for row in rows)
    LOGGER.info("规则特征提取完成：来源=%s，总计=%s，A信号=%s，B信号=%s，C信号=%s，硬拦截D=%s，X=%s", source_path.name, len(rows), counts["A"], counts["B"], counts["C"], counts["D"], counts["X"])
    LOGGER.info("已导出：JSON=%s，CSV=%s", json_path, csv_path)
    return json_path, csv_path


def main() -> None:
    parser = argparse.ArgumentParser(description="提取抖音评论中的确定性购房特征")
    parser.add_argument("input_file", nargs="?", type=Path, help="评论 JSON 或 CSV；不填则读取 output 中最新 JSON")
    args = parser.parse_args()
    source_path = args.input_file or latest_comment_file()
    if not source_path.is_absolute():
        source_path = (Path.cwd() / source_path).resolve()
    rows = load_rows(source_path)
    project_aliases = load_project_aliases()
    LOGGER.info("已加载 %s 个楼盘简称", len(project_aliases))
    LOGGER.info("开始规则特征提取：%s 条评论，文件=%s", len(rows), source_path)
    for row in rows:
        row.update(extract_rule_features(row.get("comment", ""), project_aliases))
        row["source_file"] = source_path.name
    export_ratings(rows, source_path)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        LOGGER.exception("规则特征程序异常：%s", error)
        sys.exit(1)
