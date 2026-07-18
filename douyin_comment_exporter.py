"""在用户手动登录抖音后，采集当前视频评论并导出为 JSON/CSV。"""

from __future__ import annotations

import asyncio
import csv
import json
import logging
import re
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from playwright.async_api import Page, Response, async_playwright

from state_store import StateStore


APP_DIR = Path(__file__).resolve().parent
PROFILE_DIR = APP_DIR / "browser_profile"
OUTPUT_DIR = APP_DIR / "output"
STATE_DB_PATH = APP_DIR / "state.db"
LOG_FORMAT = "%(asctime)s | %(levelname)s | %(message)s"
PROFILE_SCROLL_PIXELS = 220
PROFILE_SCROLL_WAIT_MS = 2_200
COMMENT_SCROLL_PIXELS = 160
COMMENT_SCROLL_WAIT_MS = 3_000
VIDEO_LOAD_WAIT_MS = 3_000
COMMENT_RESPONSE_WAIT_MS = 2_500


def setup_logging() -> logging.Logger:
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt="%Y-%m-%d %H:%M:%S")
    return logging.getLogger("douyin_comment_exporter")


LOGGER = setup_logging()


async def async_input(prompt: str) -> str:
    """在线程中等待终端输入，避免阻塞 Playwright 的异步事件循环。"""
    return await asyncio.to_thread(input, prompt)


def normalize_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return re.sub(r"\s+", " ", value).strip()
    return str(value)


def comment_from_raw(raw: dict[str, Any]) -> dict[str, str] | None:
    """将抖音接口中常见的评论对象转换为稳定的导出字段。"""
    comment_id = raw.get("cid") or raw.get("comment_id") or raw.get("id")
    text = raw.get("text") or raw.get("content")
    user = raw.get("user") if isinstance(raw.get("user"), dict) else {}
    nickname = user.get("nickname") or raw.get("nickname") or raw.get("user_name")
    if not comment_id or not text:
        return None
    return {
        "video_id": "",
        "comment_id": normalize_text(comment_id),
        "nickname": normalize_text(nickname),
        "user_id": normalize_text(user.get("uid") or user.get("sec_uid") or raw.get("uid")),
        "comment": normalize_text(text),
        "create_time": normalize_text(raw.get("create_time") or raw.get("createTime")),
        "like_count": normalize_text(raw.get("digg_count") or raw.get("like_count")),
        "reply_count": normalize_text(raw.get("reply_comment_total") or raw.get("reply_count")),
    }


def find_comments(payload: Any) -> list[dict[str, str]]:
    """递归读取评论接口 JSON；只保留同时包含 ID 与文本的对象。"""
    found: list[dict[str, str]] = []
    if isinstance(payload, dict):
        comment = comment_from_raw(payload)
        if comment:
            found.append(comment)
        for value in payload.values():
            found.extend(find_comments(value))
    elif isinstance(payload, list):
        for value in payload:
            found.extend(find_comments(value))
    return found


class CommentCollector:
    def __init__(self) -> None:
        self.comments: dict[str, dict[str, str]] = {}
        self.pending_tasks: set[asyncio.Task[None]] = set()
        self.active_video_id = ""

    def handle_response(self, response: Response) -> None:
        """将接口解析放到受跟踪的后台任务中。"""
        video_id = self.active_video_id
        task = asyncio.create_task(self.observe_response(response, video_id))
        self.pending_tasks.add(task)
        task.add_done_callback(self.pending_tasks.discard)

    async def wait_pending(self) -> None:
        """等待已收到的评论接口响应全部解析，防止导出遗漏末页。"""
        if not self.pending_tasks:
            return
        LOGGER.info("等待 %s 个评论接口解析任务完成", len(self.pending_tasks))
        await asyncio.gather(*list(self.pending_tasks), return_exceptions=True)

    async def observe_response(self, response: Response, video_id: str) -> None:
        url = response.url.lower()
        if "comment" not in url or response.request.resource_type not in {"xhr", "fetch"}:
            return
        try:
            payload = await response.json()
        except Exception:
            return
        before = len(self.comments)
        for comment in find_comments(payload):
            comment["video_id"] = video_id
            self.comments[f"{video_id}:{comment['comment_id']}"] = comment
        added = len(self.comments) - before
        if added:
            LOGGER.info("已从评论接口新增 %s 条，当前去重后共 %s 条", added, len(self.comments))


