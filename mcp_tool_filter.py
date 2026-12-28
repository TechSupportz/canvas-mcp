#!/usr/bin/env python3
"""Run Canvas MCP behind an exact tool allowlist.

The proxy filters tools/list responses and rejects tools/call requests for tools
that are not advertised. All other MCP traffic, including session headers and
long-lived SSE requests, is passed through unchanged.

It also serves the read-only LearningX tools in learningx.py, when enabled, and
one tool of its own, canvas_files_fetch, which returns a Canvas
file's bytes to the MCP client. Canvas's canvas_files_download only writes the
file onto this machine's disk, which a remote client can never see.
"""

from __future__ import annotations

import argparse
import base64
import copy
import http.client
import json
from pathlib import Path
import re
import signal
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

import learningx


HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}

FETCH_TOOL = "canvas_files_fetch"
FETCH_TOOL_DEFINITION = {
    "name": FETCH_TOOL,
    "description": (
        "Fetch a Canvas file and return its contents to the client: images as image "
        "content, everything else (PDFs, documents) as an embedded binary resource. "
        "Get file IDs from canvas_files_list."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "file_id": {
                "type": ["integer", "string"],
                "description": "Canvas file ID, e.g. 10478208",
            },
            "instance": {
                "type": "string",
                "description": "Configured Canvas instance name; omit for the default",
            },
        },
        "required": ["file_id"],
    },
    "annotations": {"readOnlyHint": True},
}
LOCAL_TOOLS = {FETCH_TOOL: FETCH_TOOL_DEFINITION, **learningx.TOOL_DEFINITIONS}
DEFAULT_MAX_FETCH_BYTES = 20 * 1024 * 1024
CANVAS_TIMEOUT_SECONDS = 120

Runner = Callable[..., subprocess.CompletedProcess]


