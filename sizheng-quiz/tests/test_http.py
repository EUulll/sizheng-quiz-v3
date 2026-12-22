"""HTTP integration tests for the sizheng-quiz backend (stdlib unittest only).

Run from the repository root:
    python3 -m unittest tests.test_http -v
"""

from __future__ import annotations

import hashlib
import http.client
import http.cookiejar
import importlib.resources
import json
import os
import queue
import re
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app import db  # noqa: E402

IS_WINDOWS = os.name == "nt"
PASSCODE = "test-passcode-abc123"
NO_CONFIG_PATH = os.path.join(tempfile.gettempdir(), "sizheng-quiz-test-no-config.json")

SINGLE_ID = "b6aa660f43fccc8f"
SINGLE2_ID = "1111111111111111"
MULTI_ID = "2222222222222222"
MULTI5_ID = "3333333333333333"
SUFFIX_ID = "4444444444444444-2"

CSP_EXPECTED = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
)


def _q(qid, qtype, ch_code, ch_title, ch_order, section_order, number, global_order,
       stem, option_texts, answer_keys):
    keys = [chr(ord("A") + i) for i in range(len(option_texts))]
    return {
        "id": qid,
        "type": qtype,
        "chapter_code": ch_code,
        "chapter_title": ch_title,
        "chapter_order": ch_order,
        "section_order": section_order,
        "number": number,
        "global_order": global_order,
        "stem": stem,
        "options": [{"key": k, "text": t} for k, t in zip(keys, option_texts)],
        "answer_keys": answer_keys,
        "source_ref": "%s/%s/%d" % (ch_title, "单选" if qtype == "single" else "多选", number),
    }


def default_questions():
    return [
        _q(SINGLE_ID, "single", "intro", "绪论", 0, 0, 1, 0,
           "第1题题干", ["选项A", "选项B", "选项C", "选项D"], ["A"]),
        _q(SINGLE2_ID, "single", "intro", "绪论", 0, 0, 2, 1,
           "第2题题干", ["选项A", "选项B", "选项C", "选项D"], ["B"]),
        _q(MULTI_ID, "multi", "ch1", "第一章", 1, 1, 1, 2,
           "第3题多选题干", ["选项A", "选项B", "选项C", "选项D"], ["A", "C"]),
        _q(MULTI5_ID, "multi", "ch1", "第一章", 1, 1, 2, 3,
           "第4题五选项多选题干", ["选项A", "选项B", "选项C", "选项D", "选项E"],
           ["A", "B", "C", "D", "E"]),
        _q(SUFFIX_ID, "single", "ch1", "第一章", 1, 0, 1, 4,
           "第5题题干", ["选项A", "选项B", "选项C", "选项D"], ["D"]),
    ]


DEFAULT_CHAPTERS = [
    {"code": "intro", "title": "绪论", "order": 0, "count": 2},
    {"code": "ch1", "title": "第一章", "order": 1, "count": 3},
]


def write_fixture(path, bank_version="test-bank-v1", questions=None, chapters=None):
    if questions is None:
        questions = default_questions()
    if chapters is None:
        chapters = DEFAULT_CHAPTERS
    data = {
        "schema": 1,
        "bank_version": bank_version,
        "source": {"input_sha256": "0" * 64, "expected_total": len(questions)},
        "chapters": chapters,
        "questions": questions,
    }
    Path(path).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return str(path)


class Response:
    def __init__(self, status, headers, body: bytes):
        self.status = status
        self.headers = headers
        self.body = body

    @property
    def json(self):
        return json.loads(self.body.decode("utf-8")) if self.body else None

    @property
    def text(self):
        return self.body.decode("utf-8", "replace")

    def header(self, name):
        return self.headers.get(name)

    def headers_all(self, name):
        return self.headers.get_all(name) or []


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ApiClient:
    def __init__(self, base_url, cookie_jar=None):
        self.base_url = base_url
        self.jar = cookie_jar if cookie_jar is not None else http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar), _NoRedirect()
        )

    def set_base_url(self, base_url):
        self.base_url = base_url

    def request(self, method, path, body=None, headers=None):
        hdrs = dict(headers or {})
        data = None
        if isinstance(body, (dict, list)):
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            if not any(k.lower() == "content-type" for k in hdrs):
                hdrs["Content-Type"] = "application/json"
        elif isinstance(body, bytes):
            data = body
        req = urllib.request.Request(self.base_url + path, data=data, headers=hdrs, method=method)
        try:
            resp = self.opener.open(req, timeout=15)
            try:
                raw = resp.read()
                return Response(resp.status, resp.headers, raw)
            finally:
                resp.close()
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read()
                return Response(exc.code, exc.headers, raw)
            finally:
                exc.close()


def raw_request(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        return Response(resp.status, resp.headers, data)
    finally:
        conn.close()


def _pump_lines(stream, q):
    try:
        for line in iter(stream.readline, ""):
            q.put(line.rstrip("\n"))
    except Exception:
        pass
    finally:
        q.put(None)


class ServerHandle:
    def __init__(self, proc, port, data_dir, line_queue, pending=None):
        self.proc = proc
        self.port = port
        self.data_dir = Path(data_dir)
        self.base_url = "http://127.0.0.1:%d" % port
        self._q = line_queue
        self._pending = list(pending or [])
        self._stopped = False

    def read_line(self, timeout=3.0):
        if self._pending:
            return self._pending.pop(0)
        try:
            return self._q.get(timeout=timeout)
        except queue.Empty:
            return None

    def stop(self):
        if self._stopped:
            return
        self._stopped = True
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        for stream in (self.proc.stdout, self.proc.stderr):
            try:
                stream.close()
            except Exception:
                pass


def clean_env(env_extra=None, *, py_path=True):
    env = os.environ.copy()
    for key in (
        "SZ_QUIZ_PASSCODE", "SZ_QUIZ_CONFIG", "SZ_QUIZ_DATA_DIR",
        "SZ_QUIZ_SESSION_DAYS", "SZ_QUIZ_HOST", "SZ_QUIZ_PORT",
        "SZ_QUIZ_LOGIN_DELAY", "SZ_QUIZ_COOKIE_SECURE", "SZ_QUIZ_QUESTIONS_JSON",
        "XDG_DATA_HOME",
    ):
        env.pop(key, None)
    if py_path:
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + existing if existing else "")
    env["SZ_QUIZ_PASSCODE"] = PASSCODE
    env["SZ_QUIZ_LOGIN_DELAY"] = "0"
    env["SZ_QUIZ_CONFIG"] = NO_CONFIG_PATH
    if env_extra:
        for key, value in env_extra.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = str(value)
    return env


def launch_server_process(cmd, env, cwd=None, timeout=25.0):
    """Start a server subprocess and wait for its 'Listening on ...' banner line."""
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd or REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    line_q = queue.Queue()
    threading.Thread(
        target=_pump_lines, args=(proc.stdout, line_q), daemon=True
    ).start()
    lines = []
    port = None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            item = line_q.get(timeout=0.2)
        except queue.Empty:
            continue
        if item is None:
            break
        lines.append(item)
        match = re.match(r"^Listening on http://(.+):(\d+)$", item)
        if match:
            port = int(match.group(2))
            break
    if port is None:
        stderr = ""
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            stderr = proc.stderr.read()
        except Exception:
            pass
        raise RuntimeError(
            "server failed to start: stdout=%r stderr=%r" % (lines, stderr)
        )
    return proc, port, line_q, lines


def start_server(data_dir, fixture_path=None, *, env=None, extra_args=None,
                 cwd=None, include_data_dir_arg=True):
    env_full = clean_env(env)
    if fixture_path is not None:
        env_full["SZ_QUIZ_QUESTIONS_JSON"] = str(fixture_path)
    cmd = [sys.executable, "-m", "app.server", "--host", "127.0.0.1", "--port", "0"]
    if include_data_dir_arg:
        cmd += ["--data-dir", str(data_dir)]
    if extra_args:
        cmd += list(extra_args)
    proc, port, line_q, lines = launch_server_process(cmd, env_full, cwd=cwd)
    handle = ServerHandle(proc, port, data_dir, line_q)
    handle._startup_lines = lines
    return handle