async def scroll_comment_area(page: Page) -> None:
    """缓慢滚动评论列表，仅在“暂无评论”或“暂时没有更多评论”时结束。"""
    LOGGER.info("开始缓慢滚动评论区")
    index = 0
    while True:
        status = await page.evaluate(
            """(scrollPixels) => {
                const commentList = document.querySelector('[data-e2e="comment-list"]');
                if (!commentList) return 'missing';
                if (commentList.innerText.includes('暂无评论')) return 'empty';
                if (commentList.innerText.includes('暂时没有更多评论')) return 'ended';
                let scrollTarget = commentList;
                while (scrollTarget.parentElement) {
                    const style = getComputedStyle(scrollTarget);
                    if (scrollTarget.scrollHeight > scrollTarget.clientHeight + 80 &&
                        ['auto', 'scroll'].includes(style.overflowY)) break;
                    scrollTarget = scrollTarget.parentElement;
                }
                scrollTarget.scrollBy({ top: scrollPixels, behavior: 'smooth' });
                return 'scrolling';
            }""",
            COMMENT_SCROLL_PIXELS,
        )
        if status == "empty":
            LOGGER.info("当前作品显示“暂无评论”，跳到下一个作品")
            return
        if status == "ended":
            LOGGER.info("页面已显示“暂时没有更多评论”，停止滚动")
            return
        if status == "missing":
            LOGGER.warning("评论列表已不存在，跳到下一个作品")
            return
        await page.wait_for_timeout(COMMENT_SCROLL_WAIT_MS)
        index += 1
        if index and index % 20 == 0:
            LOGGER.info("已滚动 %s 轮，当前已收集 %s 条评论", index, len(COLLECTOR.comments))


async def open_my_profile(page: Page) -> None:
    """点击顶部个人头像，进入登录账号自己的主页。"""
    avatar = page.locator('span[data-e2e="live-avatar"]').first
    await avatar.wait_for(state="visible", timeout=15_000)
    await avatar.click()
    await page.locator('[data-e2e="user-post-list"]').wait_for(state="visible", timeout=15_000)
    LOGGER.info("已进入个人主页：%s", page.url)


async def collect_my_post_urls(page: Page, rounds: int = 160) -> list[str]:
    """慢速滚动个人作品列表，收集视频和图文作品链接。"""
    LOGGER.info("开始加载个人主页的全部作品")
    all_urls: dict[str, None] = {}
    unchanged = 0
    for index in range(rounds):
        result = await page.evaluate(
            """(scrollPixels) => {
                const list = document.querySelector('[data-e2e="user-post-list"]');
                if (!list) return { urls: [], ended: false };
                const urls = [...list.querySelectorAll('a[href*="/video/"], a[href*="/note/"]')]
                    .map(a => new URL(a.getAttribute('href'), location.origin).href);
                const ended = list.innerText.includes('暂时没有更多了');
                let target = list;
                while (target.parentElement) {
                    const style = getComputedStyle(target);
                    if (target.scrollHeight > target.clientHeight + 80 &&
                        ['auto', 'scroll'].includes(style.overflowY)) break;
                    target = target.parentElement;
                }
                target.scrollBy({ top: scrollPixels, behavior: 'smooth' });
                return { urls, ended };
            }""",
            PROFILE_SCROLL_PIXELS,
        )
        before_count = len(all_urls)
        for url in result["urls"]:
            all_urls.setdefault(url, None)
        current_count = len(all_urls)
        if result["ended"]:
            LOGGER.info("个人主页已显示“暂时没有更多了”，共收集到 %s 个作品", current_count)
            return list(all_urls)
        if current_count == before_count:
            unchanged += 1
        else:
            unchanged = 0
        if unchanged >= 15:
            LOGGER.warning("个人作品列表连续 15 轮未新增，按当前 %s 个作品继续", current_count)
            return list(all_urls)
        if index and index % 20 == 0:
            LOGGER.info("已滚动作品列表 %s 轮，累计发现 %s 个作品", index, current_count)
        await page.wait_for_timeout(PROFILE_SCROLL_WAIT_MS)
    LOGGER.warning("作品列表达到最大滚动轮数，累计发现 %s 个作品", len(all_urls))
    return list(all_urls)


async def open_comment_area(page: Page, max_attempts: int = 3) -> tuple[bool, int, str]:
    """打开评论面板并有限重试，返回成功状态、重试数和失败原因。"""
    reason = ""
    for attempt in range(max_attempts):
        if await page.locator('[data-e2e="comment-list"]').count():
            return True, attempt, ""
        clicked = await page.evaluate(
        """() => {
            const selectors = ['.r3vo9FkY', '[aria-label*="评论"]', '[data-e2e="comment-icon"]'];
            for (const selector of selectors) {
                const element = [...document.querySelectorAll(selector)].find(el => {
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                });
                if (element) { element.click(); return true; }
            }
            return false;
        }"""
        )
        if not clicked:
            reason = "未找到评论入口"
        else:
            try:
                await page.locator('[data-e2e="comment-list"]').wait_for(state="visible", timeout=8_000)
                return True, attempt, ""
            except Exception:
                reason = "已点击评论入口，但评论面板未出现"
        if attempt < max_attempts - 1:
            LOGGER.warning("评论入口第 %s 次尝试失败：%s，准备重试", attempt + 1, reason)
            await page.wait_for_timeout(2_000)
    LOGGER.warning("评论入口重试 %s 次后失败：%s", max_attempts - 1, reason)
    return False, max_attempts - 1, reason


