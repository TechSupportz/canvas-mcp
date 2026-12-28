import base64
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

import mcp_tool_filter
from mcp_tool_filter import (
    FETCH_TOOL,
    ToolFilterServer,
    batch_calls_local_tool,
    disallowed_tool_call,
    fetch_canvas_file,
    filter_tools_body,
    load_allowlist,
    parse_instances,
    requested_tool,
    rpc_tool_denied,
)


class ToolFilterTests(unittest.TestCase):
    def test_load_allowlist_ignores_comments_and_blanks(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tools.txt"
            path.write_text("# comment\n\ncanvas_users_me\n canvas_courses_list \n")
            self.assertEqual(
                load_allowlist(path), {"canvas_users_me", "canvas_courses_list"}
            )

    def test_filters_json_tool_list(self):
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "result": {
                    "tools": [
                        {"name": "canvas_users_me"},
                        {"name": "canvas_accounts_list"},
                    ]
                },
            }
        ).encode()
        result = json.loads(
            filter_tools_body(body, "application/json", frozenset({"canvas_users_me"}))
        )
        self.assertEqual(result["result"]["tools"], [{"name": "canvas_users_me"}])

    def test_filters_sse_tool_list(self):
        body = b'event: message\ndata: {"result":{"tools":[{"name":"keep"},{"name":"drop"}]}}\n\n'
        result = filter_tools_body(body, "text/event-stream", frozenset({"keep"}))
        self.assertIn(b'{"name":"keep"}', result)
        self.assertNotIn(b'{"name":"drop"}', result)

    def test_extracts_called_tool_and_builds_denial(self):
        payload = {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "canvas_accounts_list", "arguments": {}},
        }
        self.assertEqual(requested_tool(payload), "canvas_accounts_list")
        denial = json.loads(rpc_tool_denied(payload, requested_tool(payload)))
        self.assertEqual(denial["id"], 9)
        self.assertEqual(denial["error"]["code"], -32601)

    def test_rejects_missing_tool_name_and_batch_bypass(self):
        missing_name = {"id": 1, "method": "tools/call", "params": {}}
        batch = [{"method": "ping"}, missing_name]
        denied = disallowed_tool_call(batch, frozenset({"canvas_users_me"}))
        self.assertEqual(denied, (missing_name, None))


    def test_advertises_fetch_tool_only_when_allowlisted(self):
        body = b'{"result":{"tools":[{"name":"canvas_users_me"}]}}'
        listed = json.loads(
            filter_tools_body(body, "application/json", frozenset({"canvas_users_me", FETCH_TOOL}))
        )
        self.assertEqual(
            [tool["name"] for tool in listed["result"]["tools"]], ["canvas_users_me", FETCH_TOOL]
        )
        unlisted = json.loads(
            filter_tools_body(body, "application/json", frozenset({"canvas_users_me"}))
        )
        self.assertEqual(unlisted["result"]["tools"], [{"name": "canvas_users_me"}])

    def test_detects_fetch_tool_in_batch(self):
        call = {"method": "tools/call", "params": {"name": FETCH_TOOL}}
        self.assertTrue(batch_calls_local_tool([{"method": "ping"}, call]))
        self.assertFalse(batch_calls_local_tool(call))


INSTANCES = {"a": "https://a.example", "b": "https://b.example"}


class InstanceTests(unittest.TestCase):
    def test_parses_config_list_with_default_first(self):
        listing = (
            "NAME   URL   DEFAULT   DESCRIPTION\n-----------\n"
            "b      https://b.example             \n"
            "a      https://a.example    *        \n\nTotal: 2 instance(s)\n"
        )
        self.assertEqual(list(parse_instances(listing).items()), list(INSTANCES.items()))

    def test_describes_instances_only_when_there_is_a_choice(self):
        tool = {
            "name": "t",
            "description": "List.",
            "inputSchema": {
                "properties": {"flags": {"properties": {"instance": {"type": "string"}}}}
            },
        }
        body = json.dumps({"result": {"tools": [tool]}}).encode()
        allowed = frozenset({"t", FETCH_TOOL})
        listed = json.loads(filter_tools_body(body, "application/json", allowed, INSTANCES))
        for described in listed["result"]["tools"]:
            self.assertIn("b (https://b.example)", described["description"])
        single = json.loads(
            filter_tools_body(body, "application/json", allowed, {"a": "https://a.example"})
        )
        self.assertEqual(single["result"]["tools"], [tool, mcp_tool_filter.FETCH_TOOL_DEFINITION])


class FakeCanvas:
    def __init__(self, metadata, data=b"%PDF-1.7 test", download_status=0):
        self.metadata = metadata
        self.data = data
        self.download_status = download_status
        self.commands = []

    def __call__(self, command, **_kwargs):
        self.commands.append(command)
        if command[1:3] == ["files", "get"]:
            return subprocess.CompletedProcess(command, 0, json.dumps(self.metadata).encode(), b"")
        if self.download_status:
            return subprocess.CompletedProcess(command, self.download_status, b"", b"Error: 404 Not Found")
        Path(command[command.index("--destination") + 1]).write_bytes(self.data)
        return subprocess.CompletedProcess(command, 0, b"", b"")


