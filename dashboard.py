"""本地客户试点看板：查看采集、线索、复核和质量指标。"""

from __future__ import annotations

import csv
import json
import os
from pathlib import Path

import streamlit as st

from state_store import StateStore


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
    store = StateStore(STATE_DB_PATH)
    try:
        return store.counts()
    finally:
        store.close()


def database_snapshot() -> tuple[int, int, list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]]:
    """云端优先读取 PostgreSQL；本地 SQLite 也可使用相同接口。"""
    store = StateStore(STATE_DB_PATH)
    try:
        comments, videos = store.counts()
        return comments, videos, store.ai_ratings(), store.customer_leads(), store.latest_video_runs()
    finally:
        store.close()


def review_ratio(rows: list[dict[str, str]]) -> float:
    if not rows:
        return 0.0
    return sum(str(row.get("needs_manual_review", "")).lower() == "true" for row in rows) / len(rows)


def save_feedback(comment_id: str, corrected_grade: str, note: str) -> None:
    store = StateStore(STATE_DB_PATH)
    try:
        store.save_feedback(comment_id, corrected_grade, note)
    finally:
        store.close()
    rows = read_csv(FEEDBACK_PATH)
    row = {"comment_id": comment_id, "sales_marked_wrong": "true", "corrected_grade": corrected_grade, "note": note}
    rows = [item for item in rows if item.get("comment_id") != comment_id]
    rows.append(row)
    with FEEDBACK_PATH.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(row))
        writer.writeheader()
        writer.writerows(rows)


st.set_page_config(page_title="购房评论线索试点", layout="wide")
if "DATABASE_URL" in st.secrets:
    os.environ["DATABASE_URL"] = str(st.secrets["DATABASE_URL"])
st.title("购房评论线索试点看板")
st.caption("云端模式读取 Supabase 台账；采集与浏览器登录仍在本地电脑执行。")

comments, videos, db_ai_rows, db_lead_rows, db_stat_rows = database_snapshot()
latest_ai = newest("ai_intention_rated_*.csv")
latest_leads = newest("customer_leads_*.csv")
latest_stats = newest("collection_video_stats_*.csv")
ai_rows = db_ai_rows or read_csv(latest_ai)
lead_rows = db_lead_rows or read_csv(latest_leads)
stat_rows = db_stat_rows or read_csv(latest_stats)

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
    review_rows = [row for row in ai_rows if str(row.get("needs_manual_review", "")).lower() == "true"]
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
                st.success("反馈已同步到数据库；重新运行 ai_intention_rater.py 后会进入复核逻辑。")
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