async def save_failure_diagnostic(page: Page, video_id: str, reason: str) -> None:
    """保存评论入口失败时的页面证据，便于后续更新选择器。"""
    diagnostic_dir = OUTPUT_DIR / "diagnostics"
    diagnostic_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    screenshot_path = diagnostic_dir / f"{video_id}_{stamp}.png"
    html_path = diagnostic_dir / f"{video_id}_{stamp}.html"
    try:
        await page.screenshot(path=str(screenshot_path), full_page=False)
        html_path.write_text(await page.content(), encoding="utf-8")
        LOGGER.warning("已保存作品 %s 的采集失败诊断：原因=%s，截图=%s，HTML=%s", video_id, reason, screenshot_path, html_path)
    except Exception as error:
        LOGGER.warning("保存作品 %s 的失败诊断时出错：%s", video_id, error)


def export_comments(comments: dict[str, dict[str, str]], state_store: StateStore, run_id: str, video_stats: list[dict[str, Any]]) -> tuple[Path, Path, Path]:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    rows = list(comments.values())
    json_path = OUTPUT_DIR / f"douyin_comments_{stamp}.json"
    csv_path = OUTPUT_DIR / f"douyin_comments_{stamp}.csv"
    json_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    fields = ["video_id", "comment_id", "nickname", "user_id", "comment", "create_time", "like_count", "reply_count"]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    stats_path = OUTPUT_DIR / f"collection_video_stats_{stamp}.csv"
    stat_fields = ["run_id", "video_id", "discovered_count", "exported_count", "skipped_reason", "retry_count", "previous_exported_count", "delta_count", "delta_ratio", "quantity_unstable", "created_at"]
    with stats_path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=stat_fields)
        writer.writeheader()
        writer.writerows(video_stats)
    inserted, updated = state_store.upsert_comments(rows, run_id)
    unstable_count = sum(1 for stat in video_stats if stat["quantity_unstable"])
    LOGGER.info("导出完成：本次=%s 条，台账新增=%s，更新=%s，数量异常视频=%s，JSON=%s，CSV=%s，统计=%s", len(rows), inserted, updated, unstable_count, json_path, csv_path, stats_path)
    return json_path, csv_path, stats_path


COLLECTOR = CommentCollector()


async def main() -> None:
    PROFILE_DIR.mkdir(exist_ok=True)
    state_store = StateStore(STATE_DB_PATH)
    run_id = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}-{uuid.uuid4().hex[:8]}"
    video_stats: list[dict[str, Any]] = []
    try:
        LOGGER.info("启动浏览器；登录信息仅保存在本机目录 %s", PROFILE_DIR)
        async with async_playwright() as playwright:
            context = await playwright.chromium.launch_persistent_context(
                str(PROFILE_DIR), headless=False, viewport={"width": 1440, "height": 960}
            )
            page = context.pages[0] if context.pages else await context.new_page()
            page.on("response", COLLECTOR.handle_response)
            await page.goto("https://www.douyin.com/", wait_until="domcontentloaded")
            await async_input("请在打开的浏览器中手动登录抖音。登录成功后按 Enter 继续…")
            await open_my_profile(page)
            post_urls = await collect_my_post_urls(page)
            if not post_urls:
                LOGGER.error("个人主页未发现作品链接，程序结束")
                await context.close()
                return
            for index, post_url in enumerate(post_urls, start=1):
                video_id = post_url.rstrip("/").rsplit("/", 1)[-1]
                COLLECTOR.active_video_id = video_id
                LOGGER.info("处理作品 %s/%s：%s", index, len(post_urls), video_id)
                await page.goto(post_url, wait_until="domcontentloaded")
                await page.wait_for_timeout(VIDEO_LOAD_WAIT_MS)
                opened, retry_count, skipped_reason = await open_comment_area(page)
                if opened:
                    await scroll_comment_area(page)
                    await page.wait_for_timeout(COMMENT_RESPONSE_WAIT_MS)
                    await COLLECTOR.wait_pending()
                else:
                    await save_failure_diagnostic(page, video_id, skipped_reason)
                comment_count = sum(
                    1 for comment in COLLECTOR.comments.values() if comment["video_id"] == video_id
                )
                stat = state_store.record_video_run(run_id, video_id, comment_count, comment_count, skipped_reason, retry_count)
                video_stats.append(stat)
                if stat["quantity_unstable"]:
                    LOGGER.warning("作品 %s 评论数与上次相比变化超过 20%% 且不少于 3 条：上次=%s，本次=%s", video_id, stat["previous_exported_count"], comment_count)
                LOGGER.info("作品 %s 评论采集完成：%s 条", video_id, comment_count)
            await page.wait_for_timeout(2000)
            await COLLECTOR.wait_pending()
            export_comments(COLLECTOR.comments, state_store, run_id, video_stats)
            await async_input("采集结束。按 Enter 关闭浏览器…")
            await context.close()
    finally:
        state_store.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        LOGGER.info("用户中断，程序已退出")
    except Exception as error:
        LOGGER.exception("程序异常：%s", error)
        sys.exit(1)
