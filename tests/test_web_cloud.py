"""Unit and handler tests for dual-mode web server, account auth, admin panel, and guide."""
from __future__ import annotations

import io
import json
import os
import tempfile
import time
import unittest
from http.cookies import SimpleCookie
from unittest.mock import patch

from qmail_ticket import web_server


class _FakeWFile(io.BytesIO):
    pass


def _invoke_handler(
    method: str,
    path: str,
    body: dict | None = None,
    cookies: dict[str, str] | None = None,
) -> tuple[int, dict[str, list[str]], bytes]:
    """Invoke AppHandler directly without opening a TCP socket."""
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
    headers: dict[str, str] = {}
    if body is not None:
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(raw_body))
    if cookies:
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())

    handler = web_server.AppHandler.__new__(web_server.AppHandler)
    handler.path = path
    handler.headers = headers
    handler.rfile = io.BytesIO(raw_body)
    handler.wfile = _FakeWFile()
    handler._pending_cookies = []
    handler.request_version = "HTTP/1.1"
    handler.client_address = ("127.0.0.1", 12345)

    status_box = {"code": 200}
    resp_headers: dict[str, list[str]] = {}

    def send_response(code, message=None):
        status_box["code"] = code

    def send_header(k, v):
        resp_headers.setdefault(k.lower(), []).append(v)

    def end_headers():
        pass

    handler.send_response = send_response
    handler.send_header = send_header
    handler.end_headers = end_headers

    if method == "GET":
        handler.do_GET()
    elif method == "POST":
        handler.do_POST()
    elif method == "DELETE":
        handler.do_DELETE()
    else:
        raise ValueError(f"Unsupported method: {method}")

    return status_box["code"], resp_headers, handler.wfile.getvalue()


