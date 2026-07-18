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

from state_store import StateStore

APP_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = APP_DIR / "output"
LLM_CONFIG_PATH = APP_DIR / "llm_config.json"
HUMAN_FEEDBACK_PATH = APP_DIR / "human_feedback.csv"
STATE_DB_PATH = APP_DIR / "state.db"
GOVERNANCE_PATH = APP_DIR / "data_governance.json"
LOG_FORMAT = "%(asctime)s | %(levelname)s | %(message)s"
VALID_GRADES = {"A", "B", "C", "D", "X"}
GRADE_SCORE_RANGES = {"A": (71, 100), "B": (45, 70), "C": (20, 44), "D": (0, 19)}

SYSTEM_PROMPT = """你是中国房地产短视频评论的购房意向分析助手。
只根据评论文本判断购房意向，不要臆测用户身份或联系方式。
返回严格 JSON，且不得使用 Markdown：
{
  "intent_score": 0到100的整数,
  "intent_grade": "A|B|C|D|X",
  "intent_stage": "价格咨询|需求了解|看房预约|联系方式|观望|拒绝|无效|无法判断",
  "project_name": "项目名或空字符串",
  "target_district": "意向区域或空字符串",
  "budget_min": null或数字,
  "budget_max": null或数字,
  "bedroom_count": null或整数,
  "down_payment_question": true或false,
  "mortgage_question": true或false,
  "viewing_request": true或false,
  "contact_request": true或false,
  "negative_sentiment": true或false,
  "explicit_not_consider": true或false,
  "ad_or_peer": true或false,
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


class ModelOutputError(RuntimeError):
    """模型成功响应但未遵守结构化输出约束。"""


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


def load_human_feedback_ids() -> set[str]:
    """读取销售已标注的误判评论，供重跑时重新进入人工复核。"""
    feedback_ids: set[str] = set()
    if HUMAN_FEEDBACK_PATH.exists():
        with HUMAN_FEEDBACK_PATH.open(encoding="utf-8-sig", newline="") as file:
            feedback_ids.update({
            str(row.get("comment_id", "")).strip()
            for row in csv.DictReader(file)
            if as_bool(row.get("sales_marked_wrong", False)) and str(row.get("comment_id", "")).strip()
            })
    store = StateStore(STATE_DB_PATH)
    try:
        feedback_ids.update(store.feedback_ids())
    finally:
        store.close()
    LOGGER.info("已读取人工反馈：%s 条（本地 CSV 与数据库合并去重）", len(feedback_ids))
    return feedback_ids


def review_ratio_limit() -> float:
    try:
        return float(json.loads(GOVERNANCE_PATH.read_text(encoding="utf-8")).get("max_review_ratio", 0.2))
    except (OSError, json.JSONDecodeError, ValueError):
        return 0.2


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
        raise ModelOutputError("模型未返回 JSON 对象")
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError as error:
        raise ModelOutputError("模型返回的 JSON 无法解析") from error
    if not isinstance(data, dict):
        raise ModelOutputError("模型响应不是 JSON 对象")
    return data


def as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "是"}
    return bool(value)


def as_optional_number(value: Any) -> int | float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    return None


def call_llm(comment: str, rule_project_aliases: str, base_url: str, api_key: str, model: str) -> dict[str, Any]:
    payload = {
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"评论：{comment}\n规则命中的楼盘简称：{rule_project_aliases or '无'}"},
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
        raise ModelOutputError("模型返回的等级或评分无效")
    return {
        "ai_intent_score": score,
        "ai_intent_grade": grade,
        "ai_intent_stage": str(result.get("intent_stage", "无法判断"))[:40],
        "ai_project_name": str(result.get("project_name", ""))[:80],
        "ai_target_district": str(result.get("target_district", ""))[:80],
        "ai_budget_min": as_optional_number(result.get("budget_min")),
        "ai_budget_max": as_optional_number(result.get("budget_max")),
        "ai_bedroom_count": as_optional_number(result.get("bedroom_count")),
        "ai_down_payment_question": as_bool(result.get("down_payment_question", False)),
        "ai_mortgage_question": as_bool(result.get("mortgage_question", False)),
        "ai_viewing_request": as_bool(result.get("viewing_request", False)),
        "ai_contact_request": as_bool(result.get("contact_request", False)),
        "ai_negative_sentiment": as_bool(result.get("negative_sentiment", False)),
        "ai_explicit_not_consider": as_bool(result.get("explicit_not_consider", False)),
        "ai_ad_or_peer": as_bool(result.get("ad_or_peer", False)),
        "ai_reason": str(result.get("reason", ""))[:120],
        "ai_ambiguous": as_bool(result.get("ambiguous", False)),
        "ai_possible_sarcasm": as_bool(result.get("possible_sarcasm", False)),
        "ai_sensitive_content": as_bool(result.get("sensitive_content", False)),
    }


def is_a_d_reversal(rule_grade: str, ai_grade: str) -> bool:
    return {rule_grade, ai_grade} == {"A", "D"}


def manual_review_reasons(row: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    score = int(row["ai_intent_score"])
    if row["ai_intent_grade"] == "X":
        reasons.append("AI 返回 X，无法可靠判断")
    if as_bool(row.get("ai_output_invalid", False)):
        reasons.append("模型输出不合法")
    if is_a_d_reversal(str(row.get("rule_suggested_grade", "X")), row["ai_intent_grade"]):
        reasons.append("规则判 A 与 AI 判 D 反向冲突")
    if as_bool(row.get("ai_possible_sarcasm", False)) and as_bool(row.get("ai_ambiguous", False)):
        reasons.append("可能反讽且无法判断")
    if row.get("rule_project_aliases") and not row.get("ai_project_name"):
        reasons.append("命中关键楼盘简称但模型缺少项目上下文")
    if 68 <= score <= 74:
        reasons.append("AI 评分处于 A 级边界（68～74）")
    if as_bool(row.get("human_feedback_marked_wrong", False)):
        reasons.append("销售已标注为判断错误")
    return reasons


def export_results(rows: list[dict[str, Any]], source: Path) -> tuple[Path, Path, Path]:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    all_json = OUTPUT_DIR / f"ai_intention_rated_{stamp}.json"
    all_csv = OUTPUT_DIR / f"ai_intention_rated_{stamp}.csv"
    review_csv = OUTPUT_DIR / f"manual_review_queue_{stamp}.csv"
    fields = [
        "video_id", "comment_id", "nickname", "user_id", "comment", "create_time", "rule_suggested_grade", "rule_project_aliases", "rule_reason",
        "ai_intent_score", "ai_intent_grade", "ai_intent_stage", "ai_project_name", "ai_target_district",
        "ai_budget_min", "ai_budget_max", "ai_bedroom_count", "ai_down_payment_question", "ai_mortgage_question",
        "ai_viewing_request", "ai_contact_request", "ai_negative_sentiment", "ai_explicit_not_consider", "ai_ad_or_peer",
        "ai_reason", "ai_ambiguous", "ai_possible_sarcasm",
        "ai_sensitive_content", "ai_output_invalid", "human_feedback_marked_wrong", "needs_manual_review", "manual_review_reasons", "ai_source_file",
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
    review_ratio = len(review_rows) / len(rows) if rows else 0.0
    LOGGER.info("AI 评级完成：来源=%s，总计=%s，A=%s，B=%s，C=%s，D=%s，X=%s，人工复核=%s，review_ratio=%.1f%%", source.name, len(rows), counts["A"], counts["B"], counts["C"], counts["D"], counts["X"], len(review_rows), review_ratio * 100)
    limit = review_ratio_limit()
    if review_ratio > limit:
        LOGGER.warning("AI 人工复核比例 %.1f%% 超过 %.1f%%；按当前策略继续导出并入队", review_ratio * 100, limit * 100)
    store = StateStore(STATE_DB_PATH)
    try:
        store.upsert_ai_ratings(rows)
    finally:
        store.close()
    LOGGER.info("AI 评级已同步到状态台账：%s 条", len(rows))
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
    feedback_ids = load_human_feedback_ids()
    LOGGER.info("已加载 %s 条销售误判反馈", len(feedback_ids))
    LOGGER.info("开始 AI 语义评级：%s 条评论，模型=%s", len(rows), model)
    for index, row in enumerate(rows, start=1):
        comment_id = row.get("comment_id", "unknown")
        row["human_feedback_marked_wrong"] = str(comment_id) in feedback_ids
        if as_bool(row.get("rule_hard_invalid", False)):
            row.update({
                "ai_intent_score": 0, "ai_intent_grade": "D", "ai_intent_stage": "无效",
                "ai_project_name": "", "ai_target_district": "", "ai_budget_min": None, "ai_budget_max": None,
                "ai_bedroom_count": None, "ai_down_payment_question": False, "ai_mortgage_question": False,
                "ai_viewing_request": False, "ai_contact_request": False, "ai_negative_sentiment": False,
                "ai_explicit_not_consider": as_bool(row.get("explicit_not_consider", False)), "ai_ad_or_peer": as_bool(row.get("ad_or_peer", False)),
                "ai_reason": "规则层硬性拦截，无需模型分析", "ai_ambiguous": False, "ai_possible_sarcasm": False, "ai_sensitive_content": False, "ai_output_invalid": False,
            })
            LOGGER.info("AI 跳过 %s/%s，评论ID=%s，规则层硬性无效", index, len(rows), comment_id)
        else:
            try:
                row.update(call_llm(str(row.get("comment", "")), str(row.get("rule_project_aliases", "")), base_url, api_key, model))
            except AuthenticationError:
                LOGGER.critical("模型鉴权失败，已停止 AI 评级；请检查 llm_config.json 的 api_key 和 base_url")
                raise
            except ModelOutputError as error:
                LOGGER.error("评论 %s 的模型输出不合法：%s", comment_id, error)
                row.update({
                    "ai_intent_score": 50, "ai_intent_grade": "X", "ai_intent_stage": "无法判断", "ai_project_name": "", "ai_target_district": "",
                    "ai_budget_min": None, "ai_budget_max": None, "ai_bedroom_count": None, "ai_down_payment_question": False,
                    "ai_mortgage_question": False, "ai_viewing_request": False, "ai_contact_request": False, "ai_negative_sentiment": False,
                    "ai_explicit_not_consider": False, "ai_ad_or_peer": False, "ai_reason": "模型输出不合法",
                    "ai_ambiguous": True, "ai_possible_sarcasm": False, "ai_sensitive_content": False, "ai_output_invalid": True,
                })
            except Exception as error:
                LOGGER.error("评论 %s 的模型分析失败：%s", comment_id, error)
                row.update({
                    "ai_intent_score": 50, "ai_intent_grade": "X", "ai_intent_stage": "无法判断", "ai_project_name": "", "ai_target_district": "",
                    "ai_budget_min": None, "ai_budget_max": None, "ai_bedroom_count": None, "ai_down_payment_question": False,
                    "ai_mortgage_question": False, "ai_viewing_request": False, "ai_contact_request": False, "ai_negative_sentiment": False,
                    "ai_explicit_not_consider": False, "ai_ad_or_peer": False, "ai_reason": "模型调用失败",
                    "ai_ambiguous": True, "ai_possible_sarcasm": False, "ai_sensitive_content": False, "ai_output_invalid": False,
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
