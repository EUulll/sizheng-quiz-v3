"""Black-box acceptance tests for the sizheng-quiz service.

Run from the repository root::

    python3 -m unittest tests.test_acceptance -v

These tests intentionally treat the application as a black box: they start the
real service via ``./run.sh --host 127.0.0.1 --port 0 --data-dir <tmp>`` on
POSIX (on Windows: ``[sys.executable, "-m", "app.server", ...]``) and talk to
it over HTTP with urllib + http.cookiejar only.  No business source files are
imported or modified.
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import queue
import re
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
from html.parser import HTMLParser
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
IS_WINDOWS = os.name == "nt"
if IS_WINDOWS or not (REPO_ROOT / "run.sh").is_file():
    DEFAULT_SERVER_COMMAND = [sys.executable, "-m", "app.server"]
else:
    DEFAULT_SERVER_COMMAND = [str(REPO_ROOT / "run.sh")]
DEFAULT_PASSCODE = "1145141919810"
T1_ID = "b6aa660f43fccc8f"
EXPECTED_CHAPTER_COUNTS = [40, 80, 100, 100, 94, 170, 180]
BANNER_RE = re.compile(r"Listening on (https?://[^\s]+)")
EXTERNAL_URL_RE = re.compile(r"https?://[^\s\"'<>)]+", re.IGNORECASE)
ALLOWED_NAMESPACE_URLS = {
    "http://www.w3.org/2000/svg",
    "http://www.w3.org/1999/xlink",
    "http://www.w3.org/1999/xhtml",
}


# ---------------------------------------------------------------------------
# Process & HTTP helpers
# ---------------------------------------------------------------------------


class Service:
    """A started sizheng-quiz child process with stdout/stderr capture."""

    def __init__(self, command, cwd, env, data_dir, label="service"):
        self.command = list(command)
        self.cwd = str(cwd)
        self.env = env
        self.data_dir = str(data_dir)
        self.label = label
        self.proc = None
        self.stdout_lines = []
        self.stderr_lines = []
        self._lock = threading.Lock()
        self._threads = []
        self.banner_url = None
        self.port = None
        self.base_url = None

    @property
    def stdout(self):
        with self._lock:
            return "".join(self.stdout_lines)

    @property
    def stderr(self):
        with self._lock:
            return "".join(self.stderr_lines)

    def _pump(self, stream, sink, line_queue):
        try:
            for line in iter(stream.readline, ""):
                with self._lock:
                    sink.append(line)
                if line_queue is not None:
                    line_queue.put(line)
        except Exception:
            pass

    def _startup_failure(self, message):
        return (
            f"{self.label}: {message}\n"
            f"--- stdout ---\n{self.stdout[-3000:]}\n"
            f"--- stderr ---\n{self.stderr[-3000:]}"
        )

    def start(self, timeout=25.0):
        self.proc = subprocess.Popen(
            self.command,
            cwd=self.cwd,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        line_queue = queue.Queue()
        t_out = threading.Thread(
            target=self._pump,
            args=(self.proc.stdout, self.stdout_lines, line_queue),
            daemon=True,
        )
        t_err = threading.Thread(
            target=self._pump,
            args=(self.proc.stderr, self.stderr_lines, None),
            daemon=True,
        )
        self._threads = [t_out, t_err]
        t_out.start()
        t_err.start()

        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                if self.proc.poll() is not None and line_queue.empty():
                    # Let the reader thread drain whatever is left in the pipe.
                    t_out.join(timeout=1.0)
                    if line_queue.empty():
                        break
                try:
                    line = line_queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                match = BANNER_RE.search(line)
                if match:
                    url = match.group(1).rstrip(".,;)")
                    parts = urllib.parse.urlsplit(url)
                    if parts.port is None:
                        raise AssertionError(
                            self._startup_failure(
                                f"banner URL has no explicit port: {url!r}"
                            )
                        )
                    self.banner_url = url
                    self.port = parts.port
                    break

            if self.port is None:
                time.sleep(0.1)
                hint = ""
                if "Listening on" in self.stderr:
                    hint = " (banner appeared on stderr, contract requires stdout)"
                raise AssertionError(
                    self._startup_failure(
                        "did not print a parseable "
                        "'Listening on http://<host>:<port>' line on stdout "
                        f"within {timeout:.1f}s{hint}"
                    )
                )
        except Exception:
            self.stop()
            raise
        return self

    def stop(self, timeout=5.0):
        proc = self.proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
        for thread in self._threads:
            thread.join(timeout=1.0)
        self._threads = []
        if proc is not None:
            for stream_name in ("stdout", "stderr"):
                stream = getattr(proc, stream_name, None)
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass


def wait_healthz(service, base_url, timeout=10.0):
    """Wait until GET /healthz returns 200 {"ok": true}."""
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        if service.proc is not None and service.proc.poll() is not None:
            raise AssertionError(
                service._startup_failure(
                    f"process exited early (code {service.proc.returncode}) "
                    "before /healthz became ready"
                )
            )
        try:
            req = urllib.request.Request(base_url + "/healthz", method="GET")
            with urllib.request.urlopen(req, timeout=1.0) as resp:
                body = resp.read()
                if resp.status == 200:
                    data = json.loads(body.decode("utf-8"))
                    if isinstance(data, dict) and data.get("ok") is True:
                        return
                    last_error = f"unexpected /healthz JSON: {data!r}"
        except Exception as exc:  # noqa: BLE001 - connection errors are retried
            last_error = repr(exc)
        time.sleep(0.05)
    raise AssertionError(
        service._startup_failure(
            f"/healthz not ready within {timeout:.1f}s: {last_error}"
        )
    )


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Do not follow 3xx responses; surface them as HTTPError."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)


class Response:
    def __init__(self, status, headers, body, url):
        self.status = status
        self.headers = headers
        self.body = body
        self.url = url

    def text(self):
        return self.body.decode("utf-8", "replace")

    def json(self):
        try:
            return json.loads(self.body.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise AssertionError(
                f"response from {self.url} is not valid JSON "
                f"(HTTP {self.status}): {self.body[:400]!r}"
            ) from exc

    def header(self, name):
        return self.headers.get(name) if self.headers is not None else None

    def headers_all(self, name):
        if self.headers is None:
            return []
        return self.headers.get_all(name) or []


class HttpClient:
    """Small urllib client with optional CookieJar and no redirect following."""

    def __init__(self, base_url, use_cookie=True, jar=None):
        self.base_url = base_url.rstrip("/")
        self.jar = jar if jar is not None else (
            http.cookiejar.CookieJar() if use_cookie else None
        )
        handlers = [NoRedirect()]
        if self.jar is not None:
            handlers.append(urllib.request.HTTPCookieProcessor(self.jar))
        self.opener = urllib.request.build_opener(*handlers)

    def request(self, method, path, json_body=None, headers=None, timeout=10.0):
        url = path if path.startswith("http://") or path.startswith("https://") else (
            self.base_url + path
        )
        hdrs = dict(headers or {})
        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                return Response(resp.status, resp.headers, resp.read(), url)
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read()
            except Exception:
                body = b""
            status = exc.code
            hdrs_out = exc.headers
            try:
                exc.close()
            except Exception:
                pass
            return Response(status, hdrs_out, body, url)


class HtmlAudit(HTMLParser):
    """Collect resource refs and flag CSP-forbidden inline markup."""

    RESOURCE_LINK_RELS = {
        "stylesheet",
        "icon",
        "shortcut",
        "apple-touch-icon",
        "preload",
        "modulepreload",
        "manifest",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.issues = []
        self.resource_refs = []
        self._in_script = False
        self._script_has_src = False
        self._script_data = []

    def _audit_attrs(self, tag, attrs):
        for name, value in attrs:
            key = (name or "").lower()
            val = value if isinstance(value, str) else ""
            if key == "style":
                self.issues.append(f"inline style attribute on <{tag}>")
            if key.startswith("on"):
                self.issues.append(f"inline event handler {key}=... on <{tag}>")
            if key in ("href", "src", "action", "poster", "data"):
                stripped = val.strip()
                if stripped.lower().startswith(("javascript:", "http://", "https://", "//")):
                    self.issues.append(
                        f"external/forbidden URL in {key}= on <{tag}>: {stripped!r}"
                    )

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr_map = {(k or "").lower(): v for k, v in attrs}
        self._audit_attrs(tag, attrs)

        if tag == "script":
            if "src" in attr_map:
                self.resource_refs.append(("script", attr_map["src"] or ""))
                self._script_has_src = True
            else:
                self.issues.append("inline <script> without src")
                self._script_has_src = False
            self._in_script = True
            self._script_data = []
        elif tag == "style":
            self.issues.append(
                "inline <style> element (blocked by CSP style-src 'self')"
            )
        elif tag == "link":
            rels = set((attr_map.get("rel") or "").lower().split())
            if any(rel in self.RESOURCE_LINK_RELS for rel in rels):
                if attr_map.get("href"):
                    self.resource_refs.append(("link", attr_map["href"]))
        elif tag in ("img", "source"):
            if attr_map.get("src"):
                self.resource_refs.append((tag, attr_map["src"]))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag.lower() in ("script", "style"):
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "script" and self._in_script:
            data = "".join(self._script_data)
            if data.strip():
                self.issues.append(
                    f"inline script content inside <script> ({len(data)} chars)"
                )
            self._in_script = False
            self._script_has_src = False
            self._script_data = []

    def handle_data(self, data):
        if self._in_script:
            self._script_data.append(data)


# ---------------------------------------------------------------------------
# Test base
# ---------------------------------------------------------------------------


class AcceptanceTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="szquiz-acc-")
        self.addCleanup(self._tmp.cleanup)
        self.services = []
        self.addCleanup(self._cleanup_services)

    def _cleanup_services(self):
        for service in reversed(self.services):
            try:
                service.stop()
            except Exception:
                pass

    def base_env(self):
        env = os.environ.copy()
        for key in (
            "SZ_QUIZ_PASSCODE",
            "SZ_QUIZ_COOKIE_SECURE",
            "SZ_QUIZ_SESSION_DAYS",
            "SZ_QUIZ_DATA_DIR",
            "SZ_QUIZ_HOST",
            "SZ_QUIZ_PORT",
            "SZ_QUIZ_QUESTIONS_JSON",
        ):
            env.pop(key, None)
        # ``python -m app.server`` needs the repo on sys.path when cwd differs.
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = str(REPO_ROOT) + (
            os.pathsep + existing if existing else ""
        )
        env["SZ_QUIZ_LOGIN_DELAY"] = "0"
        # Keep the default passcode deterministic even if a local config file
        # exists on this machine: point SZ_QUIZ_CONFIG at a missing path.
        env["SZ_QUIZ_CONFIG"] = os.path.join(
            self._tmp.name, "no-such-config.json"
        )
        return env

    def start_service(
        self,
        data_dir=None,
        env_extra=None,
        command=None,
        cwd=None,
        label="repo-service",
    ):
        if data_dir is None:
            data_dir = os.path.join(self._tmp.name, "data")
        env = self.base_env()
        if env_extra:
            env.update(env_extra)
        cmd = (
            list(command)
            if command is not None
            else list(DEFAULT_SERVER_COMMAND)
        )
        service = Service(
            cmd
            + [
                "--host",
                "127.0.0.1",
                "--port",
                "0",
                "--data-dir",
                str(data_dir),
            ],
            cwd=cwd if cwd is not None else str(REPO_ROOT),
            env=env,
            data_dir=data_dir,
            label=label,
        )
        self.services.append(service)
        service.start()
        service.base_url = f"http://127.0.0.1:{service.port}"
        wait_healthz(service, service.base_url)
        return service

    def logged_in_client(self, service, passcode=DEFAULT_PASSCODE):
        client = HttpClient(service.base_url)
        resp = client.request(
            "POST", "/api/login", json_body={"passcode": passcode}
        )
        self.assertStatus(resp, 200, "POST /api/login")
        return client

    def assertStatus(self, resp, expected, context):
        allowed = expected if isinstance(expected, (tuple, list, set)) else (expected,)
        allowed = tuple(allowed)
        if resp.status not in allowed:
            self.fail(
                f"{context}: expected HTTP {allowed}, got {resp.status}; "
                f"body={resp.text()[:600]!r}"
            )

    def assertLoginRedirect(self, resp, original_path, context):
        self.assertStatus(resp, 302, context)
        location = resp.header("Location") or ""
        self.assertTrue(
            location,
            f"{context}: 302 response has no Location header",
        )
        parts = urllib.parse.urlsplit(location)
        self.assertEqual(
            parts.path,
            "/login",
            f"{context}: expected redirect to /login?next=..., got Location={location!r}",
        )
        query = urllib.parse.parse_qs(parts.query)
        self.assertEqual(
            query.get("next"),
            [original_path],
            f"{context}: expected next={original_path!r} in Location={location!r}",
        )

    def _iter_keys(self, value):
        if isinstance(value, dict):
            for key, child in value.items():
                yield key
                yield from self._iter_keys(child)
        elif isinstance(value, list):
            for child in value:
                yield from self._iter_keys(child)

    def assertNoAnswerFields(self, data, context, forbid_stem_options=False):
        keys = [str(k).lower() for k in self._iter_keys(data)]
        answer_keys = [k for k in keys if "answer" in k]
        self.assertFalse(
            answer_keys,
            f"{context}: response exposes answer-related fields: {sorted(set(answer_keys))}",
        )
        if forbid_stem_options:
            forbidden = [k for k in keys if k in ("stem", "options", "option")]
            self.assertFalse(
                forbidden,
                f"{context}: response exposes question-content fields: {sorted(set(forbidden))}",
            )

    def assertSecurityHeaders(self, resp, context):
        csp = resp.header("Content-Security-Policy")
        self.assertTrue(csp, f"{context}: missing Content-Security-Policy header")
        normalized_csp = re.sub(r"\s+", " ", csp or "")
        self.assertIn(
            "default-src 'self'",
            normalized_csp,
            f"{context}: CSP lacks default-src 'self': {csp!r}",
        )
        self.assertEqual(
            (resp.header("X-Content-Type-Options") or "").strip().lower(),
            "nosniff",
            f"{context}: expected X-Content-Type-Options: nosniff, got "
            f"{resp.header('X-Content-Type-Options')!r}",
        )
        self.assertEqual(
            (resp.header("Referrer-Policy") or "").strip().lower(),
            "no-referrer",
            f"{context}: expected Referrer-Policy: no-referrer, got "
            f"{resp.header('Referrer-Policy')!r}",
        )

    def assertNoStore(self, resp, context):
        cache_control = (resp.header("Cache-Control") or "").lower()
        self.assertIn(
            "no-store",
            cache_control,
            f"{context}: expected Cache-Control containing no-store, got "
            f"{resp.header('Cache-Control')!r}",
        )

    def auditHtml(self, html, context):
        audit = HtmlAudit()
        audit.feed(html)
        audit.close()
        self.assertFalse(
            audit.issues,
            f"{context}: CSP-inline/issues found: {audit.issues}",
        )
        paths = []
        for tag, ref in audit.resource_refs:
            ref = (ref or "").strip()
            if not ref or ref.startswith("#") or ref.startswith("data:"):
                continue
            if ref.lower().startswith(("http://", "https://", "//")):
                self.fail(f"{context}: external resource reference in <{tag}>: {ref!r}")
            resolved = urllib.parse.urljoin("/", ref)
            split = urllib.parse.urlsplit(resolved)
            path = split.path or "/"
            if split.query:
                path += "?" + split.query
            if path not in paths:
                paths.append(path)
        return paths

    def assertNoExternalUrls(self, text, context):
        bad = []
        for raw_url in EXTERNAL_URL_RE.findall(text):
            url = raw_url.rstrip(".,;:")
            if url in ALLOWED_NAMESPACE_URLS:
                continue
            bad.append(raw_url)
        self.assertFalse(
            bad,
            f"{context}: external http(s) URL(s) referenced: {bad[:5]}",
        )
        lowered = text.lower()
        for marker in (
            "cdnjs.cloudflare.com",
            "cdn.jsdelivr.net",
            "unpkg.com",
            "googleapis.com",
            "gstatic.com",
        ):
            self.assertNotIn(
                marker,
                lowered,
                f"{context}: third-party CDN reference {marker!r} found",
            )

    def load_bank_questions(self):
        path = REPO_ROOT / "app" / "data" / "questions.json"
        if not path.is_file():
            return None
        try:
            with path.open(encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception:
            return None
        if isinstance(data, dict):
            questions = data.get("questions")
            return questions if isinstance(questions, list) else None
        if isinstance(data, list):
            return data
        return None


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class AcceptanceTest(AcceptanceTestCase):
    def test_unauthenticated_access(self):
        service = self.start_service()
        client = HttpClient(service.base_url, use_cookie=False)

        resp = client.request("GET", "/")
        self.assertLoginRedirect(resp, "/", "anonymous GET /")

        resp = client.request("GET", "/wrong")
        self.assertLoginRedirect(resp, "/wrong", "anonymous GET /wrong")

        resp = client.request("GET", "/wrong/redo")
        self.assertLoginRedirect(resp, "/wrong/redo", "anonymous GET /wrong/redo")

        for path in ("/exam", "/exam/take", "/exam/result/e_0123456789ab"):
            resp = client.request("GET", path)
            self.assertLoginRedirect(resp, path, f"anonymous GET {path}")

        for path in (
            "/api/bootstrap",
            "/api/catalog",
            f"/api/questions/{T1_ID}",
            "/api/wrong-book",
            "/api/exams",
            "/api/exams/active",
            "/api/exams/e_0123456789ab",
        ):
            resp = client.request("GET", path)
            self.assertStatus(resp, 401, f"anonymous GET {path}")
            body = resp.json()
            self.assertIn(
                "error",
                body,
                f"anonymous GET {path}: 401 body lacks error object: {body!r}",
            )

        resp = client.request("GET", "/login")
        self.assertStatus(resp, 200, "anonymous GET /login")
        self.assertIn(
            "text/html",
            (resp.header("Content-Type") or "").lower(),
            f"GET /login Content-Type={resp.header('Content-Type')!r}",
        )

        resp = client.request("GET", "/healthz")
        self.assertStatus(resp, 200, "anonymous GET /healthz")
        health = resp.json()
        self.assertIs(health.get("ok"), True, f"/healthz body={health!r}")
        for forbidden in ("bank", "questions", "answer", "passcode"):
            self.assertNotIn(
                forbidden,
                health,
                f"/healthz should not expose business data key {forbidden!r}: {health!r}",
            )

    def test_login_cookie_session_and_logout(self):
        service = self.start_service()
        anon = HttpClient(service.base_url, use_cookie=False)

        resp = anon.request(
            "POST", "/api/login", json_body={"passcode": "definitely-wrong"}
        )
        self.assertStatus(resp, 401, "POST /api/login wrong passcode")
        payload = resp.json()
        self.assertIn(
            "error",
            payload,
            f"wrong-passcode 401 body lacks error object: {payload!r}",
        )
        self.assertTrue(
            str(payload["error"].get("message", "")).strip(),
            f"wrong-passcode 401 error has no message: {payload!r}",
        )

        client = HttpClient(service.base_url, use_cookie=True)
        resp = client.request(
            "POST", "/api/login", json_body={"passcode": DEFAULT_PASSCODE}
        )
        self.assertStatus(resp, 200, "POST /api/login correct passcode")
        payload = resp.json()
        self.assertIs(payload.get("ok"), True, f"login body={payload!r}")
        self.assertIn(
            "expires_at",
            payload,
            f"login response missing expires_at: {payload!r}",
        )

        all_set_cookies = resp.headers_all("Set-Cookie")
        session_cookie = next(
            (
                value
                for value in all_set_cookies
                if value.lower().startswith("sz_session=")
            ),
            None,
        )
        self.assertIsNotNone(
            session_cookie,
            f"login response missing sz_session Set-Cookie: {all_set_cookies!r}",
        )
        attrs = {}
        for part in session_cookie.split(";")[1:]:
            part = part.strip()
            if "=" in part:
                key, value = part.split("=", 1)
                attrs[key.strip().lower()] = value.strip().lower()
            elif part:
                attrs[part.lower()] = True
        self.assertIn(
            "httponly",
            attrs,
            f"session cookie missing HttpOnly: {session_cookie!r}",
        )
        self.assertEqual(
            attrs.get("samesite"),
            "lax",
            f"session cookie missing SameSite=Lax: {session_cookie!r}",
        )
        self.assertEqual(
            attrs.get("path"),
            "/",
            f"session cookie missing Path=/: {session_cookie!r}",
        )
        self.assertNotIn(
            "secure",
            attrs,
            f"session cookie must not be Secure over plain HTTP: {session_cookie!r}",
        )
        token = session_cookie.split(";", 1)[0].split("=", 1)[1]
        self.assertTrue(token, f"empty session token in Set-Cookie: {session_cookie!r}")

        resp = client.request("GET", "/api/bootstrap")
        self.assertStatus(resp, 200, "GET /api/bootstrap with session cookie")

        # Already logged in: /login redirects to /.
        resp = client.request("GET", "/login")
        self.assertStatus(resp, 302, "logged-in GET /login")
        location = resp.header("Location") or ""
        self.assertEqual(
            urllib.parse.urlsplit(location).path,
            "/",
            f"logged-in GET /login expected redirect to /, got Location={location!r}",
        )

        # Logout: invalidates the server-side session and clears the cookie.
        resp = client.request("POST", "/api/logout", json_body={})
        self.assertStatus(resp, 200, "POST /api/logout")
        self.assertIs(resp.json().get("ok"), True, f"logout body={resp.text()!r}")

        raw = HttpClient(service.base_url, use_cookie=False)
        resp = raw.request(
            "GET", "/api/bootstrap", headers={"Cookie": f"sz_session={token}"}
        )
        self.assertStatus(resp, 401, "old cookie replayed after logout")

        resp = client.request("GET", "/api/bootstrap")
        self.assertStatus(resp, 401, "logged-out client GET /api/bootstrap")

        resp = client.request(
            "POST", "/api/login", json_body={"passcode": DEFAULT_PASSCODE}
        )
        self.assertStatus(resp, 200, "re-login after logout")
        resp = client.request("GET", "/api/bootstrap")
        self.assertStatus(resp, 200, "GET /api/bootstrap after re-login")

    def test_bootstrap_and_catalog_contract(self):
        service = self.start_service()
        client = self.logged_in_client(service)

        resp = client.request("GET", "/api/bootstrap")
        self.assertStatus(resp, 200, "GET /api/bootstrap")
        before = resp.json()
        self.assertNoAnswerFields(before, "GET /api/bootstrap", forbid_stem_options=True)

        self.assertIn("bank", before)
        bank = before["bank"]
        self.assertEqual(bank.get("total"), 764, f"bank.total={bank.get('total')!r}")
        self.assertEqual(bank.get("single"), 445, f"bank.single={bank.get('single')!r}")
        self.assertEqual(bank.get("multi"), 319, f"bank.multi={bank.get('multi')!r}")
        chapters = bank.get("chapters")
        self.assertIsInstance(chapters, list, f"bank.chapters={chapters!r}")
        self.assertEqual(len(chapters), 7, f"expected 7 chapters, got {chapters!r}")
        ordered = sorted(chapters, key=lambda item: item.get("order", 0))
        counts = [item.get("count") for item in ordered]
        self.assertEqual(
            counts,
            EXPECTED_CHAPTER_COUNTS,
            f"chapter counts={counts!r}",
        )
        for chapter in chapters:
            for field in ("code", "title", "order", "count"):
                self.assertIn(
                    field,
                    chapter,
                    f"bootstrap chapter missing field {field!r}: {chapter!r}",
                )
            self.assertTrue(str(chapter["title"]).strip())
        self.assertEqual(ordered[0].get("code"), "intro")
        self.assertEqual(ordered[0].get("title"), "绪论")
        self.assertEqual(before.get("wrong_count"), 0, f"fresh wrong_count={before!r}")
        self.assertEqual(
            before.get("wrong_counts"),
            {"exam": 0, "practice": 0, "mastered": 0, "active": 0, "all": 0, "both": 0},
            f"fresh wrong_counts={before.get('wrong_counts')!r}",
        )
        self.assertIsNone(
            before.get("active_exam"),
            f"fresh active_exam={before.get('active_exam')!r}",
        )
        self.assertIn("progress", before)
        self.assertIsInstance(before["progress"], dict)
        self.assertIn("attempt_total", before)
        self.assertIn("server_time", before)

        resp = client.request("GET", "/api/catalog")
        self.assertStatus(resp, 200, "GET /api/catalog")
        catalog = resp.json()
        self.assertNoAnswerFields(
            catalog, "GET /api/catalog", forbid_stem_options=True
        )
        items = catalog.get("items")
        self.assertIsInstance(items, list, f"catalog.items={type(items)!r}")
        self.assertEqual(len(items), 764, f"catalog item count={len(items)}")
        orders = [item.get("global_order") for item in items]
        self.assertEqual(
            orders,
            list(range(764)),
            "catalog items must be sorted ascending by global_order 0..763",
        )
        ids = [item.get("id") for item in items]
        self.assertEqual(
            len(set(ids)),
            764,
            "catalog ids must be unique (764 unique ids)",
        )
        type_counts = {"single": 0, "multi": 0}
        for item in items:
            if item.get("type") in type_counts:
                type_counts[item["type"]] += 1
        self.assertEqual(
            type_counts,
            {"single": 445, "multi": 319},
            f"catalog type counts={type_counts!r}",
        )

        first = items[0]
        self.assertEqual(first.get("id"), T1_ID, f"first catalog item={first!r}")
        self.assertEqual(first.get("type"), "single")
        self.assertEqual(first.get("chapter_code"), "intro")
        self.assertEqual(first.get("section_order"), 0)
        self.assertEqual(first.get("number"), 1)
        self.assertEqual(first.get("global_order"), 0)
        self.assertFalse(first.get("in_wrong_book"), f"first item={first!r}")
        self.assertEqual(first.get("attempts"), 0, f"first item={first!r}")

        required_fields = {
            "id",
            "chapter_code",
            "section_order",
            "number",
            "type",
            "global_order",
            "active",
            "attempts",
            "last_correct",
            "in_wrong_book",
        }
        missing = required_fields - set(first)
        self.assertFalse(
            missing,
            f"catalog item missing required fields {sorted(missing)}: {first!r}",
        )
        for item in items:
            self.assertFalse(
                required_fields - set(item),
                f"catalog item {item.get('id')!r} missing fields: "
                f"{sorted(required_fields - set(item))}",
            )

    def test_question_t1_flow_and_wrong_book(self):
        service = self.start_service()
        client = self.logged_in_client(service)

        resp = client.request("GET", f"/api/questions/{T1_ID}")
        self.assertStatus(resp, 200, f"GET /api/questions/{T1_ID} unanswered")
        detail = resp.json()
        question = detail.get("question")
        self.assertIsInstance(question, dict, f"question detail={detail!r}")
        self.assertEqual(question.get("id"), T1_ID)
        self.assertEqual(question.get("type"), "single")
        self.assertEqual(question.get("number"), 1)
        self.assertEqual(question.get("global_order"), 0)
        chapter = question.get("chapter")
        self.assertIsInstance(chapter, dict, f"question.chapter={chapter!r}")
        self.assertEqual(chapter.get("code"), "intro")
        self.assertEqual(chapter.get("title"), "绪论")
        self.assertEqual(chapter.get("order"), 0)
        section = question.get("section")
        self.assertIsInstance(section, dict, f"question.section={section!r}")
        self.assertEqual(section.get("order"), 0)
        self.assertIn(
            "单选",
            str(section.get("label", "")),
            f"section.label={section.get('label')!r}",
        )
        self.assertTrue(
            isinstance(question.get("stem"), str) and question["stem"].strip(),
            f"stem={question.get('stem')!r}",
        )
        options = question.get("options")
        self.assertIsInstance(options, list, f"options={options!r}")
        self.assertEqual(len(options), 4, f"T1 options={options!r}")
        self.assertEqual(
            [opt.get("key") for opt in options],
            ["A", "B", "C", "D"],
            f"T1 option keys={options!r}",
        )
        for opt in options:
            self.assertTrue(
                isinstance(opt.get("text"), str) and opt["text"].strip(),
                f"empty option text: {opt!r}",
            )

        stats = detail.get("stats")
        self.assertIsInstance(stats, dict, f"stats={stats!r}")
        self.assertEqual(stats.get("attempts"), 0)
        self.assertEqual(stats.get("correct_count"), 0)
        self.assertEqual(stats.get("wrong_count"), 0)
        self.assertFalse(stats.get("in_wrong_book"))
        self.assertIn("last_attempt", detail)
        self.assertIsNone(detail["last_attempt"], f"unanswered last_attempt={detail['last_attempt']!r}")
        for container, name in ((question, "question"), (stats, "stats")):
            if "answer_keys" in container:
                self.assertIn(
                    container["answer_keys"],
                    (None, []),
                    f"unanswered {name} exposes answer_keys={container['answer_keys']!r}",
                )

        # Submit a wrong answer -> enters wrong book.
        attempt_wrong = str(uuid.uuid4())
        resp = client.request(
            "POST",
            "/api/answers",
            json_body={
                "qid": T1_ID,
                "mode": "sequential",
                "selected": ["B"],
                "attempt_id": attempt_wrong,
            },
        )
        self.assertStatus(resp, 200, "POST /api/answers wrong B")
        answer = resp.json()
        for field in (
            "qid",
            "mode",
            "is_correct",
            "selected",
            "answer_keys",
            "attempts",
            "wrong_book",
            "idempotent",
        ):
            self.assertIn(field, answer, f"answer response missing {field!r}: {answer!r}")
        self.assertEqual(answer["qid"], T1_ID)
        self.assertEqual(answer["mode"], "sequential")
        self.assertFalse(answer["is_correct"], f"wrong answer judged: {answer!r}")
        self.assertEqual(answer["selected"], ["B"])
        self.assertEqual(answer["answer_keys"], ["A"])
        self.assertEqual(answer["attempts"], 1)
        self.assertTrue(answer["wrong_book"])
        self.assertFalse(answer["idempotent"])

        resp = client.request("GET", "/api/wrong-book")
        self.assertStatus(resp, 200, "GET /api/wrong-book after wrong")
        wrong_book = resp.json()
        wb_items = wrong_book.get("items")
        self.assertIsInstance(wb_items, list, f"wrong-book={wrong_book!r}")
        self.assertEqual(
            wrong_book.get("count"),
            len(wb_items),
            f"wrong-book count mismatch: {wrong_book!r}",
        )
        self.assertGreaterEqual(wrong_book.get("count", 0), 1)
        self.assertEqual(
            wrong_book.get("counts"),
            {"exam": 0, "practice": 1, "mastered": 0, "active": 1, "all": 1, "both": 0},
            f"wrong-book counts after practice wrong={wrong_book.get('counts')!r}",
        )
        for key in ("exam", "practice", "mastered"):
            self.assertIsInstance(
                (wrong_book.get("categories") or {}).get(key),
                list,
                f"wrong-book categories.{key} missing: {wrong_book!r}",
            )
        self.assertIn(
            T1_ID,
            {item.get("id") for item in wrong_book["categories"]["practice"]},
            f"T1 missing from categories.practice: {wrong_book!r}",
        )
        self.assertEqual(wrong_book["categories"]["exam"], [])
        self.assertEqual(wrong_book["categories"]["mastered"], [])
        wb_by_id = {item.get("id"): item for item in wb_items}
        self.assertIn(T1_ID, wb_by_id, f"T1 missing from wrong book: {wrong_book!r}")
        wb_item = wb_by_id[T1_ID]
        for field in (
            "id",
            "chapter_code",
            "section_order",
            "number",
            "type",
            "added_at",
            "last_wrong_at",
        ):
            self.assertIn(field, wb_item, f"wrong-book item missing {field}: {wb_item!r}")
        self.assertEqual(wb_item.get("chapter_code"), "intro")
        self.assertEqual(wb_item.get("section_order"), 0)
        self.assertEqual(wb_item.get("number"), 1)
        self.assertEqual(wb_item.get("type"), "single")

        resp = client.request("GET", "/api/bootstrap")
        self.assertStatus(resp, 200, "GET /api/bootstrap after wrong")
        boot = resp.json()
        self.assertGreaterEqual(
            boot.get("wrong_count", 0),
            1,
            f"bootstrap wrong_count after wrong={boot.get('wrong_count')!r}",
        )

        resp = client.request("GET", "/api/catalog")
        self.assertStatus(resp, 200, "GET /api/catalog after wrong")
        cat_item = next(
            item for item in resp.json()["items"] if item.get("id") == T1_ID
        )
        self.assertEqual(cat_item.get("attempts"), 1)
        self.assertTrue(cat_item.get("in_wrong_book"))
        self.assertFalse(cat_item.get("last_correct"))

        resp = client.request("GET", f"/api/questions/{T1_ID}")
        self.assertStatus(resp, 200, f"GET /api/questions/{T1_ID} after wrong")
        detail = resp.json()
        stats = detail["stats"]
        self.assertEqual(stats.get("attempts"), 1)
        self.assertTrue(stats.get("in_wrong_book"))
        last = detail.get("last_attempt")
        self.assertIsInstance(last, dict, f"last_attempt after wrong={last!r}")
        self.assertEqual(last.get("selected"), ["B"])
        self.assertFalse(last.get("is_correct"))
        self.assertEqual(last.get("answer_keys"), ["A"])
        self.assertIn("answered_at", last)

        # "Do it again" in sequential mode with the correct answer: new
        # semantics — the question STAYS in the wrong book (active) until it
        # is mastered through review/redo.
        attempt_correct = str(uuid.uuid4())
        resp = client.request(
            "POST",
            "/api/answers",
            json_body={
                "qid": T1_ID,
                "mode": "sequential",
                "selected": ["A"],
                "attempt_id": attempt_correct,
            },
        )
        self.assertStatus(resp, 200, "POST /api/answers correct A")
        answer = resp.json()
        self.assertEqual(answer["qid"], T1_ID)
        self.assertTrue(answer["is_correct"], f"correct answer judged: {answer!r}")
        self.assertEqual(answer["answer_keys"], ["A"])
        self.assertEqual(answer["attempts"], 2)
        self.assertTrue(
            answer["wrong_book"],
            f"sequential correct must not remove the item: {answer!r}",
        )
        self.assertFalse(answer["idempotent"])

        resp = client.request("GET", "/api/wrong-book")
        self.assertStatus(resp, 200, "GET /api/wrong-book after sequential correct")
        wrong_book = resp.json()
        wb_ids = {item.get("id") for item in wrong_book.get("items", [])}
        self.assertIn(T1_ID, wb_ids, f"T1 left wrong book after sequential correct: {wrong_book!r}")
        self.assertEqual(wrong_book.get("count"), len(wrong_book.get("items", [])))
        self.assertEqual(wrong_book["items"][0]["correct_streak"], 0)

        resp = client.request("GET", "/api/bootstrap")
        self.assertStatus(resp, 200, "GET /api/bootstrap after sequential correct")
        self.assertEqual(
            resp.json().get("wrong_count"),
            1,
            f"bootstrap wrong_count after sequential correct={resp.text()!r}",
        )

        # Three consecutive correct answers in review mode auto-master it.
        for index, expected_streak in enumerate((1, 2, 3), start=1):
            resp = client.request(
                "POST",
                "/api/answers",
                json_body={
                    "qid": T1_ID,
                    "mode": "review",
                    "selected": ["A"],
                    "attempt_id": str(uuid.uuid4()),
                },
            )
            self.assertStatus(resp, 200, f"POST /api/answers review correct #{index}")
            answer = resp.json()
            self.assertTrue(answer["is_correct"], f"review #{index}: {answer!r}")
            self.assertEqual(answer["attempts"], 2 + index)
            ws = answer.get("wrong_state")
            self.assertIsInstance(ws, dict, f"review #{index} wrong_state={ws!r}")
            self.assertEqual(ws.get("correct_streak"), expected_streak)
            self.assertEqual(
                ws.get("auto_mastered_now"),
                index == 3,
                f"review #{index} auto_mastered_now={ws.get('auto_mastered_now')!r}",
            )
            self.assertEqual(answer["wrong_book"], index < 3)

        resp = client.request("GET", "/api/wrong-book")
        self.assertStatus(resp, 200, "GET /api/wrong-book after mastery")
        wrong_book = resp.json()
        wb_ids = {item.get("id") for item in wrong_book.get("items", [])}
        self.assertNotIn(T1_ID, wb_ids, f"T1 still active after mastery: {wrong_book!r}")
        self.assertEqual(wrong_book.get("count"), 0)
        self.assertEqual(wrong_book.get("counts", {}).get("mastered"), 1)
        self.assertEqual(
            [item.get("id") for item in wrong_book.get("categories", {}).get("mastered", [])],
            [T1_ID],
        )
        mastered = wrong_book["categories"]["mastered"][0]
        self.assertEqual(mastered.get("mastered_by"), "auto")
        self.assertEqual(mastered.get("status"), "mastered")

        resp = client.request("GET", "/api/bootstrap")
        self.assertStatus(resp, 200, "GET /api/bootstrap after mastery")
        boot = resp.json()
        self.assertEqual(
            boot.get("wrong_count"),
            0,
            f"bootstrap wrong_count after mastery={resp.text()!r}",
        )
        self.assertEqual(boot["wrong_counts"]["mastered"], 1)
        self.assertEqual(boot["wrong_counts"]["active"], 0)

        resp = client.request("GET", f"/api/questions/{T1_ID}")
        self.assertStatus(resp, 200, f"GET /api/questions/{T1_ID} after mastery")
        detail = resp.json()
        self.assertEqual(detail["stats"].get("attempts"), 5)
        self.assertFalse(detail["stats"].get("in_wrong_book"))
        self.assertEqual(detail["stats"]["wrong_state"]["status"], "mastered")
        last = detail.get("last_attempt")
        self.assertIsInstance(last, dict)
        self.assertTrue(last.get("is_correct"))
        self.assertEqual(last.get("answer_keys"), ["A"])

    def test_multi_choice_grading(self):
        service = self.start_service()
        client = self.logged_in_client(service)

        questions = self.load_bank_questions()
        target = None
        if questions:
            for question in questions:
                options = question.get("options") or []
                answer_keys = question.get("answer_keys") or []
                if (
                    question.get("type") == "multi"
                    and len(options) == 4
                    and len(answer_keys) >= 2
                ):
                    target = question
                    break

        if target is not None:
            qid = target["id"]
            option_keys = [
                opt.get("key") if isinstance(opt, dict) else opt
                for opt in target["options"]
            ]
            answer_keys = sorted(str(k).upper() for k in target["answer_keys"])
        else:
            # Fallback without reading app/data/questions.json: discover via API.
            resp = client.request("GET", "/api/catalog")
            self.assertStatus(resp, 200, "GET /api/catalog for multi discovery")
            multi_items = [
                item
                for item in resp.json().get("items", [])
                if item.get("type") == "multi"
            ]
            self.assertTrue(multi_items, "catalog has no multi-choice question")
            qid = multi_items[0]["id"]
            resp = client.request("GET", f"/api/questions/{qid}")
            self.assertStatus(resp, 200, f"GET /api/questions/{qid} for multi")
            option_keys = [
                opt["key"] for opt in resp.json()["question"]["options"]
            ]
            # A multi-choice answer always has >= 2 keys, so one key is wrong.
            probe = client.request(
                "POST",
                "/api/answers",
                json_body={
                    "qid": qid,
                    "mode": "sequential",
                    "selected": [option_keys[0]],
                    "attempt_id": str(uuid.uuid4()),
                },
            )
            self.assertStatus(probe, 200, f"probe wrong answer on multi {qid}")
            probe_json = probe.json()
            self.assertFalse(probe_json.get("is_correct"))
            answer_keys = sorted(probe_json["answer_keys"])

        self.assertGreaterEqual(len(answer_keys), 2, f"multi answer_keys={answer_keys!r}")
        self.assertTrue(set(answer_keys) <= set(option_keys), f"answer keys {answer_keys} not in options {option_keys}")
        invalid_letter = next(
            (letter for letter in "EFGH" if letter not in option_keys), None
        )
        self.assertIsNotNone(
            invalid_letter,
            f"could not find a non-option letter for options {option_keys}",
        )

        # 1. Proper subset of the answer set (not equal) -> wrong, enters book.
        subset = answer_keys[:-1]
        self.assertNotEqual(set(subset), set(answer_keys))
        self.assertTrue(set(subset) < set(answer_keys))
        resp = client.request(
            "POST",
            "/api/answers",
            json_body={
                "qid": qid,
                "mode": "sequential",
                "selected": subset,
                "attempt_id": str(uuid.uuid4()),
            },
        )
        self.assertStatus(resp, 200, f"POST /api/answers multi subset {subset}")
        result = resp.json()
        self.assertFalse(result.get("is_correct"), f"subset judged correct: {result!r}")
        self.assertEqual(result.get("answer_keys"), answer_keys)
        self.assertTrue(result.get("wrong_book"))

        resp = client.request("GET", "/api/wrong-book")
        self.assertStatus(resp, 200, "GET /api/wrong-book after multi wrong")
        self.assertIn(
            qid,
            {item.get("id") for item in resp.json().get("items", [])},
            f"multi {qid} missing from wrong book after wrong answer",
        )

        # 2. Shuffled (reversed) full answer set in review mode -> correct.
        # New semantics: the first correct review only advances the streak;
        # three consecutive review-corrects auto-master the question.
        shuffled = list(reversed(answer_keys))
        if shuffled == sorted(shuffled):
            shuffled = shuffled[1:] + shuffled[:1]
        resp = client.request(
            "POST",
            "/api/answers",
            json_body={
                "qid": qid,
                "mode": "review",
                "selected": shuffled,
                "attempt_id": str(uuid.uuid4()),
            },
        )
        self.assertStatus(resp, 200, f"POST /api/answers multi shuffled {shuffled}")
        result = resp.json()
        self.assertTrue(result.get("is_correct"), f"shuffled correct judged wrong: {result!r}")
        self.assertEqual(result.get("answer_keys"), answer_keys)
        self.assertTrue(
            result.get("wrong_book"),
            f"first review-correct must keep item active: {result!r}",
        )
        self.assertEqual(result.get("mode"), "review")
        self.assertEqual(result["wrong_state"]["correct_streak"], 1)
        self.assertFalse(result["wrong_state"]["auto_mastered_now"])

        resp = client.request("GET", "/api/wrong-book")
        self.assertStatus(resp, 200, "GET /api/wrong-book after first review correct")
        self.assertIn(
            qid,
            {item.get("id") for item in resp.json().get("items", [])},
            f"multi {qid} removed too early after 1 review-correct",
        )

        for streak in (2, 3):
            resp = client.request(
                "POST",
                "/api/answers",
                json_body={
                    "qid": qid,
                    "mode": "review",
                    "selected": answer_keys if streak == 3 else shuffled,
                    "attempt_id": str(uuid.uuid4()),
                },
            )
            self.assertStatus(resp, 200, f"POST /api/answers multi review correct streak={streak}")
            result = resp.json()
            self.assertTrue(result.get("is_correct"), f"streak={streak}: {result!r}")
            self.assertEqual(result["wrong_state"]["correct_streak"], streak)
            self.assertEqual(
                result["wrong_state"]["auto_mastered_now"],
                streak == 3,
                f"streak={streak} auto_mastered_now={result['wrong_state']['auto_mastered_now']!r}",
            )
            self.assertEqual(result.get("wrong_book"), streak < 3)

        resp = client.request("GET", "/api/wrong-book")
        self.assertStatus(resp, 200, "GET /api/wrong-book after multi mastered")
        wrong_book = resp.json()
        self.assertNotIn(
            qid,
            {item.get("id") for item in wrong_book.get("items", [])},
            f"multi {qid} still active in wrong book after auto mastery",
        )
        self.assertEqual(wrong_book["counts"]["mastered"], 1)
        self.assertIn(
            qid,
            {item.get("id") for item in wrong_book["categories"]["mastered"]},
            f"multi {qid} missing from mastered category: {wrong_book!r}",
        )

        # 3. Invalid selections -> 400 and no attempt counted.
        resp = client.request("GET", f"/api/questions/{qid}")
        self.assertStatus(resp, 200, f"GET /api/questions/{qid} before invalid submits")
        attempts_before = resp.json()["stats"].get("attempts")

        resp = client.request(
            "POST",
            "/api/answers",
            json_body={
                "qid": qid,
                "mode": "sequential",
                "selected": [answer_keys[0], invalid_letter],
                "attempt_id": str(uuid.uuid4()),
            },
        )
        self.assertStatus(resp, 400, f"POST /api/answers with non-option {invalid_letter}")
        self.assertIn("error", resp.json())

        resp = client.request(
            "POST",
            "/api/answers",
            json_body={
                "qid": qid,
                "mode": "sequential",
                "selected": [],
                "attempt_id": str(uuid.uuid4()),
            },
        )
        self.assertStatus(resp, 400, "POST /api/answers with empty selected")
        self.assertIn("error", resp.json())

        resp = client.request("GET", f"/api/questions/{qid}")
        self.assertStatus(resp, 200, f"GET /api/questions/{qid} after invalid submits")
        self.assertEqual(
            resp.json()["stats"].get("attempts"),
            attempts_before,
            "rejected (400) submissions must not increment attempts",
        )

    def test_attempt_idempotency(self):
        service = self.start_service()
        client = self.logged_in_client(service)
        attempt_id = str(uuid.uuid4())
        payload = {
            "qid": T1_ID,
            "mode": "sequential",
            "selected": ["B"],
            "attempt_id": attempt_id,
        }

        first = client.request("POST", "/api/answers", json_body=payload)
        self.assertStatus(first, 200, "first POST /api/answers")
        first_json = first.json()
        self.assertFalse(first_json.get("idempotent"))
        self.assertEqual(first_json.get("attempts"), 1)
        self.assertTrue(first_json.get("wrong_book"))

        replay = client.request("POST", "/api/answers", json_body=dict(payload))
        self.assertStatus(replay, 200, "replayed POST /api/answers same attempt_id")
        replay_json = replay.json()
        self.assertTrue(
            replay_json.get("idempotent"),
            f"replayed attempt_id must return idempotent=true: {replay_json!r}",
        )
        self.assertEqual(
            replay_json.get("attempts"),
            first_json.get("attempts"),
            f"replay changed attempts: first={first_json!r} replay={replay_json!r}",
        )
        self.assertEqual(replay_json.get("attempts"), 1)
        for field in (
            "qid",
            "mode",
            "is_correct",
            "selected",
            "answer_keys",
            "wrong_book",
        ):
            self.assertEqual(
                replay_json.get(field),
                first_json.get(field),
                f"replay field {field!r} differs: first={first_json!r} replay={replay_json!r}",
            )

        resp = client.request("GET", f"/api/questions/{T1_ID}")
        self.assertStatus(resp, 200, "GET question after replay")
        self.assertEqual(
            resp.json()["stats"].get("attempts"),
            1,
            "replayed attempt_id must not increment question attempts",
        )

        resp = client.request("GET", "/api/catalog")
        self.assertStatus(resp, 200, "GET catalog after replay")
        item = next(it for it in resp.json()["items"] if it.get("id") == T1_ID)
        self.assertEqual(item.get("attempts"), 1)

        resp = client.request("GET", "/api/bootstrap")
        self.assertStatus(resp, 200, "GET bootstrap after replay")
        self.assertEqual(
            resp.json().get("attempt_total"),
            1,
            "replayed attempt_id must not increment attempt_total",
        )

    def test_progress_update(self):
        service = self.start_service()
        client = self.logged_in_client(service)

        resp = client.request("GET", "/api/catalog")
        self.assertStatus(resp, 200, "GET /api/catalog before progress")
        catalog_before = resp.json()

        resp = client.request(
            "PUT",
            "/api/progress",
            json_body={"qid": T1_ID, "mode": "sequential"},
        )
        self.assertStatus(resp, 200, "PUT /api/progress T1 sequential")
        progress = resp.json()
        self.assertEqual(progress.get("last_qid"), T1_ID)
        self.assertEqual(progress.get("last_mode"), "sequential")
        self.assertIn("updated_at", progress)

        resp = client.request("GET", "/api/bootstrap")
        self.assertStatus(resp, 200, "GET /api/bootstrap after progress")
        boot = resp.json()
        self.assertEqual(
            boot.get("progress", {}).get("last_qid"),
            T1_ID,
            f"bootstrap progress={boot.get('progress')!r}",
        )
        self.assertEqual(boot.get("progress", {}).get("last_mode"), "sequential")

        resp = client.request("GET", "/api/catalog")
        self.assertStatus(resp, 200, "GET /api/catalog after progress")
        catalog_after = resp.json()
        self.assertEqual(
            catalog_after,
            catalog_before,
            "PUT /api/progress must not change catalog attempts/stats",
        )

    def test_restart_persistence(self):
        data_dir = os.path.join(self._tmp.name, "persist-data")
        service = self.start_service(data_dir=data_dir)
        client = self.logged_in_client(service)

        # wrong -> correct -> wrong leaves attempts=3 and T1 in the wrong book.
        for selected, expected_correct in ((["B"], False), (["A"], True), (["B"], False)):
            resp = client.request(
                "POST",
                "/api/answers",
                json_body={
                    "qid": T1_ID,
                    "mode": "sequential",
                    "selected": selected,
                    "attempt_id": str(uuid.uuid4()),
                },
            )
            self.assertStatus(resp, 200, f"POST /api/answers selected={selected}")
            self.assertEqual(
                resp.json().get("is_correct"),
                expected_correct,
                f"selected={selected} result={resp.text()!r}",
            )

        resp = client.request(
            "PUT",
            "/api/progress",
            json_body={"qid": T1_ID, "mode": "sequential"},
        )
        self.assertStatus(resp, 200, "PUT /api/progress before restart")

        def snapshot(client):
            out = {}
            for name, path in (
                ("bootstrap", "/api/bootstrap"),
                ("catalog", "/api/catalog"),
                ("wrong_book", "/api/wrong-book"),
                ("question", f"/api/questions/{T1_ID}"),
            ):
                r = client.request("GET", path)
                self.assertStatus(r, 200, f"snapshot GET {path}")
                out[name] = r.json()
            return out

        before = snapshot(client)
        self.assertEqual(before["question"]["stats"].get("attempts"), 3)
        self.assertTrue(before["question"]["stats"].get("in_wrong_book"))
        self.assertEqual(before["bootstrap"].get("wrong_count"), 1)
        self.assertEqual(before["wrong_book"].get("count"), 1)
        self.assertEqual(before["wrong_book"]["items"][0]["status"], "active")

        # Stop the service; begin a brand new process on the same data dir.
        service.stop()
        restarted = self.start_service(data_dir=data_dir, label="repo-service-restarted")
        # Reuse the exact same CookieJar (i.e. the original session cookie).
        client.base_url = restarted.base_url

        resp = client.request("GET", "/api/bootstrap")
        self.assertStatus(resp, 200, "GET /api/bootstrap after restart with old cookie")

        after = snapshot(client)
        for key in (
            "bank", "progress", "wrong_count", "wrong_counts",
            "active_exam", "attempt_total",
        ):
            self.assertEqual(
                after["bootstrap"].get(key),
                before["bootstrap"].get(key),
                f"bootstrap.{key} changed across restart: "
                f"before={before['bootstrap'].get(key)!r} after={after['bootstrap'].get(key)!r}",
            )
        self.assertEqual(
            after["catalog"],
            before["catalog"],
            "catalog state changed across restart",
        )
        self.assertEqual(
            after["wrong_book"],
            before["wrong_book"],
            "wrong-book state changed across restart",
        )
        self.assertEqual(
            after["question"]["stats"],
            before["question"]["stats"],
            "question stats changed across restart",
        )
        self.assertEqual(
            after["question"]["last_attempt"],
            before["question"]["last_attempt"],
            "question last_attempt changed across restart",
        )

    def test_pages_static_and_security_headers(self):
        service = self.start_service()
        anon = HttpClient(service.base_url, use_cookie=False)

        login_resp = anon.request("GET", "/login")
        self.assertStatus(login_resp, 200, "anonymous GET /login")
        self.assertIn(
            "text/html",
            (login_resp.header("Content-Type") or "").lower(),
            f"GET /login Content-Type={login_resp.header('Content-Type')!r}",
        )
        self.assertSecurityHeaders(login_resp, "GET /login")
        login_html = login_resp.text()
        login_resources = self.auditHtml(login_html, "login.html")
        self.assertNoExternalUrls(login_html, "login.html")

        for path in login_resources:
            resp = anon.request("GET", path)
            self.assertStatus(resp, 200, f"anonymous GET login asset {path}")
            self.assertTrue(resp.body, f"empty login asset {path}")
            if path.endswith(".js"):
                self.assertIn(
                    "javascript",
                    (resp.header("Content-Type") or "").lower(),
                    f"{path} Content-Type={resp.header('Content-Type')!r}",
                )
            elif path.endswith(".css"):
                self.assertIn(
                    "text/css",
                    (resp.header("Content-Type") or "").lower(),
                    f"{path} Content-Type={resp.header('Content-Type')!r}",
                )
            self.assertNoExternalUrls(resp.text(), f"login asset {path}")

        client = self.logged_in_client(service)
        index_resp = None
        for path in (
            "/", "/wrong", "/wrong/redo",
            "/exam", "/exam/take", "/exam/result/e_0123456789ab",
        ):
            resp = client.request("GET", path)
            self.assertStatus(resp, 200, f"GET {path} with session cookie")
            content_type = (resp.header("Content-Type") or "").lower()
            self.assertIn("text/html", content_type, f"GET {path} Content-Type={content_type!r}")
            self.assertTrue(resp.text().strip(), f"GET {path} returned empty body")
            self.assertSecurityHeaders(resp, f"GET {path}")
            if path == "/":
                index_resp = resp

        self.assertIsNotNone(index_resp)
        index_html = index_resp.text()
        self.assertNoExternalUrls(index_html, "index.html")
        resource_paths = self.auditHtml(index_html, "index.html")
        self.assertTrue(
            resource_paths,
            "index.html references no static resources (script/link/img)",
        )
        self.assertTrue(
            any(path.split("?")[0].endswith(".js") for path in resource_paths),
            f"index.html should reference a JS script resource, found {resource_paths!r}",
        )

        for path in resource_paths:
            resp = client.request("GET", path)
            self.assertStatus(resp, 200, f"GET / static resource {path}")
            self.assertTrue(resp.body, f"empty static resource {path}")
            clean_path = path.split("?")[0]
            content_type = (resp.header("Content-Type") or "").lower()
            if clean_path.endswith(".js"):
                self.assertIn("javascript", content_type, f"{path} Content-Type={content_type!r}")
            elif clean_path.endswith(".css"):
                self.assertIn("text/css", content_type, f"{path} Content-Type={content_type!r}")
            elif clean_path.endswith(".svg"):
                self.assertIn("image/svg+xml", content_type, f"{path} Content-Type={content_type!r}")
            self.assertNoExternalUrls(resp.text(), f"static resource {path}")

        # API responses: Cache-Control: no-store (and standard security headers).
        for path in (
            "/api/bootstrap",
            "/api/catalog",
            f"/api/questions/{T1_ID}",
            "/api/wrong-book",
        ):
            resp = client.request("GET", path)
            self.assertStatus(resp, 200, f"GET {path} header check")
            self.assertNoStore(resp, f"GET {path}")
            self.assertSecurityHeaders(resp, f"GET {path}")

    def test_login_rate_limit(self):
        service = self.start_service(env_extra={"SZ_QUIZ_LOGIN_DELAY": "0"})
        client = HttpClient(service.base_url, use_cookie=False)

        statuses = []
        retry_after = None
        for index in range(6):
            resp = client.request(
                "POST",
                "/api/login",
                json_body={"passcode": f"wrong-attempt-{index}"},
            )
            statuses.append(resp.status)
            if resp.status == 429:
                retry_after = resp.header("Retry-After")
                break
            if resp.status != 401:
                self.fail(
                    f"unexpected status on wrong login attempt {index + 1}: "
                    f"HTTP {resp.status}; body={resp.text()[:400]!r}; "
                    f"statuses so far={statuses!r}"
                )

        self.assertGreaterEqual(
            len(statuses),
            5,
            f"rate limit not triggered by 5th attempt; statuses={statuses!r}",
        )
        self.assertEqual(
            statuses[:4],
            [401, 401, 401, 401],
            f"first 4 wrong login attempts must be 401; statuses={statuses!r}",
        )
        if statuses[4] == 429:
            pass
        elif statuses[4] == 401:
            self.assertGreaterEqual(
                len(statuses),
                6,
                f"expected 6th wrong login attempt to be 429; statuses={statuses!r}",
            )
            self.assertEqual(
                statuses[5],
                429,
                f"expected 6th wrong login attempt to be 429; statuses={statuses!r}",
            )
        else:
            self.fail(f"unexpected statuses={statuses!r}")

        self.assertIsNotNone(
            retry_after,
            f"429 response must include Retry-After header; statuses={statuses!r}",
        )
        try:
            retry_seconds = int(float(retry_after))
        except (TypeError, ValueError):
            self.fail(f"Retry-After header is not numeric: {retry_after!r}")
        self.assertGreater(
            retry_seconds,
            0,
            f"Retry-After should be a positive number of seconds, got {retry_after!r}",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
