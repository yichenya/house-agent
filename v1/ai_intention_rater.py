"""第二层 AI 语义评级与第三层人工复核队列。"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import re
import sys
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any


APP_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = APP_DIR / "output"
LLM_CONFIG_PATH = APP_DIR / "llm_config.json"
LOG_FORMAT = "%(asctime)s | %(levelname)s | %(message)s"
VALID_GRADES = {"A", "B", "C", "D", "X"}
GRADE_SCORE_RANGES = {"A": (71, 100), "B": (45, 70), "C": (20, 44), "D": (0, 19)}

SYSTEM_PROMPT = """你是中国房地产短视频评论的购房意向分析助手。
只根据评论文本判断购房意向，不要臆测用户身份或联系方式。
返回严格 JSON，且不得使用 Markdown：
{
  "intent_score": 0到100的整数,
  "intent_grade": "A|B|C|D|X",
  "reason": "不超过40字的中文语义依据",
  "ambiguous": true或false,
  "possible_sarcasm": true或false,
  "sensitive_content": true或false
}
评分参考：A=明确询价、首付月供、地址、联系、预约看房或购房动作；B=咨询适配性、户型、配套或效果；C=喜欢、收藏、以后考虑；D=无关、广告、辱骂或纯表情；X=不能可靠判断。
当文本含讽刺、反问、歧义、政治暴力色情仇恨等敏感内容时，相关布尔值应为 true。"""


def setup_logging() -> logging.Logger:
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt="%Y-%m-%d %H:%M:%S")
    return logging.getLogger("ai_intention_rater")


LOGGER = setup_logging()


class AuthenticationError(RuntimeError):
    """模型服务拒绝认证时中止任务，避免将全部评论误标为 X。"""


def latest_rated_file() -> Path:
    files = sorted(OUTPUT_DIR.glob("intention_rated_*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    if not files:
        raise FileNotFoundError("请先运行 intention_rater.py，生成第一层规则评级结果")
    return files[0]


def load_rows(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("评级 JSON 顶层必须是数组")
    return [dict(row) for row in data if isinstance(row, dict)]


def require_llm_config() -> tuple[str, str, str]:
    if not LLM_CONFIG_PATH.exists():
        raise RuntimeError(f"未找到模型配置文件：{LLM_CONFIG_PATH}")
    try:
        config = json.loads(LLM_CONFIG_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise RuntimeError(f"模型配置文件不是有效 JSON：{LLM_CONFIG_PATH}") from error
    if not isinstance(config, dict):
        raise RuntimeError("模型配置文件必须是 JSON 对象")
    base_url = str(config.get("base_url") or os.getenv("LLM_BASE_URL", "")).rstrip("/")
    api_key = str(config.get("api_key") or os.getenv("LLM_API_KEY", ""))
    model = str(config.get("model") or os.getenv("LLM_MODEL", ""))
    if not all((base_url, api_key, model)):
        raise RuntimeError(f"请填写模型配置文件：{LLM_CONFIG_PATH}")
    if "你的接口地址" in base_url or "请填写" in api_key or "请填写" in model:
        raise RuntimeError(f"请先编辑模型配置文件中的占位内容：{LLM_CONFIG_PATH}")
    LOGGER.info("已读取模型配置文件：%s", LLM_CONFIG_PATH)
    return base_url, api_key, model


def parse_json_object(text: str) -> dict[str, Any]:
    """兼容模型偶尔包裹在代码块中的 JSON 响应。"""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("模型未返回 JSON 对象")
    data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("模型响应不是 JSON 对象")
    return data


def call_llm(comment: str, base_url: str, api_key: str, model: str) -> dict[str, Any]:
    payload = {
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"评论：{comment}"},
        ],
    }
    request = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace").strip()[:300]
        message = f"模型接口 HTTP {error.code}" + (f"：{detail}" if detail else "")
        if error.code in {401, 403}:
            raise AuthenticationError(message) from error
        raise RuntimeError(message) from error
    except urllib.error.URLError as error:
        raise RuntimeError(f"模型接口连接失败：{error.reason}") from error
    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as error:
        raise RuntimeError("模型接口响应格式不符合 Chat Completions 规范") from error
    result = parse_json_object(content)
    grade = str(result.get("intent_grade", "X")).upper()
    score = result.get("intent_score", 50)
    if grade not in VALID_GRADES or not isinstance(score, int) or not 0 <= score <= 100:
        raise ValueError("模型返回的等级或评分无效")
    return {
        "ai_intent_score": score,
        "ai_intent_grade": grade,
        "ai_reason": str(result.get("reason", ""))[:120],
        "ai_ambiguous": bool(result.get("ambiguous", False)),
        "ai_possible_sarcasm": bool(result.get("possible_sarcasm", False)),
        "ai_sensitive_content": bool(result.get("sensitive_content", False)),
    }


def is_short_comment(comment: str) -> bool:
    return len(re.sub(r"\s+", "", comment)) <= 6


def has_rule_conflict(rule_grade: str, ai_grade: str, score: int) -> bool:
    if rule_grade not in GRADE_SCORE_RANGES:
        return False
    low, high = GRADE_SCORE_RANGES[rule_grade]
    return ai_grade != rule_grade or not low <= score <= high


def manual_review_reasons(row: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    score = int(row["ai_intent_score"])
    if 50 <= score <= 70:
        reasons.append("模型评分介于50～70")
    if is_short_comment(str(row.get("comment", ""))):
        reasons.append("评论过短")
    if row["ai_ambiguous"]:
        reasons.append("含义模糊")
    if row["ai_possible_sarcasm"]:
        reasons.append("可能是反讽")
    if row["ai_sensitive_content"]:
        reasons.append("涉及敏感内容")
    if has_rule_conflict(str(row.get("intention_grade", "X")), row["ai_intent_grade"], score):
        reasons.append("模型结果与规则结果冲突")
    return reasons


def export_results(rows: list[dict[str, Any]], source: Path) -> tuple[Path, Path, Path]:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    all_json = OUTPUT_DIR / f"ai_intention_rated_{stamp}.json"
    all_csv = OUTPUT_DIR / f"ai_intention_rated_{stamp}.csv"
    review_csv = OUTPUT_DIR / f"manual_review_queue_{stamp}.csv"
    fields = [
        "video_id", "comment_id", "nickname", "comment", "intention_grade", "intention_reason",
        "ai_intent_score", "ai_intent_grade", "ai_reason", "ai_ambiguous", "ai_possible_sarcasm",
        "ai_sensitive_content", "needs_manual_review", "manual_review_reasons", "ai_source_file",
    ]
    all_json.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    with all_csv.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    review_rows = [row for row in rows if row["needs_manual_review"]]
    with review_csv.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(review_rows)
    counts = Counter(row["ai_intent_grade"] for row in rows)
    LOGGER.info("AI 评级完成：来源=%s，总计=%s，A=%s，B=%s，C=%s，D=%s，X=%s，人工复核=%s", source.name, len(rows), counts["A"], counts["B"], counts["C"], counts["D"], counts["X"], len(review_rows))
    LOGGER.info("已导出：全量=%s，人工复核队列=%s", all_csv, review_csv)
    return all_json, all_csv, review_csv


def main() -> None:
    parser = argparse.ArgumentParser(description="调用大模型进行购房意向语义评级")
    parser.add_argument("input_file", nargs="?", type=Path, help="第一层 intention_rated JSON；不填则使用最新文件")
    args = parser.parse_args()
    source = args.input_file or latest_rated_file()
    if not source.is_absolute():
        source = (Path.cwd() / source).resolve()
    base_url, api_key, model = require_llm_config()
    rows = load_rows(source)
    LOGGER.info("开始 AI 语义评级：%s 条评论，模型=%s", len(rows), model)
    for index, row in enumerate(rows, start=1):
        comment_id = row.get("comment_id", "unknown")
        try:
            row.update(call_llm(str(row.get("comment", "")), base_url, api_key, model))
        except AuthenticationError:
            LOGGER.critical("模型鉴权失败，已停止 AI 评级；请检查 llm_config.json 的 api_key 和 base_url")
            raise
        except Exception as error:
            LOGGER.error("评论 %s 的模型分析失败：%s", comment_id, error)
            row.update({
                "ai_intent_score": 50, "ai_intent_grade": "X", "ai_reason": "模型调用失败",
                "ai_ambiguous": True, "ai_possible_sarcasm": False, "ai_sensitive_content": False,
            })
        reasons = manual_review_reasons(row)
        row["needs_manual_review"] = bool(reasons)
        row["manual_review_reasons"] = "；".join(reasons)
        row["ai_source_file"] = source.name
        LOGGER.info("AI 已处理 %s/%s，评论ID=%s，等级=%s，复核=%s", index, len(rows), comment_id, row["ai_intent_grade"], row["needs_manual_review"])
    export_results(rows, source)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        LOGGER.exception("AI 评级程序异常：%s", error)
        sys.exit(1)
