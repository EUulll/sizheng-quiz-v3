#!/usr/bin/env python3
"""Black-box smoke test for the packed single-file sizheng-quiz.app.

Usage::

    python3 scripts/verify_packed_app.py
    python3 scripts/verify_packed_app.py --app /path/to/sizheng-quiz.app

The script starts the packed executable with a temporary data directory and
exercises the core acceptance path over HTTP (stdlib only).  It exits 0 on
success and 1 on failure, always terminating the child process and removing
the temporary directory.
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from html.parser import HTMLParser
from pathlib import Path

DEFAULT_APP = "/home/lc3124/Executable/App/sizheng-quiz.app"
DEFAULT_PASSCODE = "1145141919810"
T1_ID = "b6aa660f43fccc8f"
BANNER_RE = re.compile(r"Listening on (https?://[^\s]+)")
IS_WINDOWS = os.name == "nt"
EXAM_ID_RE = re.compile(r"^e_[0-9a-f]{12}$")
ROUND_ID_RE = re.compile(r"^r_[0-9a-f]{12}$")


def app_command(app_path: Path) -> list[str]:
    """Command prefix used to launch the packed artifact.

    POSIX zipapps are directly executable (shebang + mode 755). Windows cannot
    exec a shebang script, so .app/zipapp artifacts are launched through the
    current interpreter; a native .exe (PyInstaller build) runs directly.
    """
    if IS_WINDOWS and app_path.suffix.lower() != ".exe":
        return [sys.executable, str(app_path), "--no-browser"]
    return [str(app_path), "--no-browser"] if IS_WINDOWS else [str(app_path)]


class SmokeService:
    """Child process wrapper that parses the banner and cleans up on stop."""

    def __init__(self, command, cwd, env, label="packed-app"):
        self.command = list(command)
        self.cwd = str(cwd)
        self.env = env
        self.label = label
        self.proc = None
        self.stdout_lines = []
        self.stderr_lines = []
        self._lock = threading.Lock()
        self._threads = []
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

    def _failure_text(self, message):
        return (
            f"{self.label}: {message}\n"
            f"--- stdout ---\n{self.stdout[-2500:]}\n"
            f"--- stderr ---\n{self.stderr[-2500:]}"
        )

    def start(self, timeout=30.0):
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
                        raise RuntimeError(
                            self._failure_text(
                                f"banner URL has no explicit port: {url!r}"
                            )
                        )
                    self.port = parts.port
                    break
            if self.port is None:
                time.sleep(0.1)
                raise RuntimeError(
                    self._failure_text(
                        "did not print 'Listening on http://<host>:<port>' "
                        f"on stdout within {timeout:.1f}s"
                    )
                )
        except Exception:
            self.stop()
            raise
        return self

    def stop(self, timeout=5.0):
        proc = self.proc
        if proc is not None and proc.poll() is None:
            if IS_WINDOWS:
                # PyInstaller onefile 启动器会再派生一个子进程；只 terminate 父进程
                # 会留下仍占用端口/数据目录的子进程，这里按进程树整体结束。
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        capture_output=True,
                        timeout=timeout,
                    )
                except Exception:
                    pass
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
            else:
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


def wait_healthz(service, base_url, timeout=15.0):
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        if service.proc is not None and service.proc.poll() is not None:
            raise RuntimeError(
                service._failure_text(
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
        except Exception as exc:  # noqa: BLE001 - retry connection errors
            last_error = repr(exc)
        time.sleep(0.05)
    raise RuntimeError(
        service._failure_text(
            f"/healthz not ready within {timeout:.1f}s: {last_error}"
        )
    )


class NoRedirect(urllib.request.HTTPRedirectHandler):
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
            raise RuntimeError(
                f"non-JSON response from {self.url} (HTTP {self.status}): "
                f"{self.body[:400]!r}"
            ) from exc

    def header(self, name):
        return self.headers.get(name) if self.headers is not None else None

    def headers_all(self, name):
        if self.headers is None:
            return []
        return self.headers.get_all(name) or []


class HttpClient:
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
        url = path if path.startswith(("http://", "https://")) else self.base_url + path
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


class ResourceParser(HTMLParser):
    """Collect same-origin script/stylesheet/icon/image references."""

    LINK_RELS = {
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
        self.refs = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr_map = {(k or "").lower(): (v or "") for k, v in attrs}
        if tag == "script":
            if attr_map.get("src"):
                self.refs.append(attr_map["src"])
        elif tag == "link":
            rels = set((attr_map.get("rel") or "").lower().split())
            if attr_map.get("href") and any(rel in self.LINK_RELS for rel in rels):
                self.refs.append(attr_map["href"])
        elif tag in ("img", "source"):
            if attr_map.get("src"):
                self.refs.append(attr_map["src"])

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)


def expect_status(resp, expected, context):
    allowed = expected if isinstance(expected, (tuple, list, set)) else (expected,)
    allowed = tuple(allowed)
    if resp.status not in allowed:
        raise RuntimeError(
            f"{context}: expected HTTP {allowed}, got {resp.status}; "
            f"body={resp.text()[:500]!r}"
        )
    return resp


def expect(condition, message):
    if not condition:
        raise RuntimeError(message)


def iter_keys(value):
    if isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from iter_keys(child)
    elif isinstance(value, list):
        for child in value:
            yield from iter_keys(child)


def expect_no_leak(data, context):
    """In-progress exam payloads must never expose answers or correctness."""
    keys = {str(k).lower() for k in iter_keys(data)}
    forbidden = {
        "answer_keys", "is_correct", "last_correct", "last_selected",
        "last_attempt", "correct_count", "wrong_count", "unanswered_count",
    }
    bad = sorted(keys & forbidden)
    expect(not bad, f"{context}: leaks forbidden fields {bad}")
    raw = json.dumps(data, ensure_ascii=False)
    for needle in ('"answer_keys"', '"is_correct"', '"last_attempt"'):
        expect(needle not in raw, f"{context}: leaks {needle}")


def start_service(app_path, tmp_dir, data_dir, timeout):
    env = os.environ.copy()
    for key in (
        "SZ_QUIZ_PASSCODE",
        "SZ_QUIZ_COOKIE_SECURE",
        "SZ_QUIZ_SESSION_DAYS",
        "SZ_QUIZ_DATA_DIR",
        "SZ_QUIZ_HOST",
        "SZ_QUIZ_PORT",
        "SZ_QUIZ_OPEN_BROWSER",
    ):
        env.pop(key, None)
    env["SZ_QUIZ_LOGIN_DELAY"] = "0"
    env["SZ_QUIZ_CONFIG"] = os.path.join(tmp_dir, "no-such-config.json")

    service = SmokeService(
        app_command(app_path)
        + [
            "--host",
            "127.0.0.1",
            "--port",
            "0",
            "--data-dir",
            str(data_dir),
        ],
        cwd=tmp_dir,  # the zipapp must not depend on the repo as cwd
        env=env,
        label="packed-app",
    )
    try:
        service.start(timeout=timeout)
        service.base_url = f"http://127.0.0.1:{service.port}"
        wait_healthz(service, service.base_url, timeout=min(timeout, 15.0))
    except Exception:
        service.stop()
        raise
    return service


def get_json(client, path, context):
    resp = client.request("GET", path)
    expect_status(resp, 200, context)
    return resp.json()


def run_smoke(app_path, args):
    tmp_dir = tempfile.mkdtemp(prefix="szquiz-packed-smoke-")
    data_dir = os.path.join(tmp_dir, "data")
    service = None
    started = time.monotonic()
    checks = 0

    def passed(name):
        nonlocal checks
        checks += 1
        print(f"PASS {name}")

    try:
        service = start_service(app_path, tmp_dir, data_dir, args.startup_timeout)
        passed(f"service started and /healthz ready at {service.base_url}")

        anon = HttpClient(service.base_url, use_cookie=False)
        resp = anon.request("GET", "/")
        expect_status(resp, 302, "anonymous GET /")
        location = resp.header("Location") or ""
        parts = urllib.parse.urlsplit(location)
        expect(
            parts.path == "/login" and "next=" in parts.query,
            f"anonymous GET /: expected redirect to /login?next=..., "
            f"got Location={location!r}",
        )
        resp = anon.request("GET", "/api/bootstrap")
        expect_status(resp, 401, "anonymous GET /api/bootstrap")
        passed("unauthenticated / -> 302 /login?next=... (API -> 401)")

        jar = http.cookiejar.CookieJar()
        client = HttpClient(service.base_url, jar=jar)
        resp = client.request(
            "POST", "/api/login", json_body={"passcode": DEFAULT_PASSCODE}
        )
        expect_status(resp, 200, "POST /api/login")
        expect(
            resp.json().get("ok") is True,
            f"POST /api/login: unexpected body={resp.text()!r}",
        )
        set_cookies = resp.headers_all("Set-Cookie")
        expect(
            any(c.lower().startswith("sz_session=") for c in set_cookies),
            f"POST /api/login: missing sz_session Set-Cookie: {set_cookies!r}",
        )
        passed("login with default passcode -> 200 + sz_session cookie")

        boot = get_json(client, "/api/bootstrap", "GET /api/bootstrap")
        bank = boot.get("bank") or {}
        expect(bank.get("total") == 764, f"bootstrap bank.total={bank.get('total')!r}")
        expect(bank.get("single") == 445, f"bootstrap bank.single={bank.get('single')!r}")
        expect(bank.get("multi") == 319, f"bootstrap bank.multi={bank.get('multi')!r}")
        expect(boot.get("wrong_count") == 0, f"bootstrap wrong_count={boot.get('wrong_count')!r}")
        zero_counts = {
            "exam": 0, "practice": 0, "mastered": 0, "active": 0, "all": 0, "both": 0,
        }
        expect(
            boot.get("wrong_counts") == zero_counts,
            f"bootstrap wrong_counts={boot.get('wrong_counts')!r}",
        )
        expect(boot.get("active_exam") is None, f"bootstrap active_exam={boot.get('active_exam')!r}")
        wb0 = get_json(client, "/api/wrong-book", "GET /api/wrong-book initial")
        expect(
            wb0 == {
                "count": 0,
                "counts": zero_counts,
                "items": [],
                "categories": {"exam": [], "practice": [], "mastered": []},
            },
            f"initial wrong-book shape mismatch: {wb0!r}",
        )
        passed("bootstrap: total=764, single=445, multi=319, wrong_counts/active_exam present")

        catalog = get_json(client, "/api/catalog", "GET /api/catalog")
        items = catalog.get("items") or []
        expect(len(items) == 764, f"catalog item count={len(items)} (expected 764)")
        expect(
            items and items[0].get("id") == T1_ID,
            f"catalog first item id={items[0].get('id') if items else None!r} (expected {T1_ID})",
        )
        orders = [item.get("global_order") for item in items]
        expect(
            orders == list(range(764)),
            "catalog items are not sorted ascending by global_order 0..763",
        )
        passed("catalog: 764 items sorted by global_order, first=T1")

        resp = client.request("GET", "/")
        expect_status(resp, 200, "GET / with session cookie")
        content_type = (resp.header("Content-Type") or "").lower()
        expect("text/html" in content_type, f"GET / Content-Type={content_type!r}")
        index_html = resp.text()
        passed("GET / with cookie -> 200 text/html")

        parser = ResourceParser()
        parser.feed(index_html)
        parser.close()
        refs = []
        for ref in parser.refs:
            ref = ref.strip()
            if not ref or ref.startswith(("#", "data:")):
                continue
            expect(
                not ref.lower().startswith(("http://", "https://", "//")),
                f"index.html references external resource: {ref!r}",
            )
            resolved = urllib.parse.urljoin("/", ref)
            split = urllib.parse.urlsplit(resolved)
            path = split.path or "/"
            if path not in refs:
                refs.append(path)
        expect(refs, "index.html references no static resources")
        for path in refs:
            resp = client.request("GET", path)
            expect_status(resp, 200, f"GET static resource {path}")
            expect(resp.body, f"static resource {path} is empty")
        passed(f"static resources from index.html -> 200 ({', '.join(refs)})")

        # New page routes are protected and return the SPA shell.
        for page in ("/exam", "/exam/take", "/exam/result/e_0123456789ab"):
            resp = client.request("GET", page)
            expect_status(resp, 200, f"GET {page} with cookie")
            expect("text/html" in (resp.header("Content-Type") or "").lower(), page)
        expect_status(
            client.request("GET", "/exam/result/bad"), 404, "GET /exam/result/bad"
        )
        passed("exam pages /exam /exam/take /exam/result/<id> -> 200; bad id -> 404")

        # ---- wrong-book 2.0 flow on T1 (answer A) ----
        resp = client.request(
            "POST",
            "/api/answers",
            json_body={
                "qid": T1_ID,
                "mode": "sequential",
                "selected": ["B"],
                "attempt_id": str(uuid.uuid4()),
            },
        )
        expect_status(resp, 200, "POST /api/answers T1 wrong B")
        result = resp.json()
        expect(result.get("is_correct") is False, f"T1 wrong result={result!r}")
        expect(result.get("wrong_book") is True, f"T1 wrong result={result!r}")
        expect(result.get("attempts") == 1, f"T1 wrong result={result!r}")
        expect(result.get("answer_keys") == ["A"], f"T1 wrong result={result!r}")
        expect(
            result.get("wrong_state", {}).get("in_practice_wrong") is True,
            f"T1 wrong_state={result.get('wrong_state')!r}",
        )
        wrong_book = get_json(client, "/api/wrong-book", "GET /api/wrong-book after wrong")
        wb_ids = {item.get("id") for item in wrong_book.get("items", [])}
        expect(T1_ID in wb_ids, f"T1 missing from wrong-book after wrong: {wrong_book!r}")
        expect(
            wrong_book.get("counts") == {
                "exam": 0, "practice": 1, "mastered": 0, "active": 1, "all": 1, "both": 0,
            },
            f"wrong-book counts after practice wrong={wrong_book.get('counts')!r}",
        )
        expect(
            T1_ID in {item.get("id") for item in wrong_book["categories"]["practice"]},
            f"T1 missing from categories.practice: {wrong_book!r}",
        )
        passed("T1 wrong -> practice wrong category, counts={practice:1, active:1}")

        # Sequential correct keeps the item active (old behaviour is retired).
        resp = client.request(
            "POST",
            "/api/answers",
            json_body={
                "qid": T1_ID,
                "mode": "sequential",
                "selected": ["A"],
                "attempt_id": str(uuid.uuid4()),
            },
        )
        expect_status(resp, 200, "POST /api/answers T1 correct A")
        result = resp.json()
        expect(result.get("is_correct") is True, f"T1 correct result={result!r}")
        expect(
            result.get("wrong_book") is True,
            f"T1 sequential correct must stay active: {result!r}",
        )
        expect(result.get("attempts") == 2, f"T1 correct result={result!r}")
        expect(
            result.get("wrong_state", {}).get("correct_streak") == 0,
            f"sequential correct must not advance streak: {result.get('wrong_state')!r}",
        )
        wrong_book = get_json(client, "/api/wrong-book", "GET /api/wrong-book after correct")
        expect(
            T1_ID in {item.get("id") for item in wrong_book.get("items", [])},
            f"T1 left wrong-book after sequential correct: {wrong_book!r}",
        )
        passed("T1 sequential correct -> stays active, correct_streak=0")

        # Redo queue + round_id: same-round repeats don't count; 3 rounds master it.
        q = client.request(
            "POST", "/api/wrong-book/redo-queue", json_body={"scope": "all", "limit": 20}
        )
        expect_status(q, 200, "POST /api/wrong-book/redo-queue")
        q1 = q.json()
        expect(
            bool(ROUND_ID_RE.match(q1.get("round_id") or "")),
            f"redo-queue round_id={q1.get('round_id')!r}",
        )
        expect(q1.get("queue") == [T1_ID], f"redo-queue queue={q1.get('queue')!r}")
        round1 = q1["round_id"]
        resp = client.request(
            "POST",
            "/api/answers",
            json_body={
                "qid": T1_ID, "mode": "review", "selected": ["A"],
                "attempt_id": str(uuid.uuid4()), "round_id": round1,
            },
        )
        expect_status(resp, 200, "review correct in round1")
        res = resp.json()
        expect(res.get("wrong_state", {}).get("round_first") is True, f"round1 first={res!r}")
        expect(res.get("wrong_state", {}).get("correct_streak") == 1, f"round1 streak={res!r}")
        expect(res.get("wrong_book") is True, f"round1 wrong_book={res!r}")
        # "再做一次" in the same round does not advance the streak.
        resp = client.request(
            "POST",
            "/api/answers",
            json_body={
                "qid": T1_ID, "mode": "review", "selected": ["A"],
                "attempt_id": str(uuid.uuid4()), "round_id": round1,
            },
        )
        expect_status(resp, 200, "repeat review in round1")
        res = resp.json()
        expect(res.get("wrong_state", {}).get("round_first") is False, f"repeat first={res!r}")
        expect(res.get("wrong_state", {}).get("streak_counted") is False, f"repeat={res!r}")
        expect(
            res.get("wrong_state", {}).get("correct_streak") == 1,
            f"same-round repeat changed streak: {res!r}",
        )
        for expected_streak in (2, 3):
            q = client.request(
                "POST", "/api/wrong-book/redo-queue",
                json_body={"scope": "all", "limit": 20},
            )
            expect_status(q, 200, "POST /api/wrong-book/redo-queue new round")
            round_id = q.json()["round_id"]
            expect(
                bool(ROUND_ID_RE.match(round_id or "")),
                f"new round id={round_id!r}",
            )
            resp = client.request(
                "POST",
                "/api/answers",
                json_body={
                    "qid": T1_ID, "mode": "review", "selected": ["A"],
                    "attempt_id": str(uuid.uuid4()), "round_id": round_id,
                },
            )
            expect_status(resp, 200, "review correct in new round")
            res = resp.json()
            ws = res.get("wrong_state") or {}
            expect(ws.get("correct_streak") == expected_streak,
                   f"streak={ws.get('correct_streak')!r} expected {expected_streak}")
            expect(ws.get("auto_mastered_now") is (expected_streak == 3),
                   f"auto_mastered_now={ws.get('auto_mastered_now')!r}")
            expect(res.get("wrong_book") is (expected_streak < 3),
                   f"wrong_book={res.get('wrong_book')!r} at streak {expected_streak}")
        expect(ws.get("status") == "mastered", f"status={ws.get('status')!r}")
        expect(ws.get("mastered_by") == "auto", f"mastered_by={ws.get('mastered_by')!r}")
        wrong_book = get_json(client, "/api/wrong-book", "GET /api/wrong-book after mastery")
        expect(wrong_book.get("count") == 0, f"wrong-book count={wrong_book.get('count')!r}")
        expect(
            wrong_book.get("counts") == {
                "exam": 0, "practice": 0, "mastered": 1, "active": 0, "all": 1, "both": 0,
            },
            f"wrong-book counts after mastery={wrong_book.get('counts')!r}",
        )
        expect(
            [it.get("id") for it in wrong_book["categories"]["mastered"]] == [T1_ID],
            f"mastered category={wrong_book['categories']['mastered']!r}",
        )
        q = client.request(
            "POST", "/api/wrong-book/redo-queue", json_body={"scope": "all", "limit": 20}
        )
        expect(q.json().get("round_id") is None, f"mastered item still queued: {q.text()!r}")
        passed("T1 auto-mastered after 3 cross-round review-corrects (same-round repeat ignored)")

        # ---- mock exam flow ----
        resp = client.request(
            "POST",
            "/api/exams",
            json_body={
                "chapters": ["ch1"],
                "duration_minutes": 10,
                "question_count": 5,
                "single_ratio": 60,
                "multi_ratio": 40,
            },
        )
        expect_status(resp, 201, "POST /api/exams")
        exam = resp.json()
        expect(bool(EXAM_ID_RE.match(exam.get("id") or "")), f"exam id={exam.get('id')!r}")
        expect(exam.get("status") == "in_progress", f"exam status={exam.get('status')!r}")
        cfg = exam.get("config") or {}
        expect(cfg.get("chapters") == ["ch1"], f"exam config.chapters={cfg.get('chapters')!r}")
        expect(cfg.get("single_count") == 3, f"exam single_count={cfg.get('single_count')!r}")
        expect(cfg.get("multi_count") == 2, f"exam multi_count={cfg.get('multi_count')!r}")
        questions = exam.get("questions") or []
        expect(len(questions) == 5, f"exam questions={len(questions)}")
        expect(len({q.get("id") for q in questions}) == 5, "exam questions not unique")
        expect(sum(1 for q in questions if q.get("type") == "single") == 3, "exam single count")
        expect(sum(1 for q in questions if q.get("type") == "multi") == 2, "exam multi count")
        expect(all(q.get("selected") == [] for q in questions), "fresh exam selection not empty")
        expect_no_leak(exam, "POST /api/exams")

        active = get_json(client, "/api/exams/active", "GET /api/exams/active")
        expect((active.get("exam") or {}).get("id") == exam["id"], f"active={active!r}")
        expect_no_leak(active, "GET /api/exams/active")
        boot = get_json(client, "/api/bootstrap", "GET /api/bootstrap during exam")
        expect(
            (boot.get("active_exam") or {}).get("id") == exam["id"],
            f"bootstrap.active_exam={boot.get('active_exam')!r}",
        )
        expect(boot["active_exam"].get("expired") is False, "active_exam expired flag")

        first_qid = questions[0]["id"]
        resp = client.request(
            "PUT",
            f"/api/exams/{exam['id']}/answers",
            json_body={"qid": first_qid, "selected": ["A"]},
        )
        expect_status(resp, 200, "PUT exam answer")
        saved = resp.json()
        expect(saved.get("selected") == ["A"], f"saved answer={saved!r}")
        expect(saved.get("answered_count") == 1, f"saved answer={saved!r}")
        for forbidden in ("is_correct", "answer_keys", "result"):
            expect(forbidden not in saved, f"save answer response leaks {forbidden}: {saved!r}")
        in_progress = get_json(client, f"/api/exams/{exam['id']}", "GET in-progress exam")
        expect_no_leak(in_progress, "GET in-progress exam")
        expect(in_progress["questions"][0].get("selected") == ["A"], "saved selection lost")
        passed("exam created (201), active DTO/answers leak nothing, answer saved")

        resp = client.request(
            "POST", f"/api/exams/{exam['id']}/submit", json_body={}
        )
        expect_status(resp, 200, "POST exam submit")
        submitted = resp.json()
        expect(submitted.get("status") == "submitted", f"status={submitted.get('status')!r}")
        submit_reason = submitted.get("submit_reason")
        expect(submit_reason in ("manual", "timeout"), f"submit_reason={submit_reason!r}")
        correct = submitted.get("correct_count")
        wrong = submitted.get("wrong_count")
        unanswered = submitted.get("unanswered_count")
        answered = submitted.get("answered_count")
        expect(answered == 1, f"answered_count={answered!r}")
        expect(unanswered == 4, f"unanswered_count={unanswered!r}")
        expect(correct + wrong == 5, f"correct+wrong={correct}+{wrong}")
        expect(wrong == 5 - correct, f"wrong_count={wrong!r} with correct={correct!r}")
        expected_score = round(correct * 100.0 / 5, 2)
        expect(
            abs((submitted.get("score") or 0) - expected_score) < 1e-9,
            f"score={submitted.get('score')!r} expected={expected_score!r}",
        )
        expect(
            submitted.get("score_display") == "%.2f" % expected_score,
            f"score_display={submitted.get('score_display')!r}",
        )
        result_obj = submitted.get("result") or {}
        expect(result_obj.get("correct_count") == correct, f"result={result_obj!r}")
        expect(result_obj.get("wrong_count") == wrong, f"result={result_obj!r}")
        expect(result_obj.get("unanswered_count") == unanswered, f"result={result_obj!r}")
        qitems = submitted.get("questions") or []
        expect(len(qitems) == 5, f"submitted questions={len(qitems)}")
        expect(
            all(isinstance(q.get("answer_keys"), list) and q.get("result") in
                ("correct", "wrong", "unanswered") for q in qitems),
            "submitted questions missing answer_keys/result",
        )
        expect(
            sum(1 for q in qitems if q.get("result") == "unanswered") == 4,
            "expected 4 unanswered questions",
        )
        detail = get_json(client, f"/api/exams/{exam['id']}", "GET submitted exam")
        a, b = dict(detail), dict(submitted)
        a.pop("server_time", None)
        b.pop("server_time", None)
        expect(a == b, "GET /api/exams/{id} differs from submit response")
        hist = get_json(client, "/api/exams?limit=5", "GET /api/exams")
        expect(
            hist.get("items") and hist["items"][0].get("id") == exam["id"],
            f"history missing submitted exam: {hist!r}",
        )
        expect(
            hist["items"][0].get("score") == submitted.get("score"),
            f"history score={hist['items'][0].get('score')!r}",
        )
        passed(f"exam submitted: score={submitted.get('score_display')} "
               f"correct={correct} wrong={wrong} unanswered={unanswered}")

        wb = get_json(client, "/api/wrong-book", "GET /api/wrong-book after exam")
        counts = wb.get("counts") or {}
        expect(counts.get("mastered") == 1, f"counts={counts!r} (T1 mastered lost)")
        expect(counts.get("practice") == 0, f"counts={counts!r}")
        expect(counts.get("exam", 0) >= 4, f"counts={counts!r} (exam wrong missing)")
        expect(counts.get("active") == counts.get("exam"), f"counts={counts!r}")
        expect(counts.get("all") == counts.get("active", 0) + 1, f"counts={counts!r}")
        exam_items = wb["categories"]["exam"]
        expect(len(exam_items) == counts.get("exam"), "categories.exam length mismatch")
        expect(
            any(it.get("selected") == [] for it in exam_items),
            "unanswered exam wrong item not recorded with selected=[]",
        )
        expect(
            all(it.get("in_exam_wrong") is True for it in exam_items),
            "exam wrong item missing in_exam_wrong",
        )
        expect(
            [it.get("id") for it in wb["categories"]["mastered"]] == [T1_ID],
            "mastered category changed by exam",
        )
        boot = get_json(client, "/api/bootstrap", "GET /api/bootstrap after exam")
        expect(boot.get("wrong_count") == counts.get("active"), "bootstrap wrong_count mismatch")
        expect(boot.get("wrong_counts") == counts, "bootstrap wrong_counts mismatch")
        catalog = get_json(client, "/api/catalog", "GET /api/catalog after exam")
        cat_by_id = {it["id"]: it for it in catalog["items"]}
        expect(cat_by_id[T1_ID].get("in_wrong_book") is False, "mastered T1 in_wrong_book")
        expect(
            cat_by_id[exam_items[0]["id"]].get("in_wrong_book") is True,
            "exam wrong item not marked in catalog",
        )
        passed("exam wrong items (incl. unanswered) in exam category; T1 still mastered")

        # Second in-progress exam survives the restart together with saved answer.
        resp = client.request(
            "POST",
            "/api/exams",
            json_body={
                "chapters": ["ch1"],
                "duration_minutes": 10,
                "question_count": 2,
                "single_ratio": 50,
                "multi_ratio": 50,
            },
        )
        expect_status(resp, 201, "POST /api/exams second")
        exam2 = resp.json()
        q2_first = exam2["questions"][0]["id"]
        resp = client.request(
            "PUT",
            f"/api/exams/{exam2['id']}/answers",
            json_body={"qid": q2_first, "selected": ["A"]},
        )
        expect_status(resp, 200, "PUT second exam answer")
        active2_before = get_json(client, "/api/exams/active", "GET active before restart")["exam"]
        expect(active2_before["id"] == exam2["id"], "second exam not active")

        resp = client.request(
            "PUT",
            "/api/progress",
            json_body={"qid": T1_ID, "mode": "sequential"},
        )
        expect_status(resp, 200, "PUT /api/progress")

        boot_before = get_json(client, "/api/bootstrap", "GET /api/bootstrap before restart")
        catalog_before = get_json(client, "/api/catalog", "GET /api/catalog before restart")
        wrong_book_before = get_json(
            client, "/api/wrong-book", "GET /api/wrong-book before restart"
        )
        question_before = get_json(
            client, f"/api/questions/{T1_ID}", f"GET /api/questions/{T1_ID} before restart"
        )
        exam_before = get_json(
            client, f"/api/exams/{exam['id']}", "GET exam before restart"
        )
        history_before = get_json(client, "/api/exams?limit=5", "GET history before restart")

        service.stop()
        service = None
        service = start_service(app_path, tmp_dir, data_dir, args.startup_timeout)
        client = HttpClient(service.base_url, jar=jar)

        boot_after = get_json(
            client, "/api/bootstrap", "GET /api/bootstrap after restart (old cookie)"
        )
        for key in ("bank", "progress", "wrong_count", "wrong_counts", "attempt_total"):
            expect(
                boot_after.get(key) == boot_before.get(key),
                f"bootstrap.{key} changed across restart: "
                f"before={boot_before.get(key)!r} after={boot_after.get(key)!r}",
            )
        expect(
            (boot_after.get("progress") or {}).get("last_qid") == T1_ID,
            f"progress not persisted across restart: {boot_after.get('progress')!r}",
        )
        expect(
            (boot_after.get("active_exam") or {}).get("id") == exam2["id"],
            f"active_exam not persisted: {boot_after.get('active_exam')!r}",
        )
        catalog_after = get_json(client, "/api/catalog", "GET /api/catalog after restart")
        expect(
            catalog_after == catalog_before,
            "catalog state changed across restart",
        )
        wrong_book_after = get_json(
            client, "/api/wrong-book", "GET /api/wrong-book after restart"
        )
        expect(
            wrong_book_after == wrong_book_before,
            "wrong-book state changed across restart",
        )
        question_after = get_json(
            client, f"/api/questions/{T1_ID}", f"GET /api/questions/{T1_ID} after restart"
        )
        expect(
            question_after == question_before,
            "question stats/last_attempt changed across restart",
        )
        exam_after = get_json(client, f"/api/exams/{exam['id']}", "GET exam after restart")
        ea, eb = dict(exam_after), dict(exam_before)
        ea.pop("server_time", None)
        eb.pop("server_time", None)
        expect(ea == eb, "submitted exam changed across restart")
        history_after = get_json(client, "/api/exams?limit=5", "GET history after restart")
        expect(history_after == history_before, "exam history changed across restart")
        active2_after = get_json(client, "/api/exams/active", "GET active after restart")["exam"]
        expect(active2_after is not None, "in-progress exam lost across restart")
        expect(active2_after["id"] == exam2["id"], "active exam id changed across restart")
        expect(active2_after["answered_count"] == 1, "saved exam answer count lost")
        expect(active2_after["questions"][0]["selected"] == ["A"], "saved exam answer lost")
        expect(
            active2_after["remaining_seconds"] <= active2_before["remaining_seconds"],
            "remaining_seconds increased across restart",
        )
        expect_no_leak(active2_after, "active exam after restart")
        passed(
            "restart .app with same data dir: old cookie, progress, exams, "
            "history and wrong-book 2.0 state preserved"
        )

        elapsed = time.monotonic() - started
        print(
            f"PASS packed app smoke: {app_path} "
            f"({checks} checks, {elapsed:.2f}s)"
        )
        return 0
    except Exception as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        if service is not None:
            out = service.stdout[-2000:]
            err = service.stderr[-2000:]
            if out.strip():
                print(f"--- service stdout ---\n{out}", file=sys.stderr)
            if err.strip():
                print(f"--- service stderr ---\n{err}", file=sys.stderr)
        return 1
    finally:
        if service is not None:
            service.stop()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Black-box smoke test for the packed sizheng-quiz.app zipapp."
    )
    parser.add_argument(
        "--app",
        default=DEFAULT_APP,
        help=f"path to the packed executable (default: {DEFAULT_APP})",
    )
    parser.add_argument(
        "--startup-timeout",
        type=float,
        default=30.0,
        help="seconds to wait for banner and /healthz (default: 30)",
    )
    args = parser.parse_args(argv)

    app_path = Path(os.path.expanduser(args.app))
    if not app_path.is_file():
        print(f"FAIL: packed app not found: {app_path}", file=sys.stderr)
        return 1
    if not IS_WINDOWS and not os.access(app_path, os.X_OK):
        print(
            f"FAIL: packed app is not executable: {app_path} "
            "(expected mode 755)",
            file=sys.stderr,
        )
        return 1
    return run_smoke(app_path, args)


if __name__ == "__main__":
    raise SystemExit(main())
