"""Read-only MCP tools for LearningX, the Xinics add-on some Canvas schools use.

LearningX keeps weekly plans, boards and lecture files outside Canvas's own API.
Its API accepts a short-lived token that it sets as a cookie when one of its
course tabs is launched. Canvas CLI creates that launch, so the Canvas token
itself never reaches this process.

Only GET requests are sent after the launch. In particular nothing here opens a
lecture viewer, reports progress or attendance, or posts a view count.
"""

from __future__ import annotations

import base64
from html.parser import HTMLParser
import http.cookiejar
import json
import re
import subprocess
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree

PREFIX = "canvas_learningx_"
TOKEN_LIFETIME_SECONDS = 20 * 60
HTTP_TIMEOUT_SECONDS = 60
MAX_JSON_BYTES = 10 * 1024 * 1024
STREAMED_TYPES = ("video/", "audio/")
PRIVATE_KEY = re.compile(r"token|email|login|phone|sms", re.IGNORECASE)

Runner = Callable[..., subprocess.CompletedProcess]


class LearningXError(Exception):
    """A failure whose message is safe to show to the MCP client."""


def _tool(name: str, description: str, **properties: str) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "course_id": {"type": ["integer", "string"], "description": "Canvas course ID"}
    }
    for key, text in properties.items():
        schema[key] = {"type": ["integer", "string"], "description": text}
    return {
        "name": PREFIX + name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": schema,
            "required": [key for key in schema if key != "page"],
        },
        "annotations": {"readOnlyHint": True},
    }


TOOL_DEFINITIONS = {
    tool["name"]: tool
    for tool in (
        _tool(
            "weekly_plan",
            "List a course's weekly learning plan: lectures and other items with open, due, "
            "late and lock dates, attendance settings and completion. Canvas's own module, "
            "file and assignment tools miss most of this. Items with a file have a content_id "
            "for canvas_learningx_files_fetch.",
        ),
        _tool("boards_list", "List a course's boards, such as notices and Q&A."),
        _tool(
            "posts_list",
            "List posts on a course board, one page at a time.",
            board_id="Board ID from canvas_learningx_boards_list",
            page="Page number, starting at 1",
        ),
        _tool(
            "posts_get",
            "Read one board post.",
            board_id="Board ID from canvas_learningx_boards_list",
            post_id="Post ID from canvas_learningx_posts_list",
        ),
        _tool("resources_list", "List a course's Lecture Resources."),
        _tool(
            "files_fetch",
            "Fetch a lecture file (PDF or document) from the weekly plan or Lecture Resources "
            "and return its contents. Videos are not supported.",
            content_id="content_id from canvas_learningx_weekly_plan or _resources_list",
        ),
    )
}