def load_allowlist(path: Path) -> frozenset[str]:
    tools = {
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    if not tools:
        raise ValueError(f"tool allowlist is empty: {path}")
    return frozenset(tools)


def request_method(payload: Any) -> str | None:
    return payload.get("method") if isinstance(payload, dict) else None


def requested_tool(payload: Any) -> str | None:
    if request_method(payload) != "tools/call":
        return None
    params = payload.get("params")
    return params.get("name") if isinstance(params, dict) else None


def disallowed_tool_call(
    payload: Any, allowed_tools: frozenset[str]
) -> tuple[dict[str, Any], str | None] | None:
    requests = payload if isinstance(payload, list) else [payload]
    for request in requests:
        if isinstance(request, dict) and request_method(request) == "tools/call":
            tool_name = requested_tool(request)
            if tool_name not in allowed_tools:
                return request, tool_name
    return None


def parse_instances(listing: str) -> dict[str, str]:
    """Map instance names to URLs from `canvas config list`, default instance first."""
    rows = re.findall(r"^(\S+)[ \t]+(https?://\S+)[ \t]*(\*?)", listing, re.MULTILINE)
    rows.sort(key=lambda row: row[2] != "*")
    return {name: url for name, url, _default in rows}


def load_instances(canvas: str, run: Runner = subprocess.run) -> dict[str, str]:
    completed = run([canvas, "config", "list"], capture_output=True, timeout=30)
    if completed.returncode != 0:
        return {}
    return parse_instances(completed.stdout.decode(errors="replace"))


def describe_instances(tool: dict[str, Any], instances: dict[str, str]) -> dict[str, Any]:
    """Tell clients which Canvas instances exist; the CLI's own schema does not."""
    if len(instances) < 2:
        return tool
    tool = copy.deepcopy(tool)
    schema = tool.get("inputSchema") or {}
    properties = schema.get("properties") or {}
    flags = (properties.get("flags") or {}).get("properties") or {}
    target = flags.get("instance") or properties.get("instance")
    if not isinstance(target, dict):
        return tool
    names = [f"{name} ({url})" for name, url in instances.items()]
    where = "flags.instance" if "instance" in flags else "instance"
    target["description"] = (
        f"Canvas instance name: {', '.join(names)}. Defaults to {next(iter(instances))}. "
        "IDs are only valid on the instance they came from."
    )
    tool["description"] = (
        f"{tool.get('description', '')}\n\nQueries one Canvas instance per call, chosen with "
        f"{where}: {', '.join(names)}. Defaults to {next(iter(instances))}; "
        "to cover every school, call once per instance."
    ).strip()
    return tool


def filter_tool_result(
    payload: Any, allowed_tools: frozenset[str], instances: dict[str, str] | None = None
) -> Any:
    """Filter a JSON-RPC tools/list result without changing other responses."""
    if not isinstance(payload, dict):
        return payload
    result = payload.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
        return payload
    result["tools"] = [
        tool
        for tool in result["tools"]
        if isinstance(tool, dict) and tool.get("name") in allowed_tools
    ]
    served = {tool.get("name") for tool in result["tools"]}
    result["tools"] += [
        definition
        for name, definition in LOCAL_TOOLS.items()
        if name in allowed_tools and name not in served
    ]
    result["tools"] = [describe_instances(tool, instances or {}) for tool in result["tools"]]
    return payload


def filter_tools_body(
    body: bytes,
    content_type: str,
    allowed_tools: frozenset[str],
    instances: dict[str, str] | None = None,
) -> bytes:
    """Filter either a JSON response or JSON payloads in an SSE response."""
    if "text/event-stream" not in content_type.lower():
        payload = json.loads(body)
        return json.dumps(
            filter_tool_result(payload, allowed_tools, instances), separators=(",", ":")
        ).encode()

    output: list[bytes] = []
    for line in body.splitlines(keepends=True):
        stripped = line.rstrip(b"\r\n")
        ending = line[len(stripped) :]
        if stripped.startswith(b"data:"):
            prefix, data = stripped.split(b":", 1)
            whitespace = data[: len(data) - len(data.lstrip())]
            payload = json.loads(data.lstrip())
            filtered = json.dumps(
                filter_tool_result(payload, allowed_tools, instances), separators=(",", ":")
            ).encode()
            line = prefix + b":" + whitespace + filtered + ending
        output.append(line)
    return b"".join(output)


def rpc_error(payload: Any, code: int, message: str) -> bytes:
    request_id = payload.get("id") if isinstance(payload, dict) else None
    response = {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
    return json.dumps(response, separators=(",", ":")).encode()


def rpc_tool_denied(payload: dict[str, Any], tool_name: str | None) -> bytes:
    name = tool_name if isinstance(tool_name, str) else "<missing>"
    return rpc_error(payload, -32601, f"Tool is not exposed by this MCP server: {name}")


def batch_calls_local_tool(payload: Any) -> bool:
    return isinstance(payload, list) and any(
        requested_tool(request) in LOCAL_TOOLS for request in payload
    )


def tool_error(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def canvas_failure(action: str, completed: subprocess.CompletedProcess) -> dict[str, Any]:
    detail = (completed.stderr or completed.stdout or b"").decode(errors="replace").strip()
    detail = detail.splitlines()[-1][:300] if detail else f"exit status {completed.returncode}"
    return tool_error(f"Canvas {action} failed: {detail}")


def fetch_canvas_file(
    arguments: Any,
    canvas: str,
    max_bytes: int,
    run: Runner = subprocess.run,
    instances: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Download one Canvas file into a private temp dir and return it as MCP content."""
    file_id = arguments.get("file_id") if isinstance(arguments, dict) else None
    file_id = str(file_id) if isinstance(file_id, (int, str)) else ""
    if not re.fullmatch(r"[0-9]+", file_id):
        return tool_error("file_id must be a numeric Canvas file ID")
    # Only configured names reach the command line, so this cannot inject an option.
    instance = arguments.get("instance") or None
    if instance is not None and (
        not isinstance(instance, str) or instance not in (instances or {})
    ):
        return tool_error(f"instance must be one of: {', '.join(instances or {})}")
    select = ["--instance", instance] if instance else []

    try:
        completed = run(
            [canvas, "files", "get", file_id, "--output", "json", "--quiet", *select],
            capture_output=True,
            timeout=CANVAS_TIMEOUT_SECONDS,
        )
        if completed.returncode != 0:
            return canvas_failure("file lookup", completed)
        metadata = json.loads(completed.stdout)
        if isinstance(metadata, list):
            metadata = metadata[0] if metadata else {}
        if not isinstance(metadata, dict):
            return tool_error("Canvas file lookup returned unexpected data")

        name = str(metadata.get("display_name") or metadata.get("filename") or file_id)
        mime_type = str(metadata.get("content-type") or "application/octet-stream")
        size = metadata.get("size")
        if isinstance(size, int) and size > max_bytes:
            return tool_error(f"{name} is {size} bytes; the fetch limit is {max_bytes} bytes")

        with tempfile.TemporaryDirectory(prefix="canvas-fetch-") as directory:
            # Fixed local name: the Canvas filename never touches the filesystem path.
            path = Path(directory) / "file"
            completed = run(
                [canvas, "files", "download", file_id, "--destination", str(path), "--quiet", *select],
                capture_output=True,
                timeout=CANVAS_TIMEOUT_SECONDS,
            )
            if completed.returncode != 0:
                return canvas_failure("file download", completed)
            if not path.is_file():
                return tool_error("Canvas file download produced no file")
            if path.stat().st_size > max_bytes:
                return tool_error(f"{name} exceeds the fetch limit of {max_bytes} bytes")
            data = path.read_bytes()
    except subprocess.TimeoutExpired:
        return tool_error(f"Canvas did not respond within {CANVAS_TIMEOUT_SECONDS} seconds")
    except (OSError, json.JSONDecodeError) as exc:
        return tool_error(f"Canvas file fetch failed: {exc}")

    encoded = base64.b64encode(data).decode("ascii")
    if mime_type.startswith("image/"):
        file_content: dict[str, Any] = {"type": "image", "data": encoded, "mimeType": mime_type}
    else:
        file_content = {
            "type": "resource",
            "resource": {
                "uri": f"canvas://{instance + '/' if instance else ''}files/{file_id}",
                "mimeType": mime_type,
                "blob": encoded,
            },
        }
    summary = {"type": "text", "text": f"{name} ({mime_type}, {len(data)} bytes)"}
    return {"content": [summary, file_content]}


class ToolFilterHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "CanvasMCPToolFilter/1.0"

    @property
    def filter_server(self) -> "ToolFilterServer":
        return self.server  # type: ignore[return-value]

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("tool-filter: " + fmt % args + "\n")

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0"))
        return self.rfile.read(length) if length else b""

    def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _upstream_headers(self) -> dict[str, str]:
        headers = {
            key: value
            for key, value in self.headers.items()
            if key.lower() not in HOP_BY_HOP_HEADERS and key.lower() != "host"
        }
        headers["Host"] = f"{self.filter_server.upstream_host}:{self.filter_server.upstream_port}"
        return headers

    def _origin_session_rejection(self) -> tuple[int, str, bytes] | None:
        """Ask the origin to validate this request's session with a ping.

        Local tools run here rather than in the origin, so without this a
        missing or expired Mcp-Session-Id would succeed instead of getting the
        origin's 4xx that tells the client to initialize again.
        """
        ping = b'{"jsonrpc":"2.0","id":"local-tool-session-check","method":"ping"}'
        headers = self._upstream_headers()
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(ping))
        connection = http.client.HTTPConnection(
            self.filter_server.upstream_host, self.filter_server.upstream_port, timeout=30
        )
        try:
            connection.request("POST", self.path, body=ping, headers=headers)
            response = connection.getresponse()
            body = response.read()
            if response.status == 200:
                return None
            content_type = response.getheader("Content-Type", "application/octet-stream")
            return response.status, content_type, body
        finally:
            connection.close()

    def _run_local_tool(self, tool: str, arguments: Any) -> dict[str, Any]:
        if tool != FETCH_TOOL:
            if self.filter_server.learningx is None:
                return tool_error("LearningX is not enabled on this server")
            return self.filter_server.learningx.call(tool, arguments)
        return fetch_canvas_file(
            arguments,
            self.filter_server.canvas,
            self.filter_server.max_fetch_bytes,
            instances=self.filter_server.instances,
        )

    def _serve_local(self, payload: dict[str, Any]) -> None:
        request_id = payload.get("id")
        if payload.get("jsonrpc") != "2.0" or "id" in payload and (
            isinstance(request_id, bool) or not isinstance(request_id, (int, str))
        ):
            self._send_bytes(400, "application/json", rpc_error(None, -32600, "Invalid Request"))
            return
        try:
            rejection = self._origin_session_rejection()
        except OSError as exc:
            self.log_error("origin session check failed: %s", exc)
            self._send_bytes(502, "application/json", rpc_error(payload, -32603, "Origin unavailable"))
            return
        if rejection is not None:
            self._send_bytes(*rejection)
            return
        if "id" not in payload:
            # A notification gets no response, so there is nothing to run.
            self._send_bytes(202, "application/json", b"")
            return

        params = payload["params"]
        result = self._run_local_tool(params["name"], params.get("arguments"))
        response = {"jsonrpc": "2.0", "id": request_id, "result": result}
        self._send_bytes(
            200, "application/json", json.dumps(response, separators=(",", ":")).encode()
        )

    def _proxy(self) -> None:
        body = self._read_body()
        payload: Any = None
        is_tools_list = False
        if body and "application/json" in self.headers.get("Content-Type", "application/json"):
            try:
                payload = json.loads(body)
                is_tools_list = request_method(payload) == "tools/list"
            except json.JSONDecodeError:
                pass

        denied = disallowed_tool_call(payload, self.filter_server.allowed_tools)
        if denied is not None:
            denied_request, tool_name = denied
            self._send_bytes(
                200, "application/json", rpc_tool_denied(denied_request, tool_name)
            )
            return

        if batch_calls_local_tool(payload):
            self._send_bytes(
                200,
                "application/json",
                rpc_error(None, -32600, "Tools served by the proxy cannot be called inside a batch"),
            )
            return

        if self.command == "POST" and requested_tool(payload) in LOCAL_TOOLS:
            self._serve_local(payload)
            return

        headers = self._upstream_headers()
        connection = http.client.HTTPConnection(
            self.filter_server.upstream_host, self.filter_server.upstream_port, timeout=300
        )
        try:
            connection.request(self.command, self.path, body=body or None, headers=headers)
            response = connection.getresponse()
            content_type = response.getheader("Content-Type", "application/octet-stream")

            if is_tools_list:
                filtered_body = filter_tools_body(
                    response.read(),
                    content_type,
                    self.filter_server.allowed_tools,
                    self.filter_server.instances,
                )
                self.send_response(response.status, response.reason)
                for key, value in response.getheaders():
                    if key.lower() not in HOP_BY_HOP_HEADERS | {"content-length"}:
                        self.send_header(key, value)
                self.send_header("Content-Length", str(len(filtered_body)))
                self.end_headers()
                self.wfile.write(filtered_body)
                return

            self.send_response(response.status, response.reason)
            response_length = response.getheader("Content-Length")
            for key, value in response.getheaders():
                if key.lower() not in HOP_BY_HOP_HEADERS:
                    self.send_header(key, value)
            use_chunks = response_length is None and self.command != "HEAD"
            if use_chunks:
                self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            if self.command != "HEAD":
                while chunk := response.read(64 * 1024):
                    if use_chunks:
                        self.wfile.write(f"{len(chunk):X}\r\n".encode() + chunk + b"\r\n")
                    else:
                        self.wfile.write(chunk)
                    self.wfile.flush()
                if use_chunks:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            self.log_error("upstream request failed: %s", exc)
            if not self.wfile.closed:
                self.close_connection = True
        finally:
            connection.close()

    do_GET = _proxy
    do_POST = _proxy
    do_DELETE = _proxy
    do_OPTIONS = _proxy
    do_HEAD = _proxy


class ToolFilterServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        upstream: tuple[str, int],
        allowed_tools: frozenset[str],
        canvas: str = "canvas",
        max_fetch_bytes: int = DEFAULT_MAX_FETCH_BYTES,
        instances: dict[str, str] | None = None,
        learningx_client: learningx.LearningX | None = None,
    ) -> None:
        super().__init__(address, ToolFilterHandler)
        self.upstream_host, self.upstream_port = upstream
        self.allowed_tools = allowed_tools
        self.canvas = canvas
        self.max_fetch_bytes = max_fetch_bytes
        self.instances = instances or {}
        self.learningx = learningx_client


def wait_for_origin(host: str, port: int, process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Canvas MCP origin exited with status {process.returncode}")
        try:
            with socket.create_connection((host, port), timeout=0.25):
                return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"Canvas MCP origin did not listen on {host}:{port}")


def parse_args() -> argparse.Namespace:
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8085)
    parser.add_argument("--origin-port", type=int, default=8086)
    parser.add_argument("--allowlist", type=Path, default=here / "allowed-tools.txt")
    parser.add_argument("--canvas", default=shutil.which("canvas") or "canvas")
    parser.add_argument("--max-fetch-bytes", type=int, default=DEFAULT_MAX_FETCH_BYTES)
    parser.add_argument(
        "--learningx-instance",
        default="",
        help="Canvas instance whose LearningX add-on to serve; ignored if not configured",
    )
    parser.add_argument("--log-level", default="info")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    allowed_tools = load_allowlist(args.allowlist)
    instances = load_instances(args.canvas)
    learningx_client = None
    if args.learningx_instance in instances:
        learningx_client = learningx.LearningX(
            args.canvas,
            args.learningx_instance,
            instances[args.learningx_instance],
            args.max_fetch_bytes,
        )
    else:
        allowed_tools -= learningx.TOOL_DEFINITIONS.keys()
    origin_command = [
        args.canvas,
        "mcp",
        "stream",
        "--host",
        "127.0.0.1",
        "--port",
        str(args.origin_port),
        "--readonly",
        "--log-level",
        args.log_level,
    ]
    origin = subprocess.Popen(origin_command)
    server: ToolFilterServer | None = None
    try:
        wait_for_origin("127.0.0.1", args.origin_port, origin)
        server = ToolFilterServer(
            (args.host, args.port),
            ("127.0.0.1", args.origin_port),
            allowed_tools,
            canvas=args.canvas,
            max_fetch_bytes=args.max_fetch_bytes,
            instances=instances,
            learningx_client=learningx_client,
        )

        def stop(_signum: int, _frame: Any) -> None:
            assert server is not None
            threading.Thread(target=server.shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        print(
            f"Canvas MCP tool filter listening on {args.host}:{args.port}; "
            f"exposing {len(allowed_tools)} tools",
            flush=True,
        )
        server.serve_forever()
        return 0
    finally:
        if server is not None:
            server.server_close()
        origin.terminate()
        try:
            origin.wait(timeout=10)
        except subprocess.TimeoutExpired:
            origin.kill()
            origin.wait()


if __name__ == "__main__":
    raise SystemExit(main())
