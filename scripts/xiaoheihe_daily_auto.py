#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import time
from typing import Any
import uuid

import httpx

HOME = Path.home()
PROJECT_DIR = Path(__file__).resolve().parents[1]
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from xiaoheihe_mcp.client import XiaoheiheClient, XiaoheiheError
from xiaoheihe_mcp.models import PostSummary

STATE_PATH = HOME / ".local" / "state" / "xiaoheihe_daily_auto.json"
LOG_PATH = HOME / ".local" / "state" / "xiaoheihe_daily_auto.log"
QQ_NOTIFY_PATH = HOME / ".local" / "bin" / "qq-notify"
UNIT_PREFIX = "xiaoheihe-daily-auto-"
GAME_KEYWORDS = ["黑神话", "原神", "明日方舟", "博德之门", "艾尔登法环", "空洞骑士", "赛博朋克2077"]
# 已知游戏评论稳定的 appid（赛博朋克2077），优先尝试，避免随机到无评论的游戏
KNOWN_COMMENT_APPIDS = ["1495710"]


def read_state() -> dict[str, Any]:
    try:
        value = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (FileNotFoundError, OSError, ValueError):
        return {}


def write_state(state: dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = STATE_PATH.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(STATE_PATH)


def log(message: str) -> None:
    line = f"{datetime.now().astimezone().isoformat(timespec='seconds')} {message}"
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def random_execution_time(now: datetime | None = None) -> datetime:
    """Pick a random run time between 08:00 and 10:00 local time."""
    now = now or datetime.now().astimezone()
    window_start = now.replace(hour=8, minute=0, second=0, microsecond=0)
    window_end = now.replace(hour=10, minute=0, second=0, microsecond=0)
    if now >= window_end:
        # The window is already over (e.g. a delayed/manual run); run immediately
        # rather than silently losing the day's tasks.
        return now + timedelta(seconds=random.randint(5, 30))
    lower = max(now, window_start)
    return datetime.fromtimestamp(random.uniform(lower.timestamp(), window_end.timestamp())).astimezone()


def _task_detail(results: dict[str, Any], title: str) -> str:
    row = results.get(title)
    if not isinstance(row, dict):
        return ""
    if title == "分享任意帖子到社交平台" and row.get("post_id"):
        return f"（帖子 {row['post_id']}）"
    if title == "分享游戏详情到社交平台" and row.get("app_id"):
        return f"（appid {row['app_id']}）"
    if title == "分享游戏评价到社交平台":
        parts = []
        if row.get("app_id"):
            parts.append(f"appid {row['app_id']}")
        if row.get("comment_id"):
            parts.append(f"评论 {row['comment_id']}")
        return f"（{'，'.join(parts)}）" if parts else ""
    return ""


def build_qq_message(state: dict[str, Any]) -> str:
    overall = "成功" if state.get("status") == "success" else "失败"
    lines = [f"小黑盒每日任务 {state.get('date', '')}：{overall}"]
    results = state.get("results") or {}
    final_states = results.get("final_states") or {}
    task_titles = (
        "签到",
        "分享任意帖子到社交平台",
        "分享游戏详情到社交平台",
        "分享游戏评价到社交平台",
    )
    state_labels = {"finish": "已完成", "waiting": "未完成", "failed": "失败"}
    seen = set()
    for title in task_titles:
        if title not in final_states:
            continue
        seen.add(title)
        value = str(final_states[title])
        mark = "✅" if value == "finish" else "❌"
        lines.append(f"{mark} {title}：{state_labels.get(value, value)}{_task_detail(results, title)}")
    for title, value in final_states.items():
        if title in seen:
            continue
        value = str(value)
        mark = "✅" if value == "finish" else "❌"
        lines.append(f"{mark} {title}：{state_labels.get(value, value)}{_task_detail(results, title)}")
    if not final_states:
        lines.append("未拿到任务最终状态")
    failures = state.get("failures") or []
    if failures:
        lines.append("失败：")
        lines.extend(f"- {failure}" for failure in failures)
    else:
        lines.append("失败：无")
    return "\n".join(lines)


def notify_qq(state: dict[str, Any]) -> dict[str, Any]:
    if not QQ_NOTIFY_PATH.exists():
        log("qq-notify not found; result notification skipped")
        return {"ok": False, "error": "qq-notify not found"}
    temp_path: Path | None = None
    last_error = ""
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", suffix=".txt", prefix="xiaoheihe-daily-", delete=False
        ) as handle:
            handle.write(build_qq_message(state) + "\n")
            temp_path = Path(handle.name)
        for attempt in range(1, 3):
            try:
                completed = subprocess.run(
                    [str(QQ_NOTIFY_PATH), "--file", str(temp_path)],
                    capture_output=True, text=True, timeout=30, check=False,
                )
                stdout = (completed.stdout or "").strip()
                # qq-notify 的输出是 {"ok": true, "part": 0, "id": '...'}，
                # id 使用 Python repr 单引号，不能当严格 JSON 解析。
                ok_line = '"ok":true' in stdout.replace(" ", "")
                if completed.returncode == 0 and ok_line:
                    log("qq notification sent")
                    return {"ok": True, "attempts": attempt}
                last_error = (
                    f"rc={completed.returncode} out={stdout[:200]} "
                    f"err={(completed.stderr or '').strip()[:200]}"
                )
            except Exception as error:
                last_error = str(error)
            if attempt < 2:
                time.sleep(2)
        log(f"qq notification failed: {last_error[:300]}")
        return {"ok": False, "attempts": 2, "error": last_error[:300]}
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except OSError:
                pass