class FetchCanvasFileTests(unittest.TestCase):
    pdf = {"display_name": "Quiz2-practice.pdf", "content-type": "application/pdf", "size": 13}

    def test_returns_pdf_as_embedded_blob_resource(self):
        canvas = FakeCanvas(self.pdf)
        result = fetch_canvas_file({"file_id": 10478208}, "canvas", 1024, run=canvas)
        self.assertNotIn("isError", result)
        resource = result["content"][1]["resource"]
        self.assertEqual(resource["uri"], "canvas://files/10478208")
        self.assertEqual(resource["mimeType"], "application/pdf")
        self.assertEqual(base64.b64decode(resource["blob"]), b"%PDF-1.7 test")
        self.assertIn("Quiz2-practice.pdf", result["content"][0]["text"])

    def test_returns_images_as_image_content(self):
        canvas = FakeCanvas({"display_name": "a.png", "content-type": "image/png"}, b"png")
        result = fetch_canvas_file({"file_id": "42"}, "canvas", 1024, run=canvas)
        self.assertEqual(result["content"][1], {"type": "image", "data": "cG5n", "mimeType": "image/png"})

    def test_fetches_from_selected_instance(self):
        canvas = FakeCanvas(self.pdf)
        result = fetch_canvas_file(
            {"file_id": 7, "instance": "b"}, "canvas", 1024, run=canvas, instances=INSTANCES
        )
        self.assertEqual(result["content"][1]["resource"]["uri"], "canvas://b/files/7")
        self.assertEqual(len(canvas.commands), 2)
        for command in canvas.commands:
            self.assertEqual(command[-2:], ["--instance", "b"])

    def test_rejects_unconfigured_instance_without_running_canvas(self):
        canvas = FakeCanvas(self.pdf)
        for instance in ["nope", "--config=/tmp/x", ["b"], 5]:
            result = fetch_canvas_file(
                {"file_id": 7, "instance": instance},
                "canvas", 1024, run=canvas, instances=INSTANCES,
            )
            self.assertTrue(result["isError"])
        self.assertEqual(canvas.commands, [])

    def test_rejects_non_numeric_file_id_without_running_canvas(self):
        canvas = FakeCanvas(self.pdf)
        for file_id in ["--help", "1; rm -rf /", None, 1.5, ""]:
            result = fetch_canvas_file({"file_id": file_id}, "canvas", 1024, run=canvas)
            self.assertTrue(result["isError"])
        self.assertEqual(canvas.commands, [])

    def test_enforces_size_limit_before_download(self):
        canvas = FakeCanvas({**self.pdf, "size": 5000})
        result = fetch_canvas_file({"file_id": 1}, "canvas", 1024, run=canvas)
        self.assertTrue(result["isError"])
        self.assertEqual(len(canvas.commands), 1)

    def test_reports_download_failure(self):
        canvas = FakeCanvas(self.pdf, download_status=1)
        result = fetch_canvas_file({"file_id": 1}, "canvas", 1024, run=canvas)
        self.assertTrue(result["isError"])
        self.assertIn("404 Not Found", result["content"][0]["text"])


class FakeOrigin(BaseHTTPRequestHandler):
    """Accepts only session "good", like canvas mcp stream after initialize."""

    protocol_version = "HTTP/1.1"

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.headers.get("Mcp-Session-Id") == "good":
            body, status = b'{"jsonrpc":"2.0","id":1,"result":{}}', 200
        else:
            body, status = b"session not found", 404
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class FetchHandlerTests(unittest.TestCase):
    def setUp(self):
        self.origin = ThreadingHTTPServer(("127.0.0.1", 0), FakeOrigin)
        self.proxy = ToolFilterServer(
            ("127.0.0.1", 0), self.origin.server_address, frozenset({FETCH_TOOL})
        )
        for server in (self.origin, self.proxy):
            threading.Thread(target=server.serve_forever, daemon=True).start()
        patcher = mock.patch.object(
            mcp_tool_filter, "fetch_canvas_file", return_value={"content": []}
        )
        self.fetch = patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        for server in (self.proxy, self.origin):
            server.shutdown()
            server.server_close()

    def post(self, payload, session="good"):
        connection = http.client.HTTPConnection(*self.proxy.server_address, timeout=5)
        headers = {"Content-Type": "application/json"}
        if session:
            headers["Mcp-Session-Id"] = session
        connection.request("POST", "/mcp", body=json.dumps(payload), headers=headers)
        response = connection.getresponse()
        result = response.status, response.read()
        connection.close()
        return result

    def call(self, **overrides):
        return {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": FETCH_TOOL, "arguments": {"file_id": 1}},
            **overrides,
        }

    def test_valid_session_runs_fetch(self):
        status, body = self.post(self.call())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"jsonrpc": "2.0", "id": 7, "result": {"content": []}})
        self.fetch.assert_called_once()

    def test_missing_or_unknown_session_gets_origin_rejection(self):
        for session in (None, "expired"):
            status, body = self.post(self.call(), session=session)
            self.assertEqual((status, body), (404, b"session not found"))
        self.fetch.assert_not_called()

    def test_invalid_envelope_is_rejected_without_fetch(self):
        for payload in (self.call(jsonrpc="1.0"), self.call(id={"x": 1}), self.call(id=True)):
            status, _body = self.post(payload)
            self.assertEqual(status, 400)
        self.fetch.assert_not_called()

    def test_notification_is_accepted_without_fetch(self):
        payload = self.call()
        del payload["id"]
        status, body = self.post(payload)
        self.assertEqual((status, body), (202, b""))
        self.fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