def _extract_cookie_map(resp_headers: dict[str, list[str]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in resp_headers.get("set-cookie", []):
        c = SimpleCookie()
        c.load(raw)
        for k, morsel in c.items():
            out[k] = morsel.value
    return out


class TestWebCloudMode(unittest.TestCase):
    def setUp(self):
        self._orig_output_dir = web_server.OUTPUT_DIR
        self._orig_config = dict(web_server.APP_CONFIG)
        self._tmpdir = tempfile.TemporaryDirectory()
        web_server.OUTPUT_DIR = self._tmpdir.name

    def tearDown(self):
        web_server.OUTPUT_DIR = self._orig_output_dir
        web_server.APP_CONFIG = self._orig_config
        self._tmpdir.cleanup()

    def test_meta_local_vs_cloud(self):
        web_server.APP_CONFIG = web_server._build_app_config(mode="local", auth_enabled=False, retention_hours=0)
        code, _, raw = _invoke_handler("GET", "/api/meta")
        self.assertEqual(code, 200)
        meta = json.loads(raw)
        self.assertEqual(meta["mode"], "local")
        self.assertTrue(meta["features"]["foxmail"])
        self.assertTrue(meta["features"]["openFolder"])
        self.assertTrue(meta["features"]["serverConfigPersistence"])
        self.assertFalse(meta["authRequired"])
        self.assertTrue(meta["authenticated"])

        web_server.APP_CONFIG = web_server._build_app_config(mode="cloud", auth_enabled=True, retention_hours=24)
        code, _, raw = _invoke_handler("GET", "/api/meta")
        self.assertEqual(code, 200)
        meta = json.loads(raw)
        self.assertEqual(meta["mode"], "cloud")
        self.assertFalse(meta["features"]["foxmail"])
        self.assertFalse(meta["features"]["openFolder"])
        self.assertFalse(meta["features"]["serverConfigPersistence"])
        self.assertTrue(meta["authRequired"])
        self.assertFalse(meta["authenticated"])
        self.assertIsNone(meta["user"])
        self.assertEqual(meta["retentionHours"], 24)

    def test_cloud_config_never_reads_or_writes_local_config(self):
        web_server.APP_CONFIG = web_server._build_app_config(mode="cloud", auth_enabled=False, retention_hours=24)
        with patch.object(web_server, "get_imap_config") as mock_get, \
                patch.object(web_server, "save_imap_config") as mock_save:
            code, _, raw = _invoke_handler("GET", "/api/config")
            self.assertEqual(code, 200)
            data = json.loads(raw)
            self.assertFalse(data["hasSaved"])
            self.assertTrue(data["cloudMode"])
            mock_get.assert_not_called()

            code, _, raw = _invoke_handler("POST", "/api/config", body={"email": "a@qq.com", "code": "1234567890123456"})
            self.assertEqual(code, 200)
            data = json.loads(raw)
            self.assertFalse(data["persisted"])
            mock_save.assert_not_called()

    def test_cloud_rejects_foxmail_and_open_folder(self):
        web_server.APP_CONFIG = web_server._build_app_config(mode="cloud", auth_enabled=False, retention_hours=24)
        code, _, raw = _invoke_handler("POST", "/api/fetch", body={"source": "foxmail"})
        self.assertEqual(code, 400)
        self.assertIn("Foxmail", json.loads(raw)["error"])

        code, _, raw = _invoke_handler("POST", "/api/tasks/abc12345/open-folder", body={})
        self.assertEqual(code, 400)
        self.assertIn("Finder", json.loads(raw)["error"])

    def test_cloud_session_isolation_when_auth_disabled(self):
        web_server.APP_CONFIG = web_server._build_app_config(mode="cloud", auth_enabled=False, retention_hours=24)
        sid_a = "a" * 24
        sid_b = "b" * 24

        task_dir_a = os.path.join(web_server.OUTPUT_DIR, "sessions", sid_a, "taskaaaa")
        os.makedirs(task_dir_a, exist_ok=True)
        manifest_a = {
            "taskId": "taskaaaa",
            "createdAt": "2026-12-30 10:00",
            "source": "imap",
            "startDate": "2026-12-01",
            "endDate": "2026-12-30",
            "tickets": [{
                "travelDate": "2026-12-10",
                "carrier": "G1234",
                "route": "成都东-重庆北",
                "amount": 154.0,
                "ticketType": "火车",
                "vehicle": "二等座",
                "item": "票价",
                "invoiceNo": "123",
                "parseSource": "xbrl_pdf",
                "status": "ok",
                "note": "",
                "fileStem": "2026-12-10-成都东-重庆北",
                "jpgName": "sample.jpg",
                "pdfName": "",
            }],
        }
        web_server._save_task_manifest("taskaaaa", manifest_a, base_dir=os.path.join(web_server.OUTPUT_DIR, "sessions", sid_a))
        with open(os.path.join(task_dir_a, "sample.jpg"), "wb") as f:
            f.write(b"\xff\xd8\xff\xe0fakejpg")

        code, _, raw = _invoke_handler("GET", "/api/tasks", cookies={"qmail_sid": sid_a})
        self.assertEqual(code, 200)
        self.assertEqual(len(json.loads(raw)["tasks"]), 1)

        code, _, raw = _invoke_handler("GET", "/api/tasks", cookies={"qmail_sid": sid_b})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["tasks"], [])

        code, _, _ = _invoke_handler("DELETE", "/api/tasks/taskaaaa", cookies={"qmail_sid": sid_b})
        self.assertEqual(code, 404)
        self.assertTrue(os.path.isdir(task_dir_a))

    def test_admin_auth_and_user_management(self):
        web_server.APP_CONFIG = web_server._build_app_config(
            mode="cloud",
            auth_enabled=True,
            admin_user="admin",
            admin_pass="7758521",
            retention_hours=24,
        )

        # Public endpoints remain accessible
        for pub in ("/api/health", "/api/meta", "/api/auth/status", "/guide"):
            code, _, _ = _invoke_handler("GET", pub)
            self.assertEqual(code, 200, f"{pub} should be public")

        # Protected endpoints require login
        for priv in ("/api/tasks", "/api/admin/users", "/output/foo/bar.jpg"):
            code, _, _ = _invoke_handler("GET", priv)
            self.assertEqual(code, 401, f"{priv} should require login")

        # Wrong password rejected
        code, _, _ = _invoke_handler("POST", "/api/auth/login", body={"username": "admin", "password": "wrong"})
        self.assertEqual(code, 401)

        # Admin login succeeds
        code, hdrs, raw = _invoke_handler("POST", "/api/auth/login", body={"username": "admin", "password": "7758521"})
        self.assertEqual(code, 200)
        body = json.loads(raw)
        self.assertTrue(body["ok"])
        self.assertEqual(body["user"]["username"], "admin")
        self.assertEqual(body["user"]["role"], "admin")
        admin_cookies = _extract_cookie_map(hdrs)
        self.assertIn("qmail_auth", admin_cookies)

        # Admin creates regular user
        code, _, raw = _invoke_handler(
            "POST",
            "/api/admin/users",
            body={"username": "alice", "password": "pass1234", "note": "财务部"},
            cookies=admin_cookies,
        )
        self.assertEqual(code, 201)
        self.assertEqual(json.loads(raw)["user"]["role"], "user")

        # Duplicate user rejected
        code, _, _ = _invoke_handler(
            "POST",
            "/api/admin/users",
            body={"username": "alice", "password": "otherpass"},
            cookies=admin_cookies,
        )
        self.assertEqual(code, 400)

        # Listing users never exposes hashes or salts
        code, _, raw = _invoke_handler("GET", "/api/admin/users", cookies=admin_cookies)
        self.assertEqual(code, 200)
        users_list = json.loads(raw)["users"]
        self.assertEqual([u["username"] for u in users_list], ["admin", "alice"])
        for u in users_list:
            self.assertNotIn("passwordHash", u)
            self.assertNotIn("salt", u)

        # Cannot delete admin
        code, _, _ = _invoke_handler("DELETE", "/api/admin/users/admin", cookies=admin_cookies)
        self.assertEqual(code, 400)

        # Regular user alice logs in
        code, hdrs, raw = _invoke_handler("POST", "/api/auth/login", body={"username": "alice", "password": "pass1234"})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["user"]["role"], "user")
        alice_cookies = _extract_cookie_map(hdrs)

        # Alice can access tasks but gets 403 on admin endpoints
        code, _, _ = _invoke_handler("GET", "/api/tasks", cookies=alice_cookies)
        self.assertEqual(code, 200)
        code, _, _ = _invoke_handler("GET", "/api/admin/users", cookies=alice_cookies)
        self.assertEqual(code, 403)
        code, _, _ = _invoke_handler("POST", "/api/admin/users", body={"username": "bob", "password": "pass1234"}, cookies=alice_cookies)
        self.assertEqual(code, 403)
        code, _, _ = _invoke_handler("DELETE", "/api/admin/users/alice", cookies=alice_cookies)
        self.assertEqual(code, 403)

        # Per-user data isolation between admin and alice
        admin_task_dir = os.path.join(web_server.OUTPUT_DIR, "users", "admin")
        os.makedirs(admin_task_dir, exist_ok=True)
        web_server._save_task_manifest(
            "task0001",
            {
                "taskId": "task0001",
                "createdAt": "2026-12-30 10:00",
                "source": "imap",
                "startDate": "",
                "endDate": "",
                "tickets": [{
                    "travelDate": "2026-12-10", "carrier": "G1", "route": "A-B", "amount": 100.0,
                    "ticketType": "火车", "vehicle": "二等座", "item": "票价", "invoiceNo": "1",
                    "parseSource": "xbrl_pdf", "status": "ok", "note": "", "fileStem": "f", "jpgName": "", "pdfName": "",
                }],
            },
            base_dir=admin_task_dir,
        )
        code, _, raw = _invoke_handler("GET", "/api/tasks", cookies=admin_cookies)
        self.assertEqual(len(json.loads(raw)["tasks"]), 1)
        code, _, raw = _invoke_handler("GET", "/api/tasks", cookies=alice_cookies)
        self.assertEqual(json.loads(raw)["tasks"], [])

        # Admin resets alice's password -> old fails, new works
        code, _, _ = _invoke_handler(
            "POST", "/api/admin/users/alice/password", body={"password": "newpass99"}, cookies=admin_cookies
        )
        self.assertEqual(code, 200)
        code, _, _ = _invoke_handler("POST", "/api/auth/login", body={"username": "alice", "password": "pass1234"})
        self.assertEqual(code, 401)
        code, _, _ = _invoke_handler("POST", "/api/auth/login", body={"username": "alice", "password": "newpass99"})
        self.assertEqual(code, 200)

        # Admin deletes alice -> existing cookie is invalidated immediately
        code, _, _ = _invoke_handler("DELETE", "/api/admin/users/alice", cookies=admin_cookies)
        self.assertEqual(code, 200)
        code, _, _ = _invoke_handler("GET", "/api/tasks", cookies=alice_cookies)
        self.assertEqual(code, 401)

    def test_clear_all_tasks_preserves_users_and_secret(self):
        web_server.APP_CONFIG = web_server._build_app_config(mode="local", auth_enabled=True, admin_user="admin", admin_pass="7758521")
        code, hdrs, _ = _invoke_handler("POST", "/api/auth/login", body={"username": "admin", "password": "7758521"})
        self.assertEqual(code, 200)
        cookies = _extract_cookie_map(hdrs)

        # Create a fake task dir and a cloud users dir
        os.makedirs(os.path.join(web_server.OUTPUT_DIR, "abcd1234"), exist_ok=True)
        os.makedirs(os.path.join(web_server.OUTPUT_DIR, "users", "admin"), exist_ok=True)

        code, _, raw = _invoke_handler("POST", "/api/tasks/clear", body={}, cookies=cookies)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["removedCount"], 1)
        self.assertTrue(os.path.isfile(os.path.join(web_server.OUTPUT_DIR, "users.json")))
        self.assertTrue(os.path.isfile(os.path.join(web_server.OUTPUT_DIR, ".auth_secret")))
        self.assertTrue(os.path.isdir(os.path.join(web_server.OUTPUT_DIR, "users", "admin")))

    def test_guide_route_and_admin_panel_present(self):
        for route in ("/", "/guide", "/guide/"):
            code, _, raw = _invoke_handler("GET", route)
            self.assertEqual(code, 200)
            html = raw.decode("utf-8")
            self.assertIn('id="view-guide"', html)
            self.assertIn('id="view-admin"', html)
            self.assertIn("IMAP/SMTP", html)
            self.assertIn("全部邮件", html)
            self.assertIn("16 位授权码", html)
            self.assertIn("mail.qq.com", html)

    def test_cleanup_expired_sessions_and_user_tasks(self):
        expired_ts = time.time() - 30 * 3600

        old_session = os.path.join(web_server.OUTPUT_DIR, "sessions", "0" * 24)
        fresh_session = os.path.join(web_server.OUTPUT_DIR, "sessions", "1" * 24)
        os.makedirs(old_session, exist_ok=True)
        os.makedirs(fresh_session, exist_ok=True)
        old_s_file = os.path.join(old_session, "old.txt")
        with open(old_s_file, "w") as f:
            f.write("old")
        os.utime(old_s_file, (expired_ts, expired_ts))
        os.utime(old_session, (expired_ts, expired_ts))

        old_user_task = os.path.join(web_server.OUTPUT_DIR, "users", "alice", "oldtask1")
        fresh_user_task = os.path.join(web_server.OUTPUT_DIR, "users", "alice", "newtask1")
        os.makedirs(old_user_task, exist_ok=True)
        os.makedirs(fresh_user_task, exist_ok=True)
        old_u_file = os.path.join(old_user_task, "m.json")
        with open(old_u_file, "w") as f:
            f.write("{}")
        os.utime(old_u_file, (expired_ts, expired_ts))
        os.utime(old_user_task, (expired_ts, expired_ts))

        removed = web_server._cleanup_expired_sessions(web_server.OUTPUT_DIR, retention_hours=24, force=True)
        self.assertEqual(removed, 2)
        self.assertFalse(os.path.exists(old_session))
        self.assertTrue(os.path.exists(fresh_session))
        self.assertFalse(os.path.exists(old_user_task))
        self.assertTrue(os.path.exists(fresh_user_task))


if __name__ == "__main__":
    unittest.main()