class _LaunchForm(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.action: str | None = None
        self.fields: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "form" and self.action is None:
            self.action = values.get("action")
        elif tag == "input" and values.get("name"):
            self.fields[values["name"] or ""] = values.get("value") or ""


def _parent_domain(url: str) -> str:
    host = urllib.parse.urlsplit(url).hostname or ""
    return host.split(".", 1)[-1]


class _StayOnSchoolSites(urllib.request.HTTPRedirectHandler):
    def __init__(self, check: Callable[[str], str]) -> None:
        self.check = check

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        self.check(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _without_private(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _without_private(v) for k, v in value.items() if not PRIVATE_KEY.search(k)}
    if isinstance(value, list):
        return [_without_private(item) for item in value]
    return value


def _compact_item(item: dict[str, Any]) -> dict[str, Any]:
    data = item.get("content_data")
    data = data if isinstance(data, dict) else {}
    content = data.get("item_content_data")
    content = content if isinstance(content, dict) else {}
    result = {key: item.get(key) for key in ("title", "content_type", "completed", "url")}
    for key, value in data.items():
        if key.endswith("_at") or "attendance" in key or key in (
            "description", "published", "opened", "lecture_period_status", "points_possible",
        ):
            result[key] = value
    if content:
        result["file"] = {
            key: content.get(key)
            for key in ("content_id", "content_type", "file_name", "total_file_size", "duration")
            if content.get(key) is not None
        }
    return {key: value for key, value in result.items() if value not in (None, "")}


def _find_content(value: Any, content_id: str) -> dict[str, Any] | None:
    """Find the LearningX record that attaches content_id to this course."""
    if isinstance(value, dict):
        if value.get("content_id") == content_id and isinstance(value.get("view_url"), str):
            return value
        value = list(value.values())
    if isinstance(value, list):
        for child in value:
            found = _find_content(child, content_id)
            if found:
                return found
    return None


class LearningX:
    def __init__(
        self,
        canvas: str,
        instance: str,
        base_url: str,
        max_fetch_bytes: int,
        run: Runner = subprocess.run,
    ) -> None:
        self.canvas = canvas
        self.instance = instance
        self.base_url = base_url.rstrip("/")
        self.max_fetch_bytes = max_fetch_bytes
        self.run = run
        self.tokens: dict[str, tuple[str, float]] = {}
        self.lock = threading.Lock()

    # -- transport ---------------------------------------------------------

    def _check_url(self, url: str) -> str:
        """Allow only HTTPS on the school's own domain, whatever a response says."""
        parts = urllib.parse.urlsplit(url)
        domain = _parent_domain(self.base_url)
        host = parts.hostname or ""
        if parts.scheme != "https" or "." not in domain or not host.endswith("." + domain):
            raise LearningXError("LearningX pointed to an address outside the school's site")
        return url

    def _open(
        self,
        url: str,
        jar: http.cookiejar.CookieJar | None = None,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        handlers: list[Any] = [_StayOnSchoolSites(self._check_url)]
        if jar is not None:
            handlers.append(urllib.request.HTTPCookieProcessor(jar))
        request = urllib.request.Request(
            self._check_url(url), data=data, headers={"User-Agent": "Mozilla/5.0", **(headers or {})}
        )
        return urllib.request.build_opener(*handlers).open(request, timeout=HTTP_TIMEOUT_SECONDS)

    def _canvas_api(self, path: str) -> Any:
        completed = self.run(
            [self.canvas, "api", "GET", path, "--instance", self.instance, "--output", "json"],
            capture_output=True,
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        try:
            response = json.loads(completed.stdout)
        except json.JSONDecodeError:
            response = {}
        if completed.returncode != 0 or response.get("status_code") != 200:
            raise LearningXError(
                "Canvas refused the request; check the course ID and that the token is still valid"
            )
        return response.get("body")

    def _launch(self, course_id: str) -> str:
        tabs = self._canvas_api(f"/api/v1/courses/{course_id}/tabs")
        for tab in tabs if isinstance(tabs, list) else []:
            match = re.fullmatch(r"context_external_tool_(\d+)", str(tab.get("id")))
            label = str(tab.get("label"))
            # Any LearningX tab yields the token, so never launch an attendance one.
            if not match or "attendance" in label.lower() or "출석" in label or "출결" in label:
                continue
            launch = self._canvas_api(
                f"/api/v1/courses/{course_id}/external_tools/sessionless_launch"
                f"?id={match[1]}&launch_type=course_navigation"
            )
            jar = http.cookiejar.CookieJar()
            form = _LaunchForm()
            with self._open(launch["url"], jar) as response:
                form.feed(response.read(MAX_JSON_BYTES).decode(errors="replace"))
            if not (form.action or "").startswith(self.base_url + "/learningx/"):
                continue
            with self._open(form.action, jar, urllib.parse.urlencode(form.fields).encode()):
                pass
            for cookie in jar:
                if cookie.name == "xn_api_token" and cookie.value:
                    return cookie.value
        raise LearningXError("This course has no LearningX tab that could be opened")

    def _token(self, course_id: str, refresh: bool = False) -> str:
        with self.lock:
            token, expires = self.tokens.get(course_id, ("", 0.0))
            if refresh or time.monotonic() >= expires:
                token = self._launch(course_id)
                self.tokens[course_id] = (token, time.monotonic() + TOKEN_LIFETIME_SECONDS)
            return token

    def _get(self, course_id: str, path: str) -> Any:
        url = f"{self.base_url}/learningx/api/v1/{path}"
        for refresh in (False, True):
            token = self._token(course_id, refresh)
            try:
                with self._open(url, headers={"Authorization": f"Bearer {token}"}) as response:
                    return json.loads(response.read(MAX_JSON_BYTES))
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and not refresh:
                    continue
                raise LearningXError(f"LearningX answered HTTP {exc.code}") from exc
        raise AssertionError("unreachable")

    # -- tools -------------------------------------------------------------

    def _modules(self, course_id: str) -> list[dict[str, Any]]:
        modules = self._get(course_id, f"courses/{course_id}/modules?include_detail=true")
        if not isinstance(modules, list):
            raise LearningXError("LearningX returned an unexpected weekly plan")
        return modules

    def _fetch(self, course_id: str, content_id: str) -> dict[str, Any]:
        # Only content attached to one of the user's courses can be fetched.
        record = _find_content(self._modules(course_id), content_id) or _find_content(
            self._get(course_id, f"courses/{course_id}/resources"), content_id
        )
        if record is None:
            raise LearningXError("content_id is not in this course's plan or resources")

        host = "https://" + (urllib.parse.urlsplit(record["view_url"]).hostname or "")
        with self._open(
            f"{host}/viewer/ssplayer/uniplayer_support/content.php?content_id={content_id}"
        ) as response:
            root = ElementTree.fromstring(response.read(MAX_JSON_BYTES))
        link = (root.findtext(".//content_download_uri") or "").strip()
        name = str(record.get("file_name") or record.get("title") or content_id)
        if not link:
            raise LearningXError(f"{name} is not offered for download; open it on the site")

        with self._open(urllib.parse.urljoin(host + "/", link)) as response:
            mime_type = response.headers.get_content_type()
            if mime_type.startswith(STREAMED_TYPES) or name.lower().endswith((".mp4", ".mp3")):
                raise LearningXError(f"{name} is a recording; watch it on the site")
            data = response.read(self.max_fetch_bytes + 1)
        if len(data) > self.max_fetch_bytes:
            raise LearningXError(f"{name} exceeds the fetch limit of {self.max_fetch_bytes} bytes")
        if data.startswith(b"%PDF-"):
            mime_type = "application/pdf"
        elif mime_type == "text/html":
            raise LearningXError(f"The site returned a web page instead of {name}")
        return {
            "content": [
                {"type": "text", "text": f"{name} ({mime_type}, {len(data)} bytes)"},
                {
                    "type": "resource",
                    "resource": {
                        "uri": f"learningx://{self.instance}/contents/{content_id}",
                        "mimeType": mime_type,
                        "blob": base64.b64encode(data).decode("ascii"),
                    },
                },
            ]
        }

    def _dispatch(self, tool: str, arguments: Any) -> dict[str, Any]:
        arguments = arguments if isinstance(arguments, dict) else {}

        def ident(key: str, pattern: str = r"[0-9]+", default: str = "") -> str:
            value = arguments.get(key, default)
            text = str(value) if isinstance(value, (int, str)) else ""
            if not re.fullmatch(pattern, text):
                raise LearningXError(f"{key} is missing or invalid")
            return text

        course = ident("course_id")
        boards = f"learningx_board/courses/{course}/boards"
        name = tool.removeprefix(PREFIX)
        if name == "files_fetch":
            return self._fetch(course, ident("content_id", r"[0-9A-Za-z]+"))
        if name == "weekly_plan":
            result: Any = [
                {
                    "title": module.get("title"),
                    "unlock_at": module.get("unlock_at"),
                    "items": [_compact_item(item) for item in module.get("module_items") or []],
                }
                for module in self._modules(course)
            ]
        elif name == "boards_list":
            result = [
                {key: board.get(key) for key in ("id", "type", "title", "description")}
                for board in self._get(course, boards)
            ]
        elif name == "posts_list":
            result = self._get(
                course, f"{boards}/{ident('board_id')}/posts?page={ident('page', default='1')}"
            )
        elif name == "posts_get":
            result = self._get(course, f"{boards}/{ident('board_id')}/posts/{ident('post_id')}")
        elif name == "resources_list":
            result = self._get(course, f"courses/{course}/resources")
        else:
            raise LearningXError(f"Unknown tool: {tool}")
        text = json.dumps(_without_private(result), ensure_ascii=False)
        return {"content": [{"type": "text", "text": text}]}

    def call(self, tool: str, arguments: Any) -> dict[str, Any]:
        try:
            return self._dispatch(tool, arguments)
        except LearningXError as exc:
            message = str(exc)
        except (subprocess.TimeoutExpired, TimeoutError):
            message = "LearningX did not respond in time"
        except (OSError, ValueError, KeyError, TypeError, AttributeError,
                ElementTree.ParseError) as exc:
            # Exception text can hold a launch URL, so report only its type.
            message = f"LearningX request failed ({type(exc).__name__})"
        return {"content": [{"type": "text", "text": message}], "isError": True}