def unit_is_active(unit: str) -> bool:
    result = subprocess.run(
        ["systemctl", "--user", "show", unit, "--property=ActiveState", "--value"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        check=False,
    )
    return result.returncode == 0 and result.stdout.strip() in {"active", "activating", "reloading"}


def schedule_worker(scheduled_at: datetime) -> str:
    unit = f"{UNIT_PREFIX}{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
    python = PROJECT_DIR / ".venv" / "bin" / "python"
    script = Path(__file__).resolve()
    command = [
        "systemd-run", "--user", f"--unit={unit}", "--collect",
        f"--setenv=HOME={HOME}", f"--setenv=PATH={os.environ.get('PATH', '/usr/bin:/bin')}",
        "--setenv=PYTHONUNBUFFERED=1", str(python), str(script), "--worker",
        "--scheduled-at", scheduled_at.isoformat(),
    ]
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"systemd-run failed ({result.returncode}): {result.stdout.strip()}")
    return unit


def run_scheduler() -> None:
    now = datetime.now().astimezone()
    state = read_state()
    today = now.date().isoformat()
    if state.get("date") == today and state.get("status") in {"success", "failed"}:
        print(f"小黑盒今日任务已完成：{state.get('status')}")
        return
    if state.get("date") == today and state.get("status") == "scheduled":
        unit = str(state.get("unit", ""))
        if unit and unit_is_active(unit):
            print(f"小黑盒任务已安排：{state.get('scheduled_at')}")
            return

    scheduled_at = random_execution_time(now)
    unit = schedule_worker(scheduled_at)
    write_state({
        "date": today,
        "status": "scheduled",
        "scheduled_at": scheduled_at.isoformat(),
        "unit": unit,
        "triggered_at": now.isoformat(),
    })
    log(f"scheduled unit={unit} at={scheduled_at.isoformat()}")
    print(f"小黑盒任务已随机安排：{scheduled_at.strftime('%H:%M:%S')}")


def flatten_tasks(data: dict[str, Any]) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for group in data.get("task_list", []):
        if group.get("title") == "每日任务":
            tasks.extend(task for task in group.get("tasks", []) if isinstance(task, dict))
    return tasks


async def find_game_comment(client: XiaoheiheClient) -> tuple[str, dict[str, Any]]:
    """找到一个确实带评论的游戏，避免随机到 0 评论游戏导致任务一直 waiting。"""
    async def comments_for(app_id: str) -> list[dict[str, Any]]:
        rows = (await client.game_comments(app_id, limit=20)).get("links", [])
        return [row for row in rows if isinstance(row, dict) and row.get("linkid")]

    for app_id in KNOWN_COMMENT_APPIDS:
        try:
            comments = await comments_for(app_id)
        except Exception:
            continue
        if comments:
            return app_id, random.choice(comments)

    keywords = GAME_KEYWORDS[:]
    random.shuffle(keywords)
    for keyword in keywords:
        try:
            games = [
                game for game in (await client.game_search(keyword, limit=10)).get("games", [])
                if isinstance(game, dict) and game.get("appid")
            ]
        except Exception:
            continue
        random.shuffle(games)
        for game in games[:5]:
            app_id = str(game["appid"])
            try:
                comments = await comments_for(app_id)
            except Exception:
                continue
            if comments:
                return app_id, random.choice(comments)
    raise RuntimeError("没有可分享的游戏评价")


async def run_worker(scheduled_at: datetime) -> None:
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            await execute_worker(scheduled_at)
            return
        except (httpx.HTTPError, OSError) as error:
            last_error = error
            if attempt == 2:
                raise
            delay = 10 + attempt * 10
            log(f"network retry attempt={attempt + 1} delay={delay} error={error}")
            await asyncio.sleep(delay)
    if last_error:
        raise last_error


