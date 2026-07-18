"""用人工标注集评估规则层的明显询价识别能力。"""

from __future__ import annotations

import csv
import json
import logging
import sys
from datetime import datetime
from pathlib import Path

from intention_rater import extract_rule_features, load_project_aliases


APP_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = APP_DIR / "output"
LABELS_PATH = APP_DIR / "evaluation_labels.csv"
GOVERNANCE_PATH = APP_DIR / "data_governance.json"
LOG_FORMAT = "%(asctime)s | %(levelname)s | %(message)s"
LOGGER = logging.getLogger("quality_check")
logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt="%Y-%m-%d %H:%M:%S")


def as_bool(value: str) -> bool:
    return value.strip().lower() in {"true", "1", "yes", "是"}


def main() -> None:
    with LABELS_PATH.open(encoding="utf-8-sig", newline="") as file:
        labels = list(csv.DictReader(file))
    if not labels:
        raise ValueError("evaluation_labels.csv 没有标注样本")
    aliases = load_project_aliases()
    governance = json.loads(GOVERNANCE_PATH.read_text(encoding="utf-8"))
    true_positive = false_positive = false_negative = true_negative = 0
    rows = []
    for row in labels:
        features = extract_rule_features(row["comment"], aliases)
        predicted = any(features[name] for name in ("asks_price", "asks_viewing", "asks_location", "mentions_budget", "contact_request", "purchase_action")) and not features["rule_hard_invalid"]
        expected = as_bool(row["expected_is_inquiry"])
        if predicted and expected:
            true_positive += 1
        elif predicted and not expected:
            false_positive += 1
        elif not predicted and expected:
            false_negative += 1
        else:
            true_negative += 1
        rows.append({**row, "predicted_is_inquiry": predicted, "rule_suggested_grade": features["rule_suggested_grade"], "rule_reason": features["rule_reason"]})
    precision = true_positive / (true_positive + false_positive) if true_positive + false_positive else 0.0
    recall = true_positive / (true_positive + false_negative) if true_positive + false_negative else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    OUTPUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    report = {"samples": len(labels), "true_positive": true_positive, "false_positive": false_positive, "false_negative": false_negative, "true_negative": true_negative, "precision": round(precision, 4), "recall": round(recall, 4), "f1": round(f1, 4)}
    report_path = OUTPUT_DIR / f"quality_report_{stamp}.json"
    detail_path = OUTPUT_DIR / f"quality_report_{stamp}.csv"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    with detail_path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    LOGGER.info("质量评估完成：样本=%s，询价准确率=%.1f%%，召回率=%.1f%%，F1=%.1f%%", len(labels), precision * 100, recall * 100, f1 * 100)
    minimum_recall = float(governance.get("min_inquiry_recall", 0.9))
    if recall < minimum_recall:
        LOGGER.warning("询价召回率 %.1f%% 未达到目标 %.1f%%；请补充规则或优化模型", recall * 100, minimum_recall * 100)
    LOGGER.info("报告：%s，明细：%s", report_path, detail_path)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        LOGGER.exception("质量评估异常：%s", error)
        sys.exit(1)
