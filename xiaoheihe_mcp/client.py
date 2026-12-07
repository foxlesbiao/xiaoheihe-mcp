"""小黑盒 Web API 客户端，只包含已验证的只读端点。"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import time
import uuid
from typing import Any

import httpx

from .config import XiaoheiheConfig
from .native_signer import NativeSigner
from .secure_phone import encrypt_phone
try:  # 可选模块：仓库不附带（属逆向产物），缺失时 report_share_success 不可用
    from .secure_report import build_report_params
except ImportError:  # pragma: no cover
    build_report_params = None  # type: ignore[assignment]
from .signer import sign_post_request, sign_web_request


class XiaoheiheError(Exception):
    def __init__(self, message: str, status: str = "") -> None:
        self.message = message
        self.status = status or "error"
        super().__init__(message)


class XiaoheiheAuthError(XiaoheiheError):
    def __init__(self, message: str = "此接口需要登录") -> None:
        super().__init__(message, "login")


class XiaoheiheClient:
    def __init__(self, config: XiaoheiheConfig | None = None) -> None:
        self.config = config or XiaoheiheConfig()
        self.native_signer = NativeSigner(self.config)
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "XiaoheiheClient":
        self._client = httpx.AsyncClient(timeout=self.config.timeout, follow_redirects=True)
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None

    async def get(self, path: str, query: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self._client:
            raise RuntimeError("XiaoheiheClient should be used as an async context manager")
        clean_query = {key: str(value) for key, value in (query or {}).items() if value not in (None, "")}
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Referer": f"{self.config.web_origin}/",
            "Origin": self.config.web_origin,
            "User-Agent": self.config.user_agent,
        }
        if self.config.app_cookie:
            headers["Cookie"] = self.config.app_cookie

        if self.native_signer.available:
            try:
                identity = (
                    str(self.config.heybox_id)
                    if self.config.user_pkey and str(self.config.heybox_id) not in {"", "0"}
                    else self.native_signer.identity
                )
                native_query = {
                    **self.native_signer.base_query(identity),
                    **self.native_signer.sign(path, identity),
                }
                base_query = {
                    key: native_query[key]
                    for key in (
                        "heybox_id",
                        "imei",
                        "device_info",
                        "nonce",
                        "hkey",
                        "_rnd",
                        "os_type",
                        "x_os_type",
                        "x_client_type",
                        "os_version",
                        "version",
                        "build",
                        "_time",
                        "dw",
                        "channel",
                        "x_app",
                        "time_zone",
                    )
                    if key in native_query
                }
                headers.update(self.native_signer.headers())
            except (OSError, subprocess.SubprocessError, RuntimeError):
                base_query = {
                    "os_type": "web",
                    "app": "heybox",
                    "x_client_type": "weboutapp",
                    "x_client_version": "",
                    "x_os_type": "Windows",
                    "x_app": "heybox",
                    "heybox_id": self.config.heybox_id,
                    **sign_web_request(path),
                }
        else:
            base_query = {
                "os_type": "web",
                "app": "heybox",
                "x_client_type": "weboutapp",
                "x_client_version": "",
                "x_os_type": "Windows",
                "x_app": "heybox",
                "heybox_id": self.config.heybox_id,
                **sign_web_request(path),
            }
        response = await self._client.get(
            self.config.api_base + path,
            params={**base_query, **clean_query},
            headers=headers,
        )
        try:
            payload: Any = response.json()
        except ValueError as exc:
            raise XiaoheiheError(f"小黑盒返回了无效响应 (HTTP {response.status_code})") from exc
        if not isinstance(payload, dict):
            raise XiaoheiheError("小黑盒返回了意外的响应格式")

        status = str(payload.get("status", ""))
        if status == "login":
            raise XiaoheiheAuthError()
        if status == "show_captcha":
            raise XiaoheiheError("搜索触发小黑盒验证码，请稍后重试或改用话题/游戏搜索", status)
        if status == "failed":
            raise XiaoheiheError(str(payload.get("msg") or "请求失败"), status)
        return payload

    async def post(self, path: str, data: dict[str, Any], query: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self._client:
            raise RuntimeError("XiaoheiheClient should be used as an async context manager")
        clean_query = {key: str(value) for key, value in (query or {}).items() if value not in (None, "")}
        headers = {
            "Accept": "application/json",
            "Referer": "http://api.maxjia.com/",
            "User-Agent": self.native_signer.login_headers()["User-Agent"],
        }
        if self.config.login_cookie:
            headers["Cookie"] = self.config.login_cookie

        if self.native_signer.available:
            try:
                base_query = {**self.native_signer.login_base_query(), **self.native_signer.sign(path, "-1")}
                headers.update(self.native_signer.login_headers())
            except (OSError, subprocess.SubprocessError, RuntimeError) as error:
                raise XiaoheiheError(f"原生签名不可用：{error}") from error
        else:
            raise XiaoheiheError("登录接口需要原生签名，请先编译 native signer")

        response = await self._client.post(
            self.config.api_base + path,
            params={**base_query, **clean_query},
            data={key: str(value) for key, value in data.items() if value not in (None, "")},
            headers=headers,
        )
        try:
            payload: Any = response.json()
        except ValueError as exc:
            raise XiaoheiheError(f"小黑盒返回了无效响应 (HTTP {response.status_code})") from exc
        if not isinstance(payload, dict):
            raise XiaoheiheError("小黑盒返回了意外的响应格式")

        status = str(payload.get("status", ""))
        if status == "login":
            raise XiaoheiheAuthError()
        if status == "show_captcha":
            raise XiaoheiheError("登录触发验证码，请稍后再试", status)
        if status == "failed":
            raise XiaoheiheError(str(payload.get("msg") or "登录请求失败"), status)
        if status not in {"ok", "success"}:
            raise XiaoheiheError(str(payload.get("msg") or "登录请求失败"), status)
        return payload

    @staticmethod
    def result(payload: dict[str, Any]) -> dict[str, Any]:
        result = payload.get("result")
        return result if isinstance(result, dict) else {}

    async def general_search(self, query: str, search_type: str = "link", offset: int = 0, limit: int = 10) -> dict[str, Any]:
        payload = await self.get(
            "/bbs/app/api/general/search/v1",
            {
                "q": query,
                "search_type": search_type,
                "request_source": "box",
                "offset": offset,
                "limit": limit,
            },
        )
        return self.result(payload)

    async def game_search(self, query: str, offset: int = 0, limit: int = 10) -> dict[str, Any]:
        payload = await self.get("/game/search/", {"q": query, "offset": offset, "limit": limit})
        return self.result(payload)

    async def topic_search(self, query: str) -> dict[str, Any]:
        payload = await self.get("/bbs/app/topic/search", {"q": query})
        return self.result(payload)

    async def topic_posts(self, topic: str, page: int = 1, limit: int = 10, sort_filter: str = "hot-rank") -> dict[str, Any]:
        payload = await self.get(
            "/bbs/app/hashtag/link/list",
            {
                "hashtag_name": topic,
                "offset": (page - 1) * limit,
                "limit": limit,
                "sort_filter": sort_filter,
            },
        )
        return self.result(payload)

    async def post_detail(self, post_id: str | int, page: int = 1, limit: int = 10) -> dict[str, Any]:
        payload = await self.get(
            "/bbs/app/link/tree/v2",
            {"link_id": post_id, "page": page, "limit": limit},
        )
        result = self.result(payload)
        link = result.get("link")
        if not isinstance(link, dict):
            raise XiaoheiheError("帖子不存在或暂无权限", "not_found")
        return result

    async def user_posts(self, user_id: str | int, page: int = 1, limit: int = 10) -> dict[str, Any]:
        payload = await self.get(
            "/bbs/app/profile/user/link/list",
            {"userid": user_id, "offset": (page - 1) * limit, "limit": limit},
        )
        return {
            "user": payload.get("user", {}),
            "post_links": payload.get("post_links", []),
            "total_page": payload.get("total_page", 0),
        }

    async def hot_searches(self) -> dict[str, Any]:
        payload = await self.get("/bbs/app/api/search/hot_words")
        return self.result(payload)

    async def hot_news(self, page: int = 1, limit: int = 10) -> dict[str, Any]:
        payload = await self.get(
            "/bbs/app/hot_news/main_list",
            {"offset": (page - 1) * limit, "limit": limit},
        )
        return self.result(payload)

    async def game_detail(self, app_id: str | int) -> dict[str, Any]:
        payload = await self.get("/game/get_game_infos/", {"appids": app_id})
        base_infos = self.result(payload).get("base_infos", [])
        if not isinstance(base_infos, list) or not base_infos:
            raise XiaoheiheError("游戏不存在", "not_found")
        return base_infos[0]

    async def account_info(self) -> dict[str, Any]:
        payload = await self.get("/account/info/")
        return self.result(payload)

    async def user_profile(self, user_id: str | int) -> dict[str, Any]:
        payload = await self.get("/bbs/app/profile/user/profile", {"userid": user_id})
        result = self.result(payload)
        if not result.get("account_detail"):
            raise XiaoheiheError("用户不存在", "not_found")
        return result

    async def home_feeds(self) -> dict[str, Any]:
        payload = await self.get(
            "/bbs/app/feeds",
            {
                "pull": 1,
                "is_first": 1,
                "list_ver": 2,
                "use_waterfall_style": 2,
                "has_cache": 0,
            },
        )
        return self.result(payload)

    async def home_banner(self) -> dict[str, Any]:
        payload = await self.get("/bbs/app/feeds/banner")
        return self.result(payload)

    async def game_library(
        self,
        user_id: str | int,
        steam_id: str = "",
        offset: int = 0,
        limit: int = 30,
    ) -> dict[str, Any]:
        payload = await self.get(
            "/account/game_list/",
            {
                "userid": user_id,
                "steam_id": steam_id,
                "offset": offset,
                "limit": limit,
            },
        )
        return self.result(payload)

    async def notifications(self, offset: int = 0, limit: int = 20) -> list[Any]:
        payload = await self.get("/bbs/notify/list", {"offset": offset, "limit": limit})
        result = self.result(payload)
        rows = result.get("list", [])
        return rows if isinstance(rows, list) else []

    async def official_messages(
        self, sub_entry: str = "all", offset: int = 0, limit: int = 20, last_val: str = ""
    ) -> dict[str, Any]:
        payload = await self.get(
            "/bbs/notify/official_msg_v2/list",
            {"sub_entry": sub_entry, "offset": offset, "limit": limit, "last_val": last_val},
        )
        return self.result(payload)

    async def discount_messages(self, last_timestamp: int = 0) -> dict[str, Any]:
        payload = await self.get(
            "/bbs/app/user/discount_message_v2", {"last_timestamp": last_timestamp}
        )
        return self.result(payload)

    async def discount_games(
        self, platform: str = "steam", timestamp: int = 0, offset: int = 0, limit: int = 20
    ) -> dict[str, Any]:
        payload = await self.get(
            "/bbs/app/user/discount_msg_detail",
            {
                "platform": platform,
                "timestamp": timestamp,
                "offset": offset,
                "limit": limit,
            },
        )
        return self.result(payload)

    async def friends(self, user_id: str | int, offset: int = 0, limit: int = 20) -> dict[str, Any]:
        payload = await self.get(
            "/account/friend_list_v2/",
            {"key": "", "userid": user_id, "offset": offset, "limit": limit},
        )
        result = self.result(payload)
        return {
            "friends": result.get("friends", []),
            "friends_count": result.get("friends_count"),
            "follow_num": (result.get("follow_cnt") or {}).get("follow_num"),
            "fan_num": (result.get("follow_cnt") or {}).get("fan_num"),
        }

    async def following(self, user_id: str | int, offset: int = 0, limit: int = 20) -> dict[str, Any]:
        payload = await self.get(
            "/account/following_list/",
            {"userid": user_id, "offset": offset, "limit": limit},
        )
        result = self.result(payload)
        return {
            "following": result.get("following", []),
            "following_count": result.get("following_count"),
        }

    async def topic_categories(self) -> dict[str, Any]:
        payload = await self.get("/bbs/app/topic/categories")
        return self.result(payload)

    async def topic_feeds_by_id(
        self, topic_id: str | int, offset: int = 0, limit: int = 20, lastval: str = ""
    ) -> dict[str, Any]:
        payload = await self.get(
            "/bbs/app/topic/feeds",
            {
                "topic_id": topic_id,
                "offset": offset,
                "limit": limit,
                "lastval": lastval,
                "h_src": "",
            },
        )
        return self.result(payload)

    async def news_feeds(self, offset: int = 0, limit: int = 20) -> dict[str, Any]:
        payload = await self.get("/bbs/app/feeds/news/v2", {"offset": offset, "limit": limit})
        return self.result(payload)

    async def game_comments(
        self,
        app_id: str | int,
        sort_type: int = 1,
        offset: int = 0,
        limit: int = 20,
        top_comment_id: str | int = "",
    ) -> dict[str, Any]:
        payload = await self.get(
            "/bbs/app/link/game/comments",
            {
                "appid": app_id,
                "sort_type": sort_type,
                "api_version": 1,
                "offset": offset,
                "limit": limit,
                "top_comment_id": top_comment_id,
            },
        )
        return self.result(payload)

    async def sign_status(self) -> dict[str, Any]:
        """Check daily sign-in state (waiting/ok + reward info)."""
        payload = await self.get("/task/sign_v4/get_sign_state")
        return self.result(payload)

    async def sign(self) -> dict[str, Any]:
        """Perform daily sign-in."""
        payload = await self.get("/task/sign_v3/sign")
        return self.result(payload)

    async def sign_list(self) -> dict[str, Any]:
        """Get monthly sign-in calendar."""
        payload = await self.get("/task/sign_list/")
        return self.result(payload)

    async def task_list(self) -> dict[str, Any]:
        """Get daily task list with completion state."""
        payload = await self.get("/task/list_v2/")
        return self.result(payload)

    async def report_share_success(
        self,
        share_plat: str,
        source: str,
        *,
        confirmed: bool,
        link_id: str = "",
        appid: str = "",
        h_src: str = "",
        settle_ms: int = 2200,
    ) -> dict[str, Any]:
        """Report the telemetry pair the app sends after a real share.

        The platform only credits a share task when it sees tap(type=4) then
        success(type=3) in one session, both carrying the shared object id.
        """
        if not confirmed:
            raise XiaoheiheError("分享事件必须在真实分享完成后上报", "confirmed")
        if not self._client:
            raise RuntimeError("XiaoheiheClient should be used as an async context manager")
        if not self.native_signer.available:
            raise XiaoheiheError("分享事件上报需要本地 native signer", "signer")
        if build_report_params is None:
            raise XiaoheiheError("分享上报需要 secure_report 模块（未随仓库发布）", "unavailable")

        addition: dict[str, Any] = {"src": source, "plat": share_plat}
        if link_id:
            addition["link_id"] = str(link_id)
        if appid:
            addition["appid"] = str(appid)
        if h_src:
            addition["h_src"] = h_src

        identity = (
            str(self.config.heybox_id)
            if self.config.user_pkey and str(self.config.heybox_id) not in {"", "0"}
            else self.native_signer.identity
        )
        path = "/account/data_report/"
        session_id = str(uuid.uuid4())
        headers = self.native_signer.headers()
        if self.config.app_cookie:
            headers["Cookie"] = self.config.app_cookie

        result: dict[str, Any] = {}
        for event_type, event_path in (("4", "/share/behavior/tap"), ("3", "/share/behavior/success")):
            timestamp = str(int(time.time()))
            signed = self.native_signer.sign(path, identity)
            form = build_report_params(
                {
                    "events": [
                        {
                            "time": timestamp,
                            "type": event_type,
                            "path": event_path,
                            "addition": addition,
                        }
                    ]
                },
                timestamp,
            )
            query = {
                "type": "104",
                "time_": timestamp,
                "session_id": session_id,
                **self.native_signer.base_query(identity),
                **signed,
            }
            response = await self._client.post(
                "https://data.xiaoheihe.cn" + path,
                params=query,
                data=form,
                headers=headers,
            )
            try:
                result = response.json()
            except ValueError as error:
                raise XiaoheiheError(f"分享事件上报返回无效响应 (HTTP {response.status_code})") from error
            if not isinstance(result, dict):
                raise XiaoheiheError("分享事件上报返回了意外的响应格式")
            status = str(result.get("status", ""))
            if status != "ok":
                raise XiaoheiheError(str(result.get("msg") or f"分享事件上报失败 ({event_path})"), status)
            if event_type == "4":
                await asyncio.sleep(settle_ms / 1000)
        return result

    async def report_share(
        self,
        shared_type: str,
        h_src: str = "",
        share_plat: str = "",
        act_id: str = "",
    ) -> dict[str, Any]:
        """Report an externally completed share. Requires actual user action."""
        payload = await self.get(
            "/task/shared/",
            {
                "h_src": h_src,
                "shared_type": shared_type,
                "share_plat": share_plat,
                "act_id": act_id,
            },
        )
        return self.result(payload)

    async def create_post(
        self,
        title: str,
        body: str,
        topic_ids: list[str | int],
        hashtags: list[str] | None = None,
        rich: bool = False,
        draft: bool = False,
    ) -> dict[str, Any]:
        """发布帖子。body 为纯文本；rich=True 时按 HTML 处理。

        topic_ids 取 1-2 个（来自 topic_selection），hashtags 最多 5 个。
        """
        if not title.strip():
            raise XiaoheiheError("标题不能为空", "bad_input")
        if len(title) > 30:
            raise XiaoheiheError(f"标题超长（{len(title)}/30）", "bad_input")
        if not topic_ids:
            raise XiaoheiheError("至少需要一个分区 topic_id", "bad_input")
        if len(topic_ids) > 2:
            raise XiaoheiheError("分区最多 2 个", "bad_input")
        if hashtags and len(hashtags) > 5:
            raise XiaoheiheError("话题标签最多 5 个", "bad_input")

        plain = re.sub(r"<[^>]+>", "", body).strip() if rich else body.strip()
        if not plain:
            raise XiaoheiheError("正文不能为空", "bad_input")

        blocks = [{"type": "html", "text": body}] if rich else [{"type": "text", "text": body}]
        return await self._post_web(
            "/bbs/app/api/link/post",
            {
                "title": title.strip(),
                "text": json.dumps(blocks, ensure_ascii=False),
                "desc": plain[:100],
                "words_count": len(plain),
                "link_tag": "11" if rich else "27",
                "topic_ids": ",".join(str(t) for t in topic_ids),
                "post_type": "1",
                "draft": "1" if draft else "0",
                "original": "1",
                "view_limit": "1",
                "hashtags": json.dumps(hashtags or [], ensure_ascii=False),
                "schedule_ts": "0",
                "declaration": "0",
            },
        )

    async def _post_web(self, path: str, form: dict[str, Any]) -> dict[str, Any]:
        """Web 端写请求通道。

        与 `post()` 的区别：`post()` 走 App 端 native 签名，写接口一律回 status=login；
        发帖/评论/图片上传必须用 Web 签名 + Web query，且 `_rnd` 是 v16（AES-GCM）。
        """
        if not self._client:
            raise RuntimeError("XiaoheiheClient should be used as an async context manager")
        query = {
            "app": "heybox",
            "heybox_id": self.config.heybox_id,
            "os_type": "web",
            "x_app": "heybox_website",
            "x_client_type": "web",
            "x_os_type": "Windows",
            "x_client_version": "",
            "client_type": "web",
            "web_version": "3.0",
            "version": "999.0.4",
            **sign_post_request(path),
        }
        headers = {
            "Accept": "application/json",
            "Referer": self.config.web_origin + "/",
            "User-Agent": self.config.user_agent,
            "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
        }
        if self.config.login_cookie:
            headers["Cookie"] = self.config.login_cookie

        response = await self._client.post(
            self.config.api_base + path,
            params=query,
            data={key: str(value) for key, value in form.items() if value is not None},
            headers=headers,
        )
        try:
            payload: Any = response.json()
        except ValueError as exc:
            raise XiaoheiheError(f"小黑盒返回了无效响应 (HTTP {response.status_code})") from exc
        if not isinstance(payload, dict):
            raise XiaoheiheError("小黑盒返回了意外的响应格式")

        status = str(payload.get("status", ""))
        if status in {"login", "relogin"}:
            raise XiaoheiheAuthError(f"写接口要求网页版登录态：{payload.get('msg') or status}")
        if status == "show_captcha":
            raise XiaoheiheError("触发验证码，请稍后再试", status)
        if status != "ok":
            raise XiaoheiheError(str(payload.get("msg") or "写请求失败"), status or "error")
        return payload

    async def post_editor_selections(self, query: str = "") -> dict[str, Any]:
        """发帖编辑器可选的分区与话题标签。query 为空取推荐列表。"""
        path = "/bbs/app/api/post_editor/topic_selection/" + ("search" if query else "index")
        payload = await self.get(path, {"web_version": "3.0", **({"q": query, "only_hashtag": "0"} if query else {})})
        return self.result(payload)

    async def account_home(self) -> dict[str, Any]:
        payload = await self.get("/account/home_v2/", {"show_game_assets": "1"})
        result = self.result(payload)
        detail = result.get("account_detail")
        if not isinstance(detail, dict) or not detail.get("userid"):
            raise XiaoheiheAuthError()
        return detail

    async def send_login_code(self, phone_num: str) -> dict[str, Any]:
        payload = await self.post("/account/get_login_code/", {"phone_num": encrypt_phone(phone_num)})
        return self.result(payload)

    async def login_with_code(self, phone_num: str, code: str, referrer: str = "", is_new_device: bool = False) -> dict[str, Any]:
        payload = await self.post(
            "/account/login_code/",
            {"phone_num": encrypt_phone(phone_num)},
            {
                "code": code,
                "referrer": referrer,
                "is_new_device": int(is_new_device),
            },
        )
        return self.result(payload)
