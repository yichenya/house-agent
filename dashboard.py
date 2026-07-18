"""本地客户试点看板：查看采集、线索、复核和质量指标。"""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path

import streamlit as st


APP_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = APP_DIR / "output"
STATE_DB_PATH = APP_DIR / "state.db"
FEEDBACK_PATH = APP_DIR / "human_feedback.csv"
GOVERNANCE_PATH = APP_DIR / "data_governance.json"


def newest(pattern: str) -> Path | None:
    files = list(OUTPUT_DIR.glob(pattern))
    return max(files, key=lambda path: path.stat().st_mtime) if files else None


def read_csv(path: Path | None) -> list[dict[str, str]]:
    if not path:
        return []
    with path.open(encoding="utf-8-sig", newline="") as file:
        return list(csv.DictReader(file))


def database_counts() -> tuple[int, int]:
    if not STATE_DB_PATH.exists():
        return 0, 0
    connection = sqlite3.connect(STATE_DB_PATH)
    comments = connection.execute("SELECT COUNT(*) FROM comments").fetchone()[0]
    videos = connection.execute("SELECT COUNT(DISTINCT video_id) FROM video_runs").fetchone()[0]
    connection.close()
    return int(comments), int(videos)


def review_ratio(rows: list[dict[str, str]]) -> float:
    if not rows:
        return 0.0
    return sum(str(row.get("needs_manual_review", "")).lower() == "true" for row in rows) / len(rows)


def save_feedback(comment_id: str, corrected_grade: str, note: str) -> None:
    rows = read_csv(FEEDBACK_PATH)
    row = {"comment_id": comment_id, "sales_marked_wrong": "true", "corrected_grade": corrected_grade, "note": note}
    rows = [item for item in rows if item.get("comment_id") != comment_id]
    rows.append(row)
    with FEEDBACK_PATH.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(row))
        writer.writeheader()
        writer.writerows(rows)


st.set_page_config(page_title="购房评论线索试点", layout="wide")
st.title("购房评论线索试点看板")
st.caption("本地运行。采集完成后依次执行规则、AI 和客户评分脚本，再在此查看结果。")

comments, videos = database_counts()
latest_ai = newest("ai_intention_rated_*.csv")
latest_leads = newest("customer_leads_*.csv")
latest_stats = newest("collection_video_stats_*.csv")
ai_rows = read_csv(latest_ai)
lead_rows = read_csv(latest_leads)
stat_rows = read_csv(latest_stats)

left, middle, right, extra = st.columns(4)
left.metric("台账唯一评论", comments)
middle.metric("已采集作品", videos)
right.metric("AI 评论复核比例", f"{review_ratio(ai_rows):.1%}")
extra.metric("客户复核比例", f"{review_ratio(lead_rows):.1%}")

overview, reviews, operations, quality, governance = st.tabs(["结果总览", "人工复核", "采集运维", "质量验收", "数据治理"])

with overview:
    st.subheader("客户线索")
    if lead_rows:
        st.dataframe(lead_rows, use_container_width=True, hide_index=True)
    else:
        st.info("尚未生成客户评分。请先运行 lead_scorer.py。")
    st.subheader("AI 评论评级")
    if ai_rows:
        st.dataframe(ai_rows, use_container_width=True, hide_index=True)
    else:
        st.info("尚未生成 AI 评级，或 AI 接口尚未成功调用。")

with reviews:
    review_path = newest("manual_review_queue_*.csv")
    review_rows = read_csv(review_path)
    if review_rows:
        st.dataframe(review_rows, use_container_width=True, hide_index=True)
    else:
        st.info("当前没有评论级人工复核数据。")
    st.subheader("销售纠正反馈")
    with st.form("feedback_form"):
        comment_id = st.text_input("评论 ID")
        corrected_grade = st.selectbox("修正等级", ["A", "B", "C", "D", "X"])
        note = st.text_area("纠正说明")
        if st.form_submit_button("保存反馈"):
            if comment_id.strip():
                save_feedback(comment_id.strip(), corrected_grade, note.strip())
                st.success("反馈已保存；重新运行 ai_intention_rater.py 后会进入复核逻辑。")
            else:
                st.error("请填写评论 ID。")

with operations:
    st.subheader("最近一次视频采集统计")
    if stat_rows:
        st.dataframe(stat_rows, use_container_width=True, hide_index=True)
        unstable = [row for row in stat_rows if str(row.get("quantity_unstable", "")).lower() == "true"]
        if unstable:
            st.warning(f"发现 {len(unstable)} 个作品的评论量较上次变化超过阈值。")
    else:
        st.info("尚未生成视频采集统计。")
    st.code("python douyin_comment_exporter.py\npython intention_rater.py\npython ai_intention_rater.py\npython lead_scorer.py", language="powershell")

with quality:
    report_path = newest("quality_report_*.json")
    if report_path:
        report = json.loads(report_path.read_text(encoding="utf-8"))
        st.json(report)
    else:
        st.info("请补充 evaluation_labels.csv 的人工标注样本后运行 quality_check.py。")
    st.code("python quality_check.py", language="powershell")

with governance:
    config = json.loads(GOVERNANCE_PATH.read_text(encoding="utf-8"))
    st.json(config)
    st.warning("上线前需由客户确认数据处理依据、授权范围、保留期限、访问人员和删除请求处理流程。")
    st.code("python purge_data.py", language="powershell")