class BackendTestBase(unittest.TestCase):
    """Starts a fresh real server with a fresh temp data dir for each test."""

    @classmethod
    def setUpClass(cls):
        cls._repo_tmp = tempfile.TemporaryDirectory(prefix="sz-quiz-tests-")
        cls._fixture_default = Path(cls._repo_tmp.name) / "default_questions.json"
        write_fixture(cls._fixture_default)

    @classmethod
    def tearDownClass(cls):
        cls._repo_tmp.cleanup()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="sz-quiz-case-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.data_dir = self.tmp_path / "data"
        self.fixture = self.tmp_path / "questions.json"
        self.fixture.write_bytes(self._fixture_default.read_bytes())
        self._servers = []
        self.srv = self.start()

    def tearDown(self):
        for srv in reversed(self._servers):
            srv.stop()

    def start(self, *, fixture=None, env=None, extra_args=None, cwd=None,
              data_dir=None):
        srv = start_server(
            data_dir or self.data_dir,
            fixture if fixture is not None else self.fixture,
            env=env,
            extra_args=extra_args,
            cwd=cwd,
        )
        self._servers.append(srv)
        return srv

    def restart(self, **kwargs):
        self.srv.stop()
        self.srv = self.start(**kwargs)
        return self.srv

    def new_client(self, srv=None):
        return ApiClient((srv or self.srv).base_url)

    def login(self, client=None, passcode=PASSCODE):
        client = client or self.new_client()
        resp = client.request("POST", "/api/login", {"passcode": passcode})
        self.assertEqual(resp.status, 200, resp.text)
        self.assertTrue(resp.json["ok"])
        return resp

    def logged_in_client(self):
        client = self.new_client()
        self.login(client)
        return client

    def submit(self, client, qid, selected, mode="sequential", attempt_id=None):
        if attempt_id is None:
            attempt_id = str(uuid.uuid4())
        return client.request("POST", "/api/answers", {
            "qid": qid,
            "mode": mode,
            "selected": selected,
            "attempt_id": attempt_id,
        })

    def db_rows(self, sql, params=()):
        conn = sqlite3.connect(str(self.data_dir / "quiz.db"), timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def db_execute(self, sql, params=()):
        conn = sqlite3.connect(str(self.data_dir / "quiz.db"), timeout=5)
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def assert_security_headers(self, resp):
        self.assertEqual(resp.header("X-Content-Type-Options"), "nosniff")
        self.assertEqual(resp.header("Referrer-Policy"), "no-referrer")
        self.assertEqual(resp.header("Cache-Control"), "no-store")
        self.assertEqual(resp.header("Content-Security-Policy"), CSP_EXPECTED)

    def assert_error(self, resp, status, code=None):
        self.assertEqual(resp.status, status, resp.text)
        data = resp.json
        self.assertIsInstance(data, dict)
        self.assertIn("error", data)
        self.assertIsInstance(data["error"].get("code"), str)
        self.assertIsInstance(data["error"].get("message"), str)
        if code is not None:
            self.assertEqual(data["error"]["code"], code)


class UnauthenticatedAndLoginTests(BackendTestBase):
    def test_healthz_public(self):
        client = self.new_client()
        resp = client.request("GET", "/healthz")
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.json, {"ok": True})
        self.assertTrue(resp.header("Content-Type").startswith("application/json"))
        self.assert_security_headers(resp)

    def test_unauthenticated_pages_redirect_to_login(self):
        client = self.new_client()
        for path in (
            "/", "/wrong", "/wrong/redo",
            "/exam", "/exam/take", "/exam/result/e_0123456789ab",
        ):
            resp = client.request("GET", path)
            self.assertEqual(resp.status, 302, path)
            location = resp.header("Location")
            self.assertTrue(location.startswith("/login?next="), location)
            next_value = urllib.parse.unquote(location[len("/login?next="):])
            self.assertEqual(next_value, path)
            self.assert_security_headers(resp)

    def test_unauthenticated_api_returns_401_json(self):
        client = self.new_client()
        cases = [
            ("GET", "/api/bootstrap", None),
            ("GET", "/api/catalog", None),
            ("GET", "/api/wrong-book", None),
            ("GET", "/api/questions/%s" % SINGLE_ID, None),
            ("GET", "/api/does-not-exist", None),
            ("POST", "/api/answers", {
                "qid": SINGLE_ID, "mode": "sequential", "selected": ["A"],
                "attempt_id": str(uuid.uuid4()),
            }),
            ("PUT", "/api/progress", {"qid": SINGLE_ID, "mode": "sequential"}),
            ("POST", "/api/logout", {}),
            ("GET", "/api/exams", None),
            ("POST", "/api/exams", {
                "chapters": ["intro"], "duration_minutes": 30,
                "question_count": 1, "single_ratio": 100, "multi_ratio": 0,
            }),
            ("GET", "/api/exams/active", None),
            ("GET", "/api/exams/e_0123456789ab", None),
            ("PUT", "/api/exams/e_0123456789ab/answers", {
                "qid": SINGLE_ID, "selected": ["A"],
            }),
            ("POST", "/api/exams/e_0123456789ab/submit", {}),
            ("POST", "/api/exams/e_0123456789ab/abandon", {}),
            ("POST", "/api/wrong-book/redo-queue", {"scope": "all", "limit": 20}),
            ("POST", "/api/wrong-book/master", {"qid": SINGLE_ID}),
            ("POST", "/api/wrong-book/unmaster", {"qid": SINGLE_ID}),
        ]
        for method, path, body in cases:
            resp = client.request(method, path, body)
            self.assert_error(resp, 401, "unauthorized")
            self.assert_security_headers(resp)

    def test_login_wrong_and_correct_cookie_attributes(self):
        client = self.new_client()
        bad = client.request("POST", "/api/login", {"passcode": "definitely-wrong"})
        self.assert_error(bad, 401, "invalid_passcode")
        self.assertEqual(bad.headers_all("Set-Cookie"), [])

        good = client.request("POST", "/api/login", {"passcode": PASSCODE})
        self.assertEqual(good.status, 200)
        data = good.json
        self.assertEqual(data["ok"], True)
        self.assertIsInstance(data["expires_at"], int)
        self.assertGreater(data["expires_at"], int(time.time()))

        cookies = good.headers_all("Set-Cookie")
        self.assertEqual(len(cookies), 1)
        cookie = cookies[0]
        self.assertTrue(cookie.startswith("sz_session="), cookie)
        for attr in ("HttpOnly", "SameSite=Lax", "Path=/", "Max-Age=604800"):
            self.assertIn(attr, cookie)
        self.assertNotIn("Secure", cookie)
        self.assertNotIn("Domain=", cookie)
        token = re.match(r"^sz_session=([^;]+)", cookie).group(1)
        self.assertGreaterEqual(len(token), 40)

        # Only the SHA-256 hash of the token is stored server-side.
        rows = self.db_rows("SELECT token_hash FROM sessions")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["token_hash"], hashlib.sha256(token.encode()).hexdigest())
        self.assertNotEqual(rows[0]["token_hash"], token)

        # Cookie grants access.
        boot = client.request("GET", "/api/bootstrap")
        self.assertEqual(boot.status, 200)
        self.assert_security_headers(boot)

    def test_logged_in_login_page_redirects_home(self):
        client = self.logged_in_client()
        resp = client.request("GET", "/login")
        self.assertEqual(resp.status, 302)
        self.assertEqual(resp.header("Location"), "/")

    def test_logout_clears_cookie_and_invalidates_old_token(self):
        client = self.new_client()
        login_resp = self.login(client)
        cookie = login_resp.headers_all("Set-Cookie")[0]
        token = re.match(r"^sz_session=([^;]+)", cookie).group(1)
        self.assertEqual(client.request("GET", "/api/bootstrap").status, 200)

        resp = client.request("POST", "/api/logout", {})
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.json, {"ok": True})
        clear_cookies = resp.headers_all("Set-Cookie")
        self.assertEqual(len(clear_cookies), 1)
        self.assertIn("sz_session=", clear_cookies[0])
        self.assertIn("Max-Age=0", clear_cookies[0])
        self.assertIn("Path=/", clear_cookies[0])

        # Cookie jar was cleared -> 401; replaying the old token manually -> 401.
        self.assert_error(client.request("GET", "/api/bootstrap"), 401, "unauthorized")
        fresh = self.new_client()
        replay = fresh.request("GET", "/api/bootstrap", headers={"Cookie": "sz_session=" + token})
        self.assert_error(replay, 401, "unauthorized")
        self.assertEqual(self.db_rows("SELECT * FROM sessions"), [])

    def test_write_guard_content_type_origin_size_and_bad_json(self):
        client = self.logged_in_client()
        token = next(iter(client.jar)).value
        valid = {
            "qid": SINGLE_ID, "mode": "sequential", "selected": ["A"],
            "attempt_id": str(uuid.uuid4()),
        }
        raw_valid = json.dumps(valid).encode("utf-8")

        # Wrong / missing content type -> 415
        resp = client.request(
            "POST", "/api/answers", raw_valid, headers={"Content-Type": "text/plain"}
        )
        self.assert_error(resp, 415, "unsupported_media_type")
        resp = client.request(
            "POST", "/api/answers", raw_valid,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assert_error(resp, 415, "unsupported_media_type")
        resp = raw_request(
            self.srv.port, "POST", "/api/answers", raw_valid,
            {"Cookie": "sz_session=" + token},
        )
        self.assert_error(resp, 415, "unsupported_media_type")
        resp = raw_request(self.srv.port, "POST", "/api/login", raw_valid, {})
        self.assert_error(resp, 415, "unsupported_media_type")
        resp = client.request(
            "PUT", "/api/progress", {"qid": SINGLE_ID, "mode": "sequential"},
            headers={"Content-Type": "text/plain"},
        )
        self.assert_error(resp, 415, "unsupported_media_type")

        # Cross-origin -> 403; same-origin -> allowed.
        resp = client.request(
            "POST", "/api/answers", valid, headers={"Origin": "http://evil.example"}
        )
        self.assert_error(resp, 403, "forbidden")
        resp = client.request(
            "POST", "/api/answers", valid, headers={"Sec-Fetch-Site": "cross-site"}
        )
        self.assert_error(resp, 403, "forbidden")
        resp = client.request(
            "POST", "/api/login", {"passcode": PASSCODE},
            headers={"Origin": "http://evil.example"},
        )
        self.assert_error(resp, 403, "forbidden")
        same_origin = "http://127.0.0.1:%d" % self.srv.port
        resp = client.request(
            "PUT", "/api/progress", {"qid": SINGLE_ID, "mode": "sequential"},
            headers={"Origin": same_origin, "Sec-Fetch-Site": "same-origin"},
        )
        self.assertEqual(resp.status, 200, resp.text)
        fresh_client = self.new_client()
        resp = fresh_client.request(
            "POST", "/api/login", {"passcode": PASSCODE},
            headers={"Origin": same_origin, "Sec-Fetch-Site": "same-origin"},
        )
        self.assertEqual(resp.status, 200, resp.text)

        # Body over 8KB -> 413
        big = b'{"pad":"' + b"a" * 9000 + b'"}'
        resp = client.request(
            "POST", "/api/answers", big, headers={"Content-Type": "application/json"}
        )
        self.assert_error(resp, 413, "payload_too_large")

        # Invalid JSON / non-object -> 400
        resp = client.request(
            "POST", "/api/answers", b"{not-json", headers={"Content-Type": "application/json"}
        )
        self.assert_error(resp, 400, "bad_request")
        resp = client.request(
            "POST", "/api/answers", b"[1, 2]", headers={"Content-Type": "application/json"}
        )
        self.assert_error(resp, 400, "bad_request")
        resp = client.request(
            "POST", "/api/answers", b"", headers={"Content-Type": "application/json"}
        )
        self.assert_error(resp, 400, "bad_request")

        # None of the rejected requests created a record.
        boot = client.request("GET", "/api/bootstrap")
        self.assertEqual(boot.json["attempt_total"], 0)

    def test_logout_without_content_type_and_empty_body_is_allowed(self):
        client = self.new_client()
        login_resp = self.login(client)
        cookie = login_resp.headers_all("Set-Cookie")[0]
        token = re.match(r"^sz_session=([^;]+)", cookie).group(1)
        resp = raw_request(
            self.srv.port, "POST", "/api/logout", None,
            {"Cookie": "sz_session=" + token},
        )
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json, {"ok": True})

    def test_method_not_allowed(self):
        client = self.logged_in_client()
        cases = [
            ("GET", "/api/login", None, "POST"),
            ("POST", "/api/bootstrap", {}, "GET"),
            ("DELETE", "/api/catalog", None, "GET"),
            ("PUT", "/api/answers", {}, "POST"),
            ("GET", "/api/progress", None, "PUT"),
            ("GET", "/api/logout", None, "POST"),
            ("POST", "/healthz", {}, "GET"),
            ("POST", "/", {}, "GET"),
            ("PUT", "/api/exams", {}, "GET, POST"),
            ("POST", "/api/exams/active", {}, "GET"),
            ("DELETE", "/api/exams/e_0123456789ab", None, "GET"),
            ("POST", "/api/wrong-book", {}, "GET"),
            ("GET", "/api/wrong-book/redo-queue", None, "POST"),
            ("GET", "/api/wrong-book/master", None, "POST"),
            ("GET", "/api/wrong-book/unmaster", None, "POST"),
        ]
        for method, path, body, allow in cases:
            resp = client.request(method, path, body)
            self.assert_error(resp, 405, "method_not_allowed")
            self.assertEqual(resp.header("Allow"), allow, (method, path))
            self.assert_security_headers(resp)

    def test_unknown_routes_and_security_headers(self):
        resp = self.new_client().request("GET", "/nope")
        self.assert_error(resp, 404, "not_found")
        self.assert_security_headers(resp)

        client = self.logged_in_client()
        resp = client.request("GET", "/api/nope")
        self.assert_error(resp, 404, "not_found")
        self.assert_security_headers(resp)

        resp = client.request("GET", "/assets/does-not-exist.js")
        self.assert_error(resp, 404, "not_found")
        self.assert_security_headers(resp)

        resp = client.request("GET", "/assets/..%2Fserver.py")
        self.assert_error(resp, 404, "not_found")

    def test_bootstrap_and_catalog_shapes(self):
        client = self.logged_in_client()
        resp = client.request("GET", "/api/bootstrap")
        self.assertEqual(resp.status, 200)
        data = resp.json
        self.assertEqual(set(data.keys()), {
            "bank", "banks", "progress", "wrong_count", "wrong_counts",
            "active_exam", "attempt_total", "server_time",
        })
        zero_counts = {
            "exam": 0, "practice": 0, "mastered": 0, "active": 0, "all": 0, "both": 0,
        }
        self.assertEqual(data["wrong_counts"], zero_counts)
        self.assertIsNone(data["active_exam"])
        bank = data["bank"]
        self.assertEqual(
            set(bank.keys()),
            {"code", "title", "version", "total", "single", "multi", "chapters"},
        )
        self.assertEqual(bank["code"], "sizheng")
        self.assertTrue(bank["title"])
        self.assertTrue(
            any(item["code"] == bank["code"] for item in data["banks"]),
            data["banks"],
        )
        self.assertEqual(bank["version"], "test-bank-v1")
        self.assertEqual(bank["total"], 5)
        self.assertEqual(bank["single"], 3)
        self.assertEqual(bank["multi"], 2)
        self.assertEqual(bank["chapters"], [
            {"code": "intro", "title": "绪论", "order": 0, "count": 2},
            {"code": "ch1", "title": "第一章", "order": 1, "count": 3},
        ])
        self.assertEqual(data["progress"], {
            "last_qid": None, "last_mode": "sequential", "updated_at": None,
        })
        self.assertEqual(data["wrong_count"], 0)
        self.assertEqual(data["attempt_total"], 0)
        self.assertIsInstance(data["server_time"], int)
        self.assertLess(abs(data["server_time"] - int(time.time())), 10)

        cat = client.request("GET", "/api/catalog")
        self.assertEqual(cat.status, 200)
        items = cat.json["items"]
        self.assertEqual(len(items), 5)
        self.assertEqual([it["id"] for it in items], [
            SINGLE_ID, SINGLE2_ID, MULTI_ID, MULTI5_ID, SUFFIX_ID,
        ])
        self.assertEqual([it["global_order"] for it in items], [0, 1, 2, 3, 4])
        for item in items:
            self.assertEqual(set(item.keys()), {
                "id", "chapter_code", "section_order", "number", "type",
                "global_order", "active", "attempts", "last_correct", "in_wrong_book",
            })
            self.assertIs(item["active"], True)
            self.assertEqual(item["attempts"], 0)
            self.assertIsNone(item["last_correct"])
            self.assertIs(item["in_wrong_book"], False)
            for forbidden in ("stem", "options", "answer_keys"):
                self.assertNotIn(forbidden, item)

        wb = client.request("GET", "/api/wrong-book")
        self.assertEqual(wb.status, 200)
        self.assertEqual(wb.json, {
            "count": 0,
            "counts": zero_counts,
            "items": [],
            "categories": {"exam": [], "practice": [], "mastered": []},
        })


