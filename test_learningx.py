import base64
import io
import json
import subprocess
import unittest
from email.message import Message
import urllib.error

from learningx import PREFIX, LearningX, LearningXError

BASE = "https://learn.school.example"
MODULES = [{"title": "Week 1", "module_items": [{
    "title": "Lecture1", "content_type": "attendance_item", "completed": False,
    "content_data": {
        "due_at": "2027-01-02T00:00:00Z", "use_attendance": True, "user_login": "secret",
        "item_content_data": {
            "content_id": "abc123", "view_url": "https://cms.school.example/em/abc123",
            "file_name": "Lecture1.pdf",
        },
    },
}]}]


class Response(io.BytesIO):
    def __init__(self, body, content_type="application/octet-stream"):
        super().__init__(body)
        self.headers = Message()
        self.headers["Content-Type"] = content_type


class LearningXTests(unittest.TestCase):
    def setUp(self):
        self.client = LearningX("canvas", "hy", BASE, 1024)
        self.client._launch = lambda course: "token"
        self.requests = []
        self.link = "/get?id=abc123"
        self.file = Response(b"%PDF-1.7 x")
        self.client._open = self.open

    def open(self, url, jar=None, data=None, headers=None):
        self.assertIsNone(data)
        self.requests.append(url)
        if "content.php" in url:
            return Response(f"<c><content_download_uri>{self.link}</content_download_uri></c>".encode())
        if url.startswith("https://cms."):
            return self.file
        return Response(json.dumps([] if url.endswith("/resources") else MODULES).encode())

    def call(self, name, **arguments):
        return self.client.call(PREFIX + name, arguments)

    def test_weekly_plan_keeps_dates_and_drops_private_fields(self):
        text = self.call("weekly_plan", course_id=1)["content"][0]["text"]
        item = json.loads(text)[0]["items"][0]
        self.assertEqual(item["due_at"], "2027-01-02T00:00:00Z")
        self.assertEqual(item["file"]["content_id"], "abc123")
        self.assertNotIn("secret", text)

    def test_fetches_pdf(self):
        result = self.call("files_fetch", course_id=1, content_id="abc123")
        resource = result["content"][1]["resource"]
        self.assertEqual(resource["mimeType"], "application/pdf")
        self.assertEqual(base64.b64decode(resource["blob"]), b"%PDF-1.7 x")

    def test_refuses_content_outside_the_course(self):
        self.assertTrue(self.call("files_fetch", course_id=1, content_id="other")["isError"])
        self.assertFalse(any("cms." in url for url in self.requests))

    def test_refuses_undownloadable_recorded_and_oversized_files(self):
        self.link = ""
        self.assertTrue(self.call("files_fetch", course_id=1, content_id="abc123")["isError"])
        self.link = "/get"
        for self.file in (Response(b"x", "video/mp4"), Response(b"x" * 2000), Response(b"x", "text/html")):
            self.assertTrue(self.call("files_fetch", course_id=1, content_id="abc123")["isError"])

    def test_rejects_bad_ids_without_a_request(self):
        for arguments in ({}, {"course_id": "1/../2"}, {"course_id": 1, "board_id": "1?x=", "post_id": 2}):
            self.assertTrue(self.call("posts_get", **arguments)["isError"])
        self.assertEqual(self.requests, [])

    def test_refreshes_an_expired_token_once(self):
        launches = []
        self.client._launch = lambda course: launches.append(course) or f"t{len(launches)}"

        def expired(url, headers=None, **_):
            if headers["Authorization"] == "Bearer t1":
                raise urllib.error.HTTPError(url, 401, "", Message(), None)
            return Response(b"[]")

        self.client._open = expired
        self.assertNotIn("isError", self.call("resources_list", course_id=1))
        self.assertEqual(len(launches), 2)

    def test_stays_on_the_schools_https_site(self):
        self.client._check_url("https://cms.school.example/x")
        for url in ("http://cms.school.example/", "https://evil.example/", "https://xschool.example/", "file:///etc/passwd"):
            with self.assertRaises(LearningXError):
                self.client._check_url(url)

    def test_launch_skips_attendance_tabs(self):
        calls = []

        def run(command, **_):
            calls.append(command[3])
            tabs = [{"id": "context_external_tool_1", "label": "Lecture/Attendance"}, {"id": "home", "label": "Home"}]
            return subprocess.CompletedProcess(command, 0, json.dumps({"status_code": 200, "body": tabs}).encode(), b"")

        client = LearningX("canvas", "hy", BASE, 1024, run=run)
        with self.assertRaises(LearningXError):
            client._launch("1")
        self.assertEqual(calls, ["/api/v1/courses/1/tabs"])


if __name__ == "__main__":
    unittest.main()