async def execute_worker(scheduled_at: datetime) -> None:
    state = read_state()
    state.update({
        "date": date.today().isoformat(),
        "status": "running",
        "scheduled_at": scheduled_at.isoformat(),
        "started_at": datetime.now().astimezone().isoformat(),
    })
    write_state(state)
    log("worker started")
    results: dict[str, Any] = {}
    failures: list[str] = []

    try:
        async with XiaoheiheClient() as client:
            tasks = flatten_tasks(await client.task_list())
            results["initial_states"] = {str(task.get("title", "")): task.get("state") for task in tasks}

            sign_task = next((task for task in tasks if task.get("type") == "sign"), None)
            if sign_task and sign_task.get("state") == "waiting":
                try:
                    results["sign_response"] = await client.sign()
                    results["sign"] = "success"
                except XiaoheiheError as error:
                    if str((await client.sign_status()).get("state")) == "ok":
                        results["sign"] = "already_signed"
                    else:
                        failures.append(f"签到失败: {error.message}")
                        results["sign"] = "failed"

            tasks = [task for task in tasks if task.get("title") != "签到" and task.get("state") == "waiting"]
            for task in tasks:
                title = str(task.get("title", ""))
                try:
                    if "分享任意帖子" in title:
                        feeds = await client.home_feeds()
                        posts = [
                            row for row in feeds.get("links", [])
                            if isinstance(row, dict) and row.get("link_id")
                        ]
                        if not posts:
                            raise RuntimeError("没有可分享的帖子")
                        post = random.choice(posts)
                        post_id = str(post["link_id"])
                        report = await client.report_share_success(
                            "QQFriend", "link",
                            link_id=post_id, h_src="YXBwX3NoYXJl",
                        )
                        results[title] = {"post_id": post_id, "report": report}
                    elif "分享游戏详情" in title or "分享游戏评价" in title:
                        is_comment = "分享游戏评价" in title
                        if is_comment:
                            app_id, comment = await find_game_comment(client)
                            comment_id = str(comment["linkid"])
                            report = await client.report_share_success(
                                "QQFriend", "game_comment",
                                link_id=comment_id,
                            )
                            results[title] = {
                                "app_id": app_id, "comment_id": comment_id,
                                "report": report,
                            }
                        else:
                            keyword = random.choice(GAME_KEYWORDS)
                            games = [
                                game for game in (await client.game_search(keyword, limit=10)).get("games", [])
                                if isinstance(game, dict) and game.get("appid")
                            ]
                            if not games:
                                raise RuntimeError("没有可分享的游戏")
                            game = random.choice(games)
                            app_id = str(game["appid"])
                            detail = await client.game_detail(app_id)
                            game_name = str(detail.get("name") or game.get("name") or app_id)
                            report = await client.report_share_success(
                                "QQFriend", "game_detail",
                                appid=app_id,
                            )
                            results[title] = {"app_id": app_id, "report": report}
                    else:
                        results[title] = "skipped: no automated flow"
                except Exception as error:
                    failures.append(f"{title}: {error}")
                    results[title] = "failed"
                    log(f"task failed title={title!r} error={error}")
                await asyncio.sleep(random.uniform(2.0, 5.0))

            latest_tasks = flatten_tasks(await client.task_list())
            results["final_states"] = {str(task.get("title", "")): task.get("state") for task in latest_tasks}
            failures.extend(
                f"{title}: 最终状态仍是 {state}"
                for title, state in results["final_states"].items()
                if state == "waiting" and "分享" in title
            )
    except Exception as error:
        failures.append(f"整体执行失败: {error}")
        log(f"worker crashed error={error}")

    status = "success" if not failures else "failed"
    state = read_state()
    state.update({
        "date": date.today().isoformat(),
        "status": status,
        "finished_at": datetime.now().astimezone().isoformat(),
        "failures": failures,
        "results": results,
    })
    write_state(state)
    log(f"worker finished status={status} failures={failures}")
    notification = notify_qq(state)
    if notification:
        state["notification"] = notification
        write_state(state)


def main() -> None:
    parser = argparse.ArgumentParser(description="Random-time Xiaoheihe daily sign-in and task runner")
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--run-now", action="store_true")
    parser.add_argument("--scheduled-at")
    args = parser.parse_args()

    if args.worker:
        scheduled_at = datetime.fromisoformat(args.scheduled_at) if args.scheduled_at else datetime.now().astimezone()
        delay = max(0.0, (scheduled_at - datetime.now().astimezone()).total_seconds())
        if delay:
            log(f"worker sleeping seconds={delay:.0f}")
            time.sleep(delay)
        asyncio.run(run_worker(scheduled_at))
        return
    if args.run_now:
        scheduled_at = datetime.now().astimezone()
        unit = schedule_worker(scheduled_at)
        write_state({
            "date": date.today().isoformat(),
            "status": "scheduled",
            "scheduled_at": scheduled_at.isoformat(),
            "unit": unit,
            "triggered_at": scheduled_at.isoformat(),
            "run_now": True,
            "unit": unit,
        })
        print(f"立即执行：{unit}")
        return
    run_scheduler()


if __name__ == "__main__":
    main()