class RateLimitTests(BackendTestBase):
    def test_five_failures_then_429_with_retry_after(self):
        client = self.new_client()
        for i in range(5):
            resp = client.request("POST", "/api/login", {"passcode": "wrong-%d" % i})
            self.assert_error(resp, 401, "invalid_passcode")

        # Even the correct passcode is rejected during the cooldown window.
        resp = client.request("POST", "/api/login", {"passcode": PASSCODE})
        self.assert_error(resp, 429, "rate_limited")
        retry_after = resp.header("Retry-After")
        self.assertIsNotNone(retry_after)
        retry_int = int(retry_after)
        self.assertGreaterEqual(retry_int, 1)
        self.assertLessEqual(retry_int, 900)
        self.assertEqual(resp.headers_all("Set-Cookie"), [])

        rows = self.db_rows("SELECT COUNT(*) AS n FROM login_failures")
        self.assertEqual(rows[0]["n"], 5)

    def test_successful_login_clears_ip_failures(self):
        client = self.new_client()
        for i in range(4):
            resp = client.request("POST", "/api/login", {"passcode": "wrong-%d" % i})
            self.assert_error(resp, 401, "invalid_passcode")
        self.login(client)  # clears the 4 failures
        self.assertEqual(self.db_rows("SELECT COUNT(*) AS n FROM login_failures")[0]["n"], 0)

        # Four more failures are still allowed (would have hit 5+ without clearing).
        for i in range(4):
            resp = client.request("POST", "/api/login", {"passcode": "wrong-again-%d" % i})
            self.assert_error(resp, 401, "invalid_passcode")
        self.login(client)

    def test_global_failure_limit_blocks_login(self):
        now = int(time.time())
        conn = sqlite3.connect(str(self.data_dir / "quiz.db"), timeout=5)
        try:
            conn.executemany(
                "INSERT INTO login_failures(ip, attempted_at) VALUES (?, ?)",
                [("10.0.%d.%d" % (i // 250, i % 250 + 1), now - 1) for i in range(30)],
            )
            conn.commit()
        finally:
            conn.close()
        client = self.new_client()
        resp = client.request("POST", "/api/login", {"passcode": PASSCODE})
        self.assert_error(resp, 429, "rate_limited")
        retry_after = int(resp.header("Retry-After"))
        self.assertGreaterEqual(retry_after, 1)
        self.assertLessEqual(retry_after, 900)

    def test_wrong_passcode_delay_enabled_by_default(self):
        self.restart(env={"SZ_QUIZ_LOGIN_DELAY": None})
        client = self.new_client()
        started = time.monotonic()
        resp = client.request("POST", "/api/login", {"passcode": "slow-wrong"})
        elapsed = time.monotonic() - started
        self.assert_error(resp, 401, "invalid_passcode")
        self.assertGreaterEqual(elapsed, 0.4)


class QuizBehaviorTests(BackendTestBase):
    def setUp(self):
        super().setUp()
        self.client = self.logged_in_client()

    def test_question_detail_unanswered_shape(self):
        resp = self.client.request("GET", "/api/questions/%s" % SINGLE_ID)
        self.assertEqual(resp.status, 200, resp.text)
        data = resp.json
        self.assertEqual(set(data.keys()), {"question", "stats", "last_attempt"})
        question = data["question"]
        self.assertEqual(set(question.keys()), {
            "id", "type", "chapter", "section", "number", "global_order",
            "stem", "options",
        })
        self.assertEqual(question["id"], SINGLE_ID)
        self.assertEqual(question["type"], "single")
        self.assertEqual(question["chapter"], {"code": "intro", "title": "绪论", "order": 0})
        self.assertEqual(question["section"], {"order": 0, "label": "单选"})
        self.assertEqual(question["number"], 1)
        self.assertEqual(question["global_order"], 0)
        self.assertEqual(question["stem"], "第1题题干")
        self.assertEqual(question["options"], [
            {"key": "A", "text": "选项A"},
            {"key": "B", "text": "选项B"},
            {"key": "C", "text": "选项C"},
            {"key": "D", "text": "选项D"},
        ])
        self.assertEqual(data["stats"], {
            "attempts": 0, "correct_count": 0, "wrong_count": 0, "in_wrong_book": False,
            "wrong_state": None,
        })
        self.assertIsNone(data["last_attempt"])
        # Answer keys must not leak before the question has been answered.
        self.assertNotIn("answer_keys", json.dumps(data, ensure_ascii=False))

        multi = self.client.request("GET", "/api/questions/%s" % MULTI_ID)
        self.assertEqual(multi.status, 200)
        self.assertEqual(multi.json["question"]["section"], {"order": 1, "label": "多选"})
        self.assertEqual(multi.json["question"]["type"], "multi")

        for bad in ("0000000000000000", "not-a-qid", "XYZ", SINGLE_ID + "/extra"):
            resp = self.client.request("GET", "/api/questions/%s" % bad)
            self.assert_error(resp, 404, "not_found")

    def test_single_grading_attempts_and_stats(self):
        r1 = self.submit(self.client, SINGLE_ID, ["B"])
        self.assertEqual(r1.status, 200, r1.text)
        d1 = r1.json
        self.assertEqual(set(d1.keys()) >= {
            "qid", "mode", "is_correct", "selected", "answer_keys",
            "attempts", "wrong_book", "idempotent", "wrong_state",
        }, True)
        self.assertEqual(d1["qid"], SINGLE_ID)
        self.assertEqual(d1["mode"], "sequential")
        self.assertIs(d1["is_correct"], False)
        self.assertEqual(d1["selected"], ["B"])
        self.assertEqual(d1["answer_keys"], ["A"])
        self.assertEqual(d1["attempts"], 1)
        self.assertIs(d1["wrong_book"], True)
        self.assertIs(d1["in_wrong_book"], True)
        self.assertIs(d1["idempotent"], False)
        self.assertEqual(d1["wrong_state"]["status"], "active")
        self.assertIs(d1["wrong_state"]["in_practice_wrong"], True)
        self.assertIs(d1["wrong_state"]["in_exam_wrong"], False)
        self.assertEqual(d1["wrong_state"]["correct_streak"], 0)
        self.assertEqual(d1["wrong_state"]["required_streak"], 3)

        detail = self.client.request("GET", "/api/questions/%s" % SINGLE_ID).json
        self.assertEqual(detail["stats"]["attempts"], 1)
        self.assertEqual(detail["stats"]["correct_count"], 0)
        self.assertEqual(detail["stats"]["wrong_count"], 1)
        self.assertIs(detail["stats"]["in_wrong_book"], True)
        self.assertEqual(detail["stats"]["wrong_state"]["status"], "active")
        self.assertEqual(detail["last_attempt"]["selected"], ["B"])
        self.assertIs(detail["last_attempt"]["is_correct"], False)
        self.assertEqual(detail["last_attempt"]["answer_keys"], ["A"])
        self.assertIsInstance(detail["last_attempt"]["answered_at"], int)

        # Lowercase input is normalized. New semantics: a correct sequential
        # answer no longer removes the question from the wrong book.
        r2 = self.submit(self.client, SINGLE_ID, ["a"])
        self.assertEqual(r2.status, 200, r2.text)
        d2 = r2.json
        self.assertIs(d2["is_correct"], True)
        self.assertEqual(d2["selected"], ["A"])
        self.assertEqual(d2["attempts"], 2)
        self.assertIs(d2["wrong_book"], True)
        self.assertIs(d2["in_wrong_book"], True)
        self.assertEqual(d2["wrong_state"]["status"], "active")
        self.assertEqual(d2["wrong_state"]["correct_streak"], 0)

        detail = self.client.request("GET", "/api/questions/%s" % SINGLE_ID).json
        self.assertEqual(detail["stats"]["correct_count"], 1)
        self.assertEqual(detail["stats"]["wrong_count"], 1)
        self.assertIs(detail["stats"]["in_wrong_book"], True)

        # Review mode increments attempts and the first correct review
        # advances the mastery streak by 1 (still active, not mastered yet).
        r3 = self.submit(self.client, SINGLE_ID, ["A"], mode="review")
        self.assertEqual(r3.status, 200, r3.text)
        d3 = r3.json
        self.assertIs(d3["is_correct"], True)
        self.assertEqual(d3["mode"], "review")
        self.assertEqual(d3["attempts"], 3)
        self.assertIs(d3["wrong_book"], True)
        ws = d3["wrong_state"]
        self.assertEqual(ws["status"], "active")
        self.assertEqual(ws["correct_streak"], 1)
        self.assertEqual(ws["mastery_stage"], 1)
        self.assertEqual(ws["review_count"], 1)
        self.assertIs(ws["streak_counted"], True)
        self.assertIs(ws["round_first"], True)
        self.assertIs(ws["auto_mastered_now"], False)
        self.assertIs(ws["mastered_now"], False)
        self.assertIsNone(ws["mastered_by"])
        self.assertIsInstance(ws["last_review_at"], int)
        self.assertIsInstance(ws["due_at"], int)
        self.assertGreater(ws["due_at"], ws["last_review_at"])

        r4 = self.submit(self.client, SINGLE_ID, ["B"])
        self.assertEqual(r4.status, 200, r4.text)
        self.assertIs(r4.json["wrong_book"], True)
        self.assertEqual(r4.json["attempts"], 4)
        self.assertEqual(r4.json["wrong_state"]["status"], "active")
        self.assertEqual(r4.json["wrong_state"]["in_practice_wrong"], True)

        detail = self.client.request("GET", "/api/questions/%s" % SINGLE_ID).json
        self.assertEqual(detail["stats"]["attempts"], 4)
        self.assertEqual(detail["stats"]["correct_count"], 2)
        self.assertEqual(detail["stats"]["wrong_count"], 2)
        self.assertIs(detail["stats"]["in_wrong_book"], True)
        self.assertEqual(detail["last_attempt"]["selected"], ["B"])
        self.assertIs(detail["last_attempt"]["is_correct"], False)

        item = [it for it in self.client.request("GET", "/api/catalog").json["items"]
                if it["id"] == SINGLE_ID][0]
        self.assertEqual(item["attempts"], 4)
        self.assertIs(item["last_correct"], False)
        self.assertIs(item["in_wrong_book"], True)

    def test_multi_grading_order_duplicates_partial_and_extra(self):
        # Reversed + lowercase input counts as correct; response is sorted uppercase.
        r1 = self.submit(self.client, MULTI_ID, ["C", "a"])
        self.assertEqual(r1.status, 200, r1.text)
        self.assertIs(r1.json["is_correct"], True)
        self.assertEqual(r1.json["selected"], ["A", "C"])
        self.assertEqual(r1.json["answer_keys"], ["A", "C"])
        self.assertEqual(r1.json["attempts"], 1)
        self.assertIs(r1.json["wrong_book"], False)

        # Partial selection is wrong.
        r2 = self.submit(self.client, MULTI_ID, ["A"])
        self.assertIs(r2.json["is_correct"], False)
        self.assertEqual(r2.json["attempts"], 2)
        self.assertIs(r2.json["wrong_book"], True)

        # Extra selection is wrong.
        r3 = self.submit(self.client, MULTI_ID, ["A", "C", "D"])
        self.assertIs(r3.json["is_correct"], False)
        self.assertEqual(r3.json["attempts"], 3)
        self.assertIs(r3.json["wrong_book"], True)

        # Duplicates are de-duplicated before grading. The question stays in
        # the wrong book after a correct sequential/review answer (new
        # semantics: only mastery removes it from the active list).
        r4 = self.submit(self.client, MULTI_ID, ["A", "C", "C"])
        self.assertIs(r4.json["is_correct"], True)
        self.assertEqual(r4.json["selected"], ["A", "C"])
        self.assertEqual(r4.json["attempts"], 4)
        self.assertIs(r4.json["wrong_book"], True)
        self.assertEqual(r4.json["wrong_state"]["status"], "active")
        # Sequential correct answers do not touch the review streak.
        self.assertEqual(r4.json["wrong_state"]["correct_streak"], 0)

        # Full 5-option question with shuffled lowercase input.
        r5 = self.submit(self.client, MULTI5_ID, ["e", "d", "c", "b", "a"])
        self.assertEqual(r5.status, 200, r5.text)
        self.assertIs(r5.json["is_correct"], True)
        self.assertEqual(r5.json["selected"], ["A", "B", "C", "D", "E"])
        self.assertEqual(r5.json["answer_keys"], ["A", "B", "C", "D", "E"])

        # Question id with duplicate suffix ("-2") works too.
        r6 = self.submit(self.client, SUFFIX_ID, ["D"])
        self.assertEqual(r6.status, 200, r6.text)
        self.assertIs(r6.json["is_correct"], True)

    def test_invalid_answers_return_400_or_404(self):
        attempt = str(uuid.uuid4())
        bad_400 = [
            ({"qid": SINGLE_ID, "mode": "sequential", "selected": [], "attempt_id": attempt}, "invalid_selected"),
            ({"qid": SINGLE_ID, "mode": "sequential", "selected": ["Z"], "attempt_id": attempt}, "invalid_selected"),
            ({"qid": SINGLE_ID, "mode": "sequential", "selected": ["AB"], "attempt_id": attempt}, "invalid_selected"),
            ({"qid": SINGLE_ID, "mode": "sequential", "selected": ["1"], "attempt_id": attempt}, "invalid_selected"),
            ({"qid": SINGLE_ID, "mode": "sequential", "selected": ["E"], "attempt_id": attempt}, "invalid_selected"),
            ({"qid": SINGLE_ID, "mode": "sequential", "selected": "A", "attempt_id": attempt}, "invalid_selected"),
            ({"qid": SINGLE_ID, "mode": "sequential", "selected": [1], "attempt_id": attempt}, "invalid_selected"),
            ({"qid": SINGLE_ID, "mode": "sequential", "attempt_id": attempt}, "invalid_selected"),
            ({"qid": SINGLE_ID, "mode": "bogus", "selected": ["A"], "attempt_id": attempt}, "invalid_mode"),
            ({"qid": SINGLE_ID, "selected": ["A"], "attempt_id": attempt}, "invalid_mode"),
            ({"qid": SINGLE_ID, "mode": "sequential", "selected": ["A"]}, "invalid_attempt_id"),
            ({"qid": SINGLE_ID, "mode": "sequential", "selected": ["A"], "attempt_id": ""}, "invalid_attempt_id"),
        ]
        for body, code in bad_400:
            resp = self.client.request("POST", "/api/answers", body)
            self.assert_error(resp, 400, code)

        bad_404 = [
            {"qid": "0000000000000000", "mode": "sequential", "selected": ["A"], "attempt_id": attempt},
            {"qid": "not-a-qid", "mode": "sequential", "selected": ["A"], "attempt_id": attempt},
            {"qid": None, "mode": "sequential", "selected": ["A"], "attempt_id": attempt},
        ]
        for body in bad_404:
            resp = self.client.request("POST", "/api/answers", body)
            self.assert_error(resp, 404, "not_found")

        # Nothing was recorded by any rejected request.
        boot = self.client.request("GET", "/api/bootstrap").json
        self.assertEqual(boot["attempt_total"], 0)
        self.assertEqual(boot["wrong_count"], 0)
        detail = self.client.request("GET", "/api/questions/%s" % SINGLE_ID).json
        self.assertEqual(detail["stats"]["attempts"], 0)
        self.assertIsNone(detail["last_attempt"])

    def test_wrong_book_transitions(self):
        # Wrong in sequential -> enters the practice wrong category.
        r = self.submit(self.client, SINGLE_ID, ["B"])
        self.assertIs(r.json["wrong_book"], True)
        # Wrong in review (no round_id, compatible with the old client) also
        # upserts a practice wrong item.
        r = self.submit(self.client, MULTI_ID, ["A"], mode="review")
        self.assertIs(r.json["wrong_book"], True)

        wb = self.client.request("GET", "/api/wrong-book").json
        self.assertEqual(wb["count"], 2)
        self.assertEqual(wb["counts"], {
            "exam": 0, "practice": 2, "mastered": 0, "active": 2, "all": 2, "both": 0,
        })
        self.assertEqual([it["id"] for it in wb["items"]], [SINGLE_ID, MULTI_ID])
        required_fields = {
            "id", "chapter_code", "chapter_title", "section_order", "number", "type",
            "global_order", "stem", "selected", "answer_keys", "attempts",
            "stats", "added_at", "last_wrong_at", "wrong_count",
            "practice_wrong_count", "exam_wrong_count",
            "in_exam_wrong", "in_practice_wrong", "status",
            "correct_streak", "required_streak", "mastery_stage",
            "review_count", "lapse_count", "last_review_at", "due_at",
            "mastered_at", "mastered_by", "risk", "risk_percent",
            "forgetting", "error_prone", "tags",
        }
        for item in wb["items"]:
            missing = required_fields - set(item.keys())
            self.assertFalse(missing, (item["id"], sorted(missing)))
            self.assertIsInstance(item["added_at"], int)
            self.assertIsInstance(item["last_wrong_at"], int)
            self.assertIsInstance(item["stem"], str)
            self.assertIsInstance(item["selected"], list)
            self.assertIsInstance(item["answer_keys"], list)
            self.assertIsInstance(item["attempts"], int)
            self.assertIsInstance(item["stats"], dict)
            self.assertEqual(set(item["stats"].keys()),
                             {"attempts", "correct_count", "wrong_count"})
        single, multi = wb["items"]
        self.assertEqual(single["chapter_code"], "intro")
        self.assertEqual(single["stem"], "第1题题干")
        self.assertEqual(single["selected"], ["B"])
        self.assertEqual(single["answer_keys"], ["A"])
        self.assertEqual(single["attempts"], 1)
        self.assertEqual(single["wrong_count"], 1)
        self.assertEqual(single["practice_wrong_count"], 1)
        self.assertEqual(single["exam_wrong_count"], 0)
        self.assertIs(single["in_practice_wrong"], True)
        self.assertIs(single["in_exam_wrong"], False)
        self.assertEqual(single["status"], "active")
        self.assertEqual(single["correct_streak"], 0)
        self.assertEqual(single["required_streak"], 3)
        self.assertEqual(single["mastery_stage"], 0)
        self.assertEqual(single["risk"], 1.0)
        self.assertEqual(single["risk_percent"], 100)
        self.assertIs(single["forgetting"], True)
        self.assertIn("可能遗忘", single["tags"])
        self.assertIsNone(single["mastered_at"])
        self.assertIsNone(single["mastered_by"])

        self.assertEqual(multi["section_order"], 1)
        self.assertEqual(multi["type"], "multi")
        self.assertEqual(multi["stem"], "第3题多选题干")
        self.assertEqual(multi["selected"], ["A"])
        self.assertEqual(multi["answer_keys"], ["A", "C"])
        self.assertEqual(multi["attempts"], 1)
        self.assertEqual(multi["wrong_count"], 1)
        self.assertEqual(multi["practice_wrong_count"], 1)
        self.assertEqual(multi["lapse_count"], 1)
        self.assertIs(multi["error_prone"], True)
        self.assertIn("易错", multi["tags"])

        self.assertEqual(wb["categories"]["exam"], [])
        self.assertEqual([it["id"] for it in wb["categories"]["practice"]],
                         [SINGLE_ID, MULTI_ID])
        self.assertEqual(wb["categories"]["mastered"], [])

        # First review-correct: streak 1, still active.
        r = self.submit(self.client, MULTI_ID, ["A", "C"], mode="review")
        self.assertIs(r.json["is_correct"], True)
        self.assertIs(r.json["wrong_book"], True)
        self.assertEqual(r.json["wrong_state"]["correct_streak"], 1)
        self.assertEqual(r.json["wrong_state"]["mastery_stage"], 1)
        self.assertIs(r.json["wrong_state"]["auto_mastered_now"], False)
        self.assertEqual(self.client.request("GET", "/api/wrong-book").json["count"], 2)

        # Second review-correct: streak 2, still not mastered.
        r = self.submit(self.client, MULTI_ID, ["A", "C"], mode="review")
        self.assertIs(r.json["is_correct"], True)
        self.assertIs(r.json["wrong_book"], True)
        self.assertEqual(r.json["wrong_state"]["correct_streak"], 2)
        self.assertEqual(r.json["wrong_state"]["mastery_stage"], 2)
        self.assertIs(r.json["wrong_state"]["auto_mastered_now"], False)

        # Third consecutive review-correct: auto mastered, leaves active list.
        r = self.submit(self.client, MULTI_ID, ["A", "C"], mode="review")
        self.assertIs(r.json["is_correct"], True)
        self.assertIs(r.json["wrong_book"], False)
        self.assertIs(r.json["in_wrong_book"], False)
        ws = r.json["wrong_state"]
        self.assertEqual(ws["status"], "mastered")
        self.assertIs(ws["mastered"], True)
        self.assertEqual(ws["mastered_by"], "auto")
        self.assertEqual(ws["correct_streak"], 3)
        self.assertEqual(ws["mastery_stage"], 3)
        self.assertEqual(ws["review_count"], 3)
        self.assertIs(ws["auto_mastered_now"], True)
        self.assertIs(ws["mastered_now"], True)
        self.assertIs(ws["streak_counted"], True)
        self.assertIs(ws["round_first"], True)
        self.assertIsNone(ws["due_at"])

        wb = self.client.request("GET", "/api/wrong-book").json
        self.assertEqual(wb["count"], 1)
        self.assertEqual(wb["counts"], {
            "exam": 0, "practice": 1, "mastered": 1, "active": 1, "all": 2, "both": 0,
        })
        self.assertEqual([it["id"] for it in wb["items"]], [SINGLE_ID])
        self.assertEqual([it["id"] for it in wb["categories"]["practice"]], [SINGLE_ID])
        self.assertEqual([it["id"] for it in wb["categories"]["mastered"]], [MULTI_ID])
        mastered = wb["categories"]["mastered"][0]
        self.assertEqual(mastered["status"], "mastered")
        self.assertEqual(mastered["mastered_by"], "auto")
        self.assertIsInstance(mastered["mastered_at"], int)
        self.assertEqual(mastered["correct_streak"], 3)
        self.assertIsNone(mastered["due_at"])
        self.assertEqual(mastered["risk"], 0)
        self.assertEqual(mastered["risk_percent"], 0)
        self.assertIs(mastered["forgetting"], False)
        self.assertEqual(mastered["tags"], [])
        self.assertIn("error_prone", mastered)

        boot = self.client.request("GET", "/api/bootstrap").json
        self.assertEqual(boot["wrong_count"], 1)
        self.assertEqual(boot["wrong_counts"], wb["counts"])

        catalog = {it["id"]: it for it in self.client.request("GET", "/api/catalog").json["items"]}
        self.assertIs(catalog[SINGLE_ID]["in_wrong_book"], True)
        self.assertIs(catalog[MULTI_ID]["in_wrong_book"], False)
        detail = self.client.request("GET", "/api/questions/%s" % MULTI_ID).json
        self.assertIs(detail["stats"]["in_wrong_book"], False)
        self.assertEqual(detail["stats"]["wrong_state"]["status"], "mastered")
        self.assertEqual(detail["stats"]["wrong_state"]["mastered_by"], "auto")

        # Mastered items are excluded from the redo queue.
        q = self.client.request("POST", "/api/wrong-book/redo-queue",
                                {"scope": "all", "limit": 20}).json
        self.assertEqual(q["queue"], [SINGLE_ID])
        q = self.client.request("POST", "/api/wrong-book/redo-queue",
                                {"scope": "exam", "limit": 20}).json
        self.assertIsNone(q["round_id"])
        self.assertEqual(q["queue"], [])

        # A mastered question answered wrong in sequential mode is reactivated.
        r = self.submit(self.client, MULTI_ID, ["A"], mode="sequential")
        self.assertIs(r.json["is_correct"], False)
        self.assertIs(r.json["wrong_book"], True)
        ws = r.json["wrong_state"]
        self.assertEqual(ws["status"], "active")
        self.assertIs(ws["mastered"], False)
        self.assertIsNone(ws["mastered_by"])
        self.assertEqual(ws["correct_streak"], 0)
        self.assertEqual(ws["mastery_stage"], 0)
        self.assertIs(ws["in_practice_wrong"], True)
        self.assertIs(ws["in_exam_wrong"], False)

        wb = self.client.request("GET", "/api/wrong-book").json
        self.assertEqual(wb["count"], 2)
        self.assertEqual(wb["counts"]["active"], 2)
        self.assertEqual(wb["counts"]["mastered"], 0)
        self.assertEqual(wb["counts"]["practice"], 2)
        self.assertEqual(wb["categories"]["mastered"], [])

        # Sequential correct on an active wrong item no longer removes it.
        r = self.submit(self.client, SINGLE_ID, ["A"], mode="sequential")
        self.assertIs(r.json["is_correct"], True)
        self.assertIs(r.json["wrong_book"], True)
        wb = self.client.request("GET", "/api/wrong-book").json
        self.assertEqual(wb["count"], 2)
        self.assertEqual([it["id"] for it in wb["items"]], [SINGLE_ID, MULTI_ID])
        self.assertEqual(wb["items"][0]["wrong_count"], 1)
        boot = self.client.request("GET", "/api/bootstrap").json
        self.assertEqual(boot["wrong_count"], 2)

        r = self.submit(self.client, SINGLE_ID, ["B"])
        self.assertIs(r.json["wrong_book"], True)
        wb = self.client.request("GET", "/api/wrong-book").json
        self.assertEqual(wb["count"], 2)
        self.assertEqual(wb["items"][0]["id"], SINGLE_ID)
        self.assertEqual(wb["items"][0]["wrong_count"], 2)
        self.assertEqual(self.client.request("GET", "/api/bootstrap").json["wrong_count"], 2)

        # Catalog reflects the active-only wrong-book state too.
        catalog = {it["id"]: it for it in self.client.request("GET", "/api/catalog").json["items"]}
        self.assertIs(catalog[SINGLE_ID]["in_wrong_book"], True)
        self.assertIs(catalog[SINGLE_ID]["last_correct"], False)
        self.assertIs(catalog[MULTI_ID]["in_wrong_book"], True)
        self.assertIs(catalog[MULTI_ID]["last_correct"], False)

    def test_attempt_id_idempotency(self):
        first = self.submit(self.client, SINGLE_ID, ["B"], attempt_id="attempt-fixed-1")
        self.assertEqual(first.status, 200, first.text)
        self.assertEqual(first.json["attempts"], 1)
        self.assertIs(first.json["is_correct"], False)
        self.assertIs(first.json["idempotent"], False)

        # Replay with a different payload returns the first result, no new record.
        replay = self.submit(
            self.client, SINGLE_ID, ["A"], mode="review", attempt_id="attempt-fixed-1"
        )
        self.assertEqual(replay.status, 200, replay.text)
        d = replay.json
        self.assertIs(d["idempotent"], True)
        self.assertEqual(d["qid"], SINGLE_ID)
        self.assertEqual(d["mode"], "sequential")
        self.assertEqual(d["selected"], ["B"])
        self.assertIs(d["is_correct"], False)
        self.assertEqual(d["attempts"], 1)
        self.assertIs(d["wrong_book"], True)
        if d.get("wrong_state") is not None:
            self.assertIs(d["wrong_state"]["auto_mastered_now"], False)
        # Replay did not inflate wrong counters.
        wb = self.client.request("GET", "/api/wrong-book").json
        self.assertEqual(wb["items"][0]["wrong_count"], 1)

        # A different submission still counts normally.
        second = self.submit(self.client, SINGLE2_ID, ["B"], attempt_id="attempt-fixed-2")
        self.assertEqual(second.json["attempts"], 1)
        self.assertEqual(self.client.request("GET", "/api/bootstrap").json["attempt_total"], 2)

        # Replaying the first attempt later still does not add records.
        replay2 = self.submit(self.client, SINGLE_ID, ["B"], attempt_id="attempt-fixed-1")
        self.assertIs(replay2.json["idempotent"], True)
        self.assertEqual(replay2.json["attempts"], 1)
        boot = self.client.request("GET", "/api/bootstrap").json
        self.assertEqual(boot["attempt_total"], 2)
        detail = self.client.request("GET", "/api/questions/%s" % SINGLE_ID).json
        self.assertEqual(detail["stats"]["attempts"], 1)
        records = self.db_rows(
            "SELECT * FROM answer_records WHERE attempt_id = ?", ("attempt-fixed-1",)
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["selected"], "B")
        self.assertEqual(records[0]["is_correct"], 0)

    def test_progress_update_does_not_change_counters(self):
        resp = self.client.request("PUT", "/api/progress", {"qid": MULTI_ID, "mode": "review"})
        self.assertEqual(resp.status, 200, resp.text)
        data = resp.json
        self.assertEqual(set(data.keys()), {"last_qid", "last_mode", "updated_at"})
        self.assertEqual(data["last_qid"], MULTI_ID)
        self.assertEqual(data["last_mode"], "review")
        self.assertIsInstance(data["updated_at"], int)
        self.assertLess(abs(data["updated_at"] - int(time.time())), 10)

        boot = self.client.request("GET", "/api/bootstrap").json
        self.assertEqual(boot["progress"], data)
        self.assertEqual(boot["attempt_total"], 0)
        self.assertEqual(boot["wrong_count"], 0)

        # Default mode when omitted.
        resp = self.client.request("PUT", "/api/progress", {"qid": SINGLE_ID})
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json["last_qid"], SINGLE_ID)
        self.assertEqual(resp.json["last_mode"], "sequential")

        detail = self.client.request("GET", "/api/questions/%s" % SINGLE_ID).json
        self.assertEqual(detail["stats"]["attempts"], 0)
        self.assertIsNone(detail["last_attempt"])
        catalog = {it["id"]: it for it in self.client.request("GET", "/api/catalog").json["items"]}
        self.assertEqual(catalog[SINGLE_ID]["attempts"], 0)
        self.assertEqual(self.db_rows("SELECT COUNT(*) AS n FROM answer_records")[0]["n"], 0)

        self.assert_error(
            self.client.request("PUT", "/api/progress", {"qid": "0000000000000000", "mode": "sequential"}),
            404, "not_found",
        )
        self.assert_error(
            self.client.request("PUT", "/api/progress", {"qid": "bad", "mode": "sequential"}),
            404, "not_found",
        )
        self.assert_error(
            self.client.request("PUT", "/api/progress", {"qid": SINGLE_ID, "mode": "nope"}),
            400, "invalid_mode",
        )
        self.assert_error(
            self.client.request("PUT", "/api/progress", {"mode": "sequential"}),
            404, "not_found",
        )

    def test_question_stats_aggregate_matches_answer_records(self):
        plan = [
            (SINGLE_ID, ["B"], "sequential"),
            (SINGLE_ID, ["A"], "sequential"),
            (MULTI_ID, ["A"], "review"),
            (MULTI_ID, ["A", "C"], "review"),
            (MULTI_ID, ["C", "D"], "sequential"),
            (SUFFIX_ID, ["D"], "sequential"),
            (SINGLE2_ID, ["A"], "review"),
            (SINGLE2_ID, ["B"], "review"),
        ]
        for qid, selected, mode in plan:
            resp = self.submit(self.client, qid, selected, mode=mode)
            self.assertEqual(resp.status, 200, resp.text)

        stats_rows = self.db_rows(
            """
            SELECT q.id, s.attempts, s.correct_count, s.wrong_count,
                   s.last_correct, s.last_selected, s.last_answered_at
            FROM questions q
            LEFT JOIN question_stats s ON s.qid = q.id
            WHERE q.active = 1
            TODO_ORDER
            """.replace("TODO_ORDER", "ORDER BY q.global_order")
        )
        total_attempts = 0
        for row in stats_rows:
            records = self.db_rows(
                "SELECT selected, is_correct, answered_at FROM answer_records "
                "WHERE qid = ? ORDER BY id", (row["id"],)
            )
            attempts = row["attempts"] or 0
            self.assertEqual(attempts, len(records), row["id"])
            total_attempts += attempts
            if not records:
                self.assertEqual(attempts, 0)
                self.assertIsNone(row["last_correct"])
                self.assertIsNone(row["last_selected"])
                self.assertIsNone(row["last_answered_at"])
            else:
                self.assertEqual(row["correct_count"], sum(r["is_correct"] for r in records))
                self.assertEqual(row["wrong_count"], sum(1 - r["is_correct"] for r in records))
                self.assertEqual(row["attempts"], row["correct_count"] + row["wrong_count"])
                last = records[-1]
                self.assertEqual(row["last_correct"], last["is_correct"])
                self.assertEqual(row["last_selected"], last["selected"])
                self.assertEqual(row["last_answered_at"], last["answered_at"])
            wrong_row = self.db_rows(
                "SELECT status FROM wrong_items WHERE qid = ?", (row["id"],)
            )
            # New semantics: a correct sequential/review answer never removes
            # the item; it exists (active) iff there was at least one wrong
            # answer among the records.
            expected_in_wrong = any(r["is_correct"] == 0 for r in records)
            self.assertEqual(bool(wrong_row), expected_in_wrong, row["id"])
            if wrong_row:
                self.assertEqual(wrong_row[0]["status"], "active")

        self.assertEqual(self.db_rows("SELECT COUNT(*) AS n FROM answer_records")[0]["n"], total_attempts)
        boot = self.client.request("GET", "/api/bootstrap").json
        self.assertEqual(boot["attempt_total"], total_attempts)
        catalog = {it["id"]: it for it in self.client.request("GET", "/api/catalog").json["items"]}
        for row in stats_rows:
            item = catalog[row["id"]]
            self.assertEqual(item["attempts"], row["attempts"] or 0)
            expected_last = None if row["last_correct"] is None else bool(row["last_correct"])
            self.assertEqual(item["last_correct"], expected_last)
            wb = self.db_rows(
                "SELECT 1 FROM wrong_items WHERE qid = ? AND status = 'active'",
                (row["id"],),
            )
            self.assertIs(item["in_wrong_book"], bool(wb))
        wrong_count = self.client.request("GET", "/api/wrong-book").json["count"]
        self.assertEqual(boot["wrong_count"], wrong_count)

    def test_cookie_secure_flag_from_environment(self):
        self.restart(env={"SZ_QUIZ_COOKIE_SECURE": "1"})
        client = self.new_client()
        resp = self.login(client)
        cookie = resp.headers_all("Set-Cookie")[0]
        self.assertIn("Secure", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)


class PersistenceAndSessionTests(BackendTestBase):
    def test_restart_preserves_cookie_and_data(self):
        client = self.logged_in_client()
        self.submit(client, SINGLE_ID, ["B"])  # wrong -> wrong book
        self.submit(client, SINGLE2_ID, ["B"])  # correct
        self.submit(client, MULTI_ID, ["A"], mode="review")  # wrong
        progress_resp = client.request(
            "PUT", "/api/progress", {"qid": MULTI_ID, "mode": "review"}
        )
        self.assertEqual(progress_resp.status, 200)

        boot_before = client.request("GET", "/api/bootstrap").json
        boot_before.pop("server_time")
        catalog_before = client.request("GET", "/api/catalog").json
        wb_before = client.request("GET", "/api/wrong-book").json
        detail_before = client.request("GET", "/api/questions/%s" % SINGLE_ID).json

        self.restart()
        self.assertNotEqual(client.base_url, self.srv.base_url)
        client.set_base_url(self.srv.base_url)
        # Same CookieJar (old cookie) still works after the restart.
        boot_after = client.request("GET", "/api/bootstrap")
        self.assertEqual(boot_after.status, 200, boot_after.text)
        boot_after_data = boot_after.json
        boot_after_data.pop("server_time")
        self.assertEqual(boot_after_data, boot_before)
        self.assertEqual(client.request("GET", "/api/catalog").json, catalog_before)
        self.assertEqual(client.request("GET", "/api/wrong-book").json, wb_before)
        self.assertEqual(
            client.request("GET", "/api/questions/%s" % SINGLE_ID).json, detail_before
        )

        # Submitting still works with the old session after restart. A correct
        # sequential answer no longer removes the item from the wrong book.
        resp = self.submit(client, SINGLE_ID, ["A"])
        self.assertEqual(resp.status, 200, resp.text)
        self.assertIs(resp.json["is_correct"], True)
        self.assertEqual(resp.json["attempts"], 2)
        self.assertEqual(client.request("GET", "/api/wrong-book").json["count"], 2)

    def test_passcode_change_invalidates_existing_sessions(self):
        client = self.logged_in_client()
        self.assertEqual(client.request("GET", "/api/bootstrap").status, 200)
        old_token = next((c.value for c in client.jar), None)
        self.assertIsNotNone(old_token)

        self.restart(env={"SZ_QUIZ_PASSCODE": "brand-new-passcode-xyz"})
        client.set_base_url(self.srv.base_url)
        self.assert_error(client.request("GET", "/api/bootstrap"), 401, "unauthorized")

        # Replaying the old raw cookie also fails.
        fresh = self.new_client()
        replay = fresh.request(
            "GET", "/api/bootstrap", headers={"Cookie": "sz_session=" + old_token}
        )
        self.assert_error(replay, 401, "unauthorized")

        # Old passcode no longer works; the new one does.
        resp = fresh.request("POST", "/api/login", {"passcode": PASSCODE})
        self.assert_error(resp, 401, "invalid_passcode")
        self.assertEqual(self.db_rows("SELECT COUNT(*) AS n FROM sessions")[0]["n"], 0)
        self.login(fresh, passcode="brand-new-passcode-xyz")
        self.assertEqual(fresh.request("GET", "/api/bootstrap").status, 200)

    def test_short_session_expires(self):
        self.restart(env={"SZ_QUIZ_SESSION_DAYS": "0.00003"})
        client = self.new_client()
        login_resp = self.login(client)
        expires_at = login_resp.json["expires_at"]
        cookie = login_resp.headers_all("Set-Cookie")[0]
        token = re.match(r"^sz_session=([^;]+)", cookie).group(1)
        max_age = int(re.search(r"Max-Age=(\d+)", cookie).group(1))
        self.assertGreaterEqual(max_age, 1)
        self.assertLessEqual(max_age, 10)
        self.assertTrue(cookie.startswith("sz_session=%s;" % token))

        # Works before expiry.
        self.assertEqual(client.request("GET", "/api/bootstrap").status, 200)
        self.assertEqual(self.db_rows("SELECT COUNT(*) AS n FROM sessions")[0]["n"], 1)

        delay = max(0.0, expires_at - time.time() + 0.6)
        time.sleep(delay)

        self.assert_error(client.request("GET", "/api/bootstrap"), 401, "unauthorized")
        fresh = self.new_client()
        replay = fresh.request(
            "GET", "/api/bootstrap", headers={"Cookie": "sz_session=" + token}
        )
        self.assert_error(replay, 401, "unauthorized")
        self.assertEqual(self.db_rows("SELECT COUNT(*) AS n FROM sessions")[0]["n"], 0)

    def test_sliding_renewal_after_one_hour_idle(self):
        client = self.new_client()
        login_resp = self.login(client)
        cookie = login_resp.headers_all("Set-Cookie")[0]
        token = re.match(r"^sz_session=([^;]+)", cookie).group(1)
        now = int(time.time())

        # Normal immediate request does not re-issue the cookie.
        normal = client.request("GET", "/api/bootstrap")
        self.assertEqual(normal.status, 200)
        self.assertEqual(normal.headers_all("Set-Cookie"), [])

        # Simulate a session last used >= 3600s ago and about to expire.
        self.db_execute(
            "UPDATE sessions SET last_seen_at = ?, expires_at = ?",
            (now - 4000, now + 100),
        )
        renewed = client.request("GET", "/api/bootstrap")
        self.assertEqual(renewed.status, 200, renewed.text)
        set_cookies = renewed.headers_all("Set-Cookie")
        self.assertEqual(len(set_cookies), 1)
        self.assertTrue(set_cookies[0].startswith("sz_session=%s;" % token))
        self.assertIn("Max-Age=604800", set_cookies[0])

        row = self.db_rows("SELECT last_seen_at, expires_at FROM sessions")[0]
        self.assertGreaterEqual(row["last_seen_at"], now - 5)
        self.assertGreaterEqual(row["expires_at"], now + 604800 - 10)

    def test_bank_reimport_deactivates_missing_questions_and_preserves_history(self):
        client = self.logged_in_client()
        self.submit(client, SINGLE_ID, ["B"])
        self.assertEqual(client.request("GET", "/api/wrong-book").json["count"], 1)

        # Restart with a smaller bank (SINGLE_ID removed) and new version.
        v2_questions = [q for q in default_questions() if q["id"] != SINGLE_ID]
        v2_fixture = write_fixture(
            self.tmp_path / "questions_v2.json",
            bank_version="test-bank-v2",
            questions=v2_questions,
            chapters=[{"code": "intro", "title": "绪论", "order": 0, "count": 1},
                      {"code": "ch1", "title": "第一章", "order": 1, "count": 3}],
        )
        self.restart(fixture=v2_fixture)
        client.set_base_url(self.srv.base_url)

        boot = client.request("GET", "/api/bootstrap")
        self.assertEqual(boot.status, 200, boot.text)
        self.assertEqual(boot.json["bank"]["version"], "test-bank-v2")
        self.assertEqual(boot.json["bank"]["total"], 4)
        self.assertEqual(boot.json["bank"]["single"], 2)
        self.assertEqual(boot.json["wrong_count"], 0)
        self.assertEqual(boot.json["attempt_total"], 1)
        self.assert_error(client.request("GET", "/api/questions/%s" % SINGLE_ID), 404, "not_found")
        catalog = client.request("GET", "/api/catalog").json["items"]
        self.assertEqual(len(catalog), 4)
        self.assertNotIn(SINGLE_ID, [it["id"] for it in catalog])
        wb_empty = client.request("GET", "/api/wrong-book").json
        self.assertEqual(wb_empty["count"], 0)
        self.assertEqual(wb_empty["items"], [])
        self.assertEqual(wb_empty["counts"]["active"], 0)
        self.assertEqual(wb_empty["counts"]["all"], 0)
        self.assertEqual(wb_empty["categories"],
                         {"exam": [], "practice": [], "mastered": []})
        self.assert_error(self.submit(client, SINGLE_ID, ["A"]), 404, "not_found")

        # Restoring the original bank brings back the question with its history intact.
        self.restart()
        client.set_base_url(self.srv.base_url)
        boot = client.request("GET", "/api/bootstrap").json
        self.assertEqual(boot["bank"]["version"], "test-bank-v1")
        self.assertEqual(boot["bank"]["total"], 5)
        self.assertEqual(boot["wrong_count"], 1)
        self.assertEqual(boot["attempt_total"], 1)
        detail = client.request("GET", "/api/questions/%s" % SINGLE_ID).json
        self.assertEqual(detail["stats"]["attempts"], 1)
        self.assertIs(detail["stats"]["in_wrong_book"], True)
        self.assertEqual(detail["last_attempt"]["selected"], ["B"])
        wb = client.request("GET", "/api/wrong-book").json
        self.assertEqual(wb["count"], 1)
        self.assertEqual(wb["items"][0]["id"], SINGLE_ID)
        # Re-import event recorded for both bank changes.
        events = self.db_rows("SELECT kind FROM events WHERE kind = 'bank_import'")
        self.assertGreaterEqual(len(events), 2)


class CliAndStaticTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="sz-quiz-cli-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.data_dir = self.tmp_path / "data"
        self.fixture = self.tmp_path / "questions.json"
        write_fixture(self.fixture)
        self._servers = []

    def tearDown(self):
        for srv in reversed(self._servers):
            srv.stop()

    _UNSET = object()

    def _start(self, *, fixture=_UNSET, cwd=None, env=None, extra_args=None):
        if fixture is self._UNSET:
            fixture = self.fixture
        srv = start_server(
            self.data_dir, fixture, cwd=cwd, env=env, extra_args=extra_args
        )
        self._servers.append(srv)
        return srv

    def test_help_and_version(self):
        env = clean_env()
        for flag, expected in (("--help", "--data-dir"), ("--version", "sizheng-quiz")):
            proc = subprocess.run(
                [sys.executable, "-m", "app.server", flag],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(expected, proc.stdout)
        proc = subprocess.run(
            [sys.executable, "-m", "app.server", "--help"],
            cwd=str(REPO_ROOT), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=20,
        )
        for option in ("--host", "--port", "--data-dir", "--session-days"):
            self.assertIn(option, proc.stdout)

    def test_port_in_use_exits_1_with_stderr_message(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if IS_WINDOWS:
            # On Windows SO_REUSEADDR lets a second listener hijack the port;
            # SO_EXCLUSIVEADDRUSE makes the bind fail with WSAEACCES (10013).
            exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if exclusive is not None:
                sock.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        busy_port = sock.getsockname()[1]
        try:
            env = clean_env({"SZ_QUIZ_QUESTIONS_JSON": str(self.fixture)})
            proc = subprocess.run(
                [
                    sys.executable, "-m", "app.server",
                    "--host", "127.0.0.1", "--port", str(busy_port),
                    "--data-dir", str(self.data_dir),
                ],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=20,
            )
        finally:
            sock.close()
        self.assertEqual(proc.returncode, 1)
        self.assertIn(str(busy_port), proc.stderr)
        if not IS_WINDOWS:
            self.assertIn("--port", proc.stderr)
        self.assertNotIn(PASSCODE, proc.stderr + proc.stdout)

    def test_banner_data_dir_permissions_and_no_passcode_logged(self):
        xdg_home = self.tmp_path / "xdg"
        env = clean_env({
            "XDG_DATA_HOME": str(xdg_home),
            "SZ_QUIZ_QUESTIONS_JSON": str(self.fixture),
        })
        cmd = [sys.executable, "-m", "app.server", "--host", "127.0.0.1", "--port", "0"]
        proc, port, line_q, lines = launch_server_process(cmd, env, cwd=REPO_ROOT)
        handle = ServerHandle(proc, port, xdg_home / db.APP_DIR_NAME, line_q)
        try:
            first = lines[0] if lines else None
            self.assertIsNotNone(first, "no Listening line; got %r" % lines)
            self.assertEqual(first, "Listening on http://127.0.0.1:%d" % port)

            second = handle.read_line(5.0)
            self.assertIsNotNone(second, "second banner line (data directory) missing")
            lines.append(second)
            expected_dir = xdg_home / db.APP_DIR_NAME
            self.assertIn(str(expected_dir), second)
            self.assertTrue(expected_dir.is_dir())
            if not IS_WINDOWS:
                self.assertEqual(stat.S_IMODE(expected_dir.stat().st_mode), 0o700)
            self.assertTrue((expected_dir / "quiz.db").is_file())

            # Server responds and log output never contains the passcode.
            resp = raw_request(port, "GET", "/healthz")
            self.assertEqual(resp.status, 200)
            client = ApiClient("http://127.0.0.1:%d" % port)
            self.assertEqual(
                client.request("POST", "/api/login", {"passcode": PASSCODE}).status, 200
            )
            self.assertEqual(client.request("GET", "/api/bootstrap").status, 200)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        try:
            stderr = proc.stderr.read() if proc.stderr else ""
        finally:
            for stream in (proc.stdout, proc.stderr):
                try:
                    stream.close()
                except Exception:
                    pass
        self.assertIsNotNone(proc.returncode)
        if not IS_WINDOWS:
            # POSIX: SIGTERM is handled gracefully and exits 0.
            self.assertEqual(proc.returncode, 0)
        stdout = "\n".join(lines)
        self.assertNotIn(PASSCODE, stdout)
        self.assertNotIn(PASSCODE, stderr)

    def test_config_file_passcode_and_env_priority(self):
        cfg = self.tmp_path / "config.json"
        cfg.write_text(json.dumps({"passcode": "config-pass-999"}), encoding="utf-8")

        srv = self._start(env={
            "SZ_QUIZ_CONFIG": str(cfg),
            "SZ_QUIZ_PASSCODE": None,
        })
        client = ApiClient(srv.base_url)
        self.assertEqual(
            client.request("POST", "/api/login", {"passcode": "config-pass-999"}).status, 200
        )
        srv.stop()
        # Env var SZ_QUIZ_PASSCODE takes priority over the config file.
        srv2 = self._start(env={"SZ_QUIZ_CONFIG": str(cfg)})
        client2 = ApiClient(srv2.base_url)
        self.assertEqual(
            client2.request("POST", "/api/login", {"passcode": PASSCODE}).status, 200
        )
        self.assertEqual(
            client2.request("POST", "/api/login", {"passcode": "config-pass-999"}).status, 401
        )

    def test_static_routes_and_assets(self):
        files = importlib.resources.files("app").joinpath("static")
        if not files.joinpath("login.html").is_file() or not files.joinpath("index.html").is_file():
            self.skipTest("frontend static files not present yet")

        srv = self._start()
        client = ApiClient(srv.base_url)

        login_page = client.request("GET", "/login")
        self.assertEqual(login_page.status, 200, login_page.text)
        self.assertTrue(login_page.header("Content-Type").startswith("text/html"))
        self.assertIn("<!doctype html", login_page.text.lower())
        self.assertEqual(login_page.header("Cache-Control"), "no-store")
        self.assertEqual(login_page.header("Content-Security-Policy"), CSP_EXPECTED)

        resp = client.request("GET", "/assets/login.js")
        if files.joinpath("login.js").is_file():
            self.assertEqual(resp.status, 200, resp.text)
            self.assertTrue(resp.header("Content-Type").startswith("text/javascript"))
        resp = client.request("GET", "/assets/login.css")
        if files.joinpath("login.css").is_file():
            self.assertEqual(resp.status, 200, resp.text)
            self.assertTrue(resp.header("Content-Type").startswith("text/css"))
        # app.css is public because the login page loads it before authentication.
        resp = client.request("GET", "/assets/app.css")
        self.assertEqual(resp.status, 200, resp.text)
        self.assertTrue(resp.header("Content-Type").startswith("text/css"))
        self.assertEqual(resp.header("Cache-Control"), "no-store")

        # Protected app assets redirect unauthenticated clients.
        app_js = client.request("GET", "/assets/app.js")
        if files.joinpath("app.js").is_file():
            self.assertEqual(app_js.status, 302)
            self.assertEqual(app_js.header("Location"), "/login?next=%2F")
        self.assertEqual(client.request("GET", "/").status, 302)

        # After login, protected pages and assets are served.
        self.assertEqual(
            client.request("POST", "/api/login", {"passcode": PASSCODE}).status, 200
        )
        home = client.request("GET", "/")
        self.assertEqual(home.status, 200, home.text)
        self.assertTrue(home.header("Content-Type").startswith("text/html"))
        self.assertEqual(home.header("Cache-Control"), "no-store")
        self.assertIn("<!doctype html", home.text.lower())
        for page in ("/wrong", "/wrong/redo", "/exam", "/exam/take",
                     "/exam/result/e_0123456789ab"):
            resp = client.request("GET", page)
            self.assertEqual(resp.status, 200, (page, resp.text[:200]))
            self.assertTrue(resp.header("Content-Type").startswith("text/html"), page)
            self.assertEqual(resp.header("Cache-Control"), "no-store", page)
        # Malformed exam result ids are rejected with 404.
        for bad in ("/exam/result/bad", "/exam/result/e_12345", "/exam/result/e_zzzzzzzzzzzz"):
            resp = client.request("GET", bad)
            self.assertEqual(resp.status, 404, (bad, resp.status))

        if files.joinpath("app.js").is_file():
            js = client.request("GET", "/assets/app.js")
            self.assertEqual(js.status, 200)
            self.assertTrue(js.header("Content-Type").startswith("text/javascript"))
            self.assertEqual(js.header("Cache-Control"), "no-store")
            self.assertTrue(len(js.body) > 0)
        if files.joinpath("app.css").is_file():
            css = client.request("GET", "/assets/app.css")
            self.assertEqual(css.status, 200)
            self.assertTrue(css.header("Content-Type").startswith("text/css"))
        self.assertEqual(client.request("GET", "/assets/nope.js").status, 404)
        self.assertEqual(client.request("GET", "/assets/..%2Fapp.py").status, 404)
        # Logged-in GET /login redirects home.
        redirect = client.request("GET", "/login")
        self.assertEqual(redirect.status, 302)
        self.assertEqual(redirect.header("Location"), "/")

    def test_cwd_independent_when_package_questions_exist(self):
        pkg_questions = importlib.resources.files("app").joinpath("data").joinpath("questions.json")
        if not pkg_questions.is_file():
            self.skipTest("app/data/questions.json not built yet")
        cwd_dir = self.tmp_path / "elsewhere"
        cwd_dir.mkdir()
        srv = self._start(fixture=None, cwd=cwd_dir, env={"SZ_QUIZ_QUESTIONS_JSON": None})
        client = ApiClient(srv.base_url)
        self.assertEqual(client.request("POST", "/api/login", {"passcode": PASSCODE}).status, 200)
        boot = client.request("GET", "/api/bootstrap")
        self.assertEqual(boot.status, 200, boot.text)
        self.assertEqual(boot.json["bank"]["total"], 764)
        self.assertEqual(boot.json["bank"]["single"], 445)
        self.assertEqual(boot.json["bank"]["multi"], 319)


if __name__ == "__main__":
    unittest.main()
