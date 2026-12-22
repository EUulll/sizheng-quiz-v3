"""HTTP request handler, routing, security checks, and JSON/static responses."""

from __future__ import annotations

import http.cookies
import importlib.resources
import json
import re
import secrets
import sys
import time
import traceback
import urllib.parse
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from app import auth, db, exams, quiz, wrongbook
from app.errors import ApiError

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
)
MAX_BODY_BYTES = 8192

JSON_CONTENT_TYPE = "application/json; charset=utf-8"
HTML_CONTENT_TYPE = "text/html; charset=utf-8"
TEXT_CONTENT_TYPE = "text/plain; charset=utf-8"

# Exact static asset whitelist: name -> (Content-Type, visibility).
ASSET_FILES = {
    "login.css": ("text/css; charset=utf-8", "public"),
    "login.js": ("text/javascript; charset=utf-8", "public"),
    "app.css": ("text/css; charset=utf-8", "public"),
    "favicon.svg": ("image/svg+xml", "public"),
    "favicon.ico": ("image/x-icon", "public"),
    "app.js": ("text/javascript; charset=utf-8", "protected"),
}

PROTECTED_PAGES = ("/", "/wrong", "/wrong/redo", "/exam", "/exam/take")
EXAM_RESULT_PREFIX = "/exam/result/"
EXAM_ID_RE = re.compile(r"^e_[0-9a-f]{12}$")


def _bank_from_query(handler) -> str:
    """Read the ``bank`` query parameter; unknown values fall back to default."""
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
    raw = query.get("bank", [None])[0]
    if raw is None:
        return db.DEFAULT_BANK
    if not db.is_valid_bank(raw):
        raise ApiError(400, "invalid_bank", "未知题库：%s" % raw)
    return raw


def _bank_from_body(data: dict) -> str:
    raw = data.get("bank")
    if raw is None:
        return db.DEFAULT_BANK
    if not db.is_valid_bank(raw):
        raise ApiError(400, "invalid_bank", "未知题库：%s" % raw)
    return raw


@dataclass(frozen=True)
class AppConfig:
    data_dir: Path
    db_path: Path
    session_seconds: int = 7 * 86400
    cookie_secure: bool = False
    login_delay_disabled: bool = False


class QuizHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, server_address, handler_cls=None, *, config: AppConfig):
        self.config = config
        super().__init__(server_address, handler_cls or QuizRequestHandler)


def _extract_cookie(header_value: str, name: str) -> str | None:
    if not header_value:
        return None
    jar = http.cookies.SimpleCookie()
    try:
        jar.load(header_value)
        morsel = jar.get(name)
        if morsel is not None:
            return morsel.value or None
    except http.cookies.CookieError:
        pass
    for part in header_value.split(";"):
        key, sep, value = part.strip().partition("=")
        if sep and key.strip() == name:
            value = value.strip().strip('"')
            return value or None
    return None


class QuizRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "sizheng-quiz"
    sys_version = ""
    timeout = 30

    # ---- logging (no cookies/headers/body/query strings) -----------------
    def version_string(self):
        return "sizheng-quiz"

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        return

    def log_error(self, format, *args):  # noqa: A002
        return

    def log_request(self, code="-", size="-"):
        try:
            raw_path = getattr(self, "path", "") or ""
            path = urllib.parse.urlsplit(raw_path).path or "-"
            elapsed_ms = (time.monotonic() - getattr(self, "_t0", time.monotonic())) * 1000.0
            status = int(code) if str(code).isdigit() else code
            sys.stderr.write(
                "%s %s %s %s %.1fms\n"
                % (time.strftime("%Y-%m-%dT%H:%M:%S"), getattr(self, "command", "-"), path, status, elapsed_ms)
            )
            sys.stderr.flush()
        except Exception:
            pass

    # ---- entry points for every method -----------------------------------
    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def do_PUT(self):
        self._handle()

    def do_DELETE(self):
        self._handle()

    def do_PATCH(self):
        self._handle()

    def do_HEAD(self):
        self._handle()

    def do_OPTIONS(self):
        self._handle()

    # ---- request lifecycle -------------------------------------------------
    def _handle(self):
        self._t0 = time.monotonic()
        self._pending_cookies = []
        self._body = b""
        self._conn = None
        self._session_token_seen = False
        try:
            self._read_body()
            self._route()
        except ApiError as exc:
            self._send_error(exc)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            traceback.print_exc(file=sys.stderr)
            try:
                self._send_error(ApiError(500, "internal", "服务器内部错误"))
            except Exception:
                self.close_connection = True
        finally:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    @property
    def _config(self) -> AppConfig:
        return self.server.config

    def _db(self):
        if self._conn is None:
            self._conn = db.connect(self._config.db_path)
        return self._conn

    def _read_body(self):
        method = self.command
        transfer_encoding = self.headers.get("Transfer-Encoding")
        content_length = self.headers.get("Content-Length")
        if method not in ("POST", "PUT"):
            if transfer_encoding or content_length:
                # We do not consume GET/other bodies; avoid keep-alive desync.
                self.close_connection = True
            return
        if transfer_encoding:
            self.close_connection = True
            raise ApiError(400, "bad_request", "不支持的传输编码")
        if content_length is None:
            return
        try:
            length = int(content_length)
        except (TypeError, ValueError):
            self.close_connection = True
            raise ApiError(400, "bad_request", "非法的 Content-Length")
        if length < 0:
            self.close_connection = True
            raise ApiError(400, "bad_request", "非法的 Content-Length")
        if length > MAX_BODY_BYTES:
            # Drain small-ish oversized bodies so closing the socket does not
            # turn the 413 response into a TCP reset for the client.
            if length <= 65536:
                try:
                    self.rfile.read(length)
                except Exception:
                    pass
            self.close_connection = True
            raise ApiError(413, "payload_too_large", "请求体不能超过 8KB")
        if length:
            self._body = self.rfile.read(length)

    # ---- routing -----------------------------------------------------------
    def _route(self):
        method = self.command
        path = urllib.parse.urlsplit(self.path).path

        if path == "/healthz":
            if method != "GET":
                raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "GET"})
            return self._send_json(200, {"ok": True})

        if path == "/api/login":
            if method != "POST":
                raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "POST"})
            return self._handle_login()

        if path == "/login":
            if method != "GET":
                raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "GET"})
            now = int(time.time())
            if self._authenticate(self._db(), now) is not None:
                return self._redirect("/")
            return self._serve_static("login.html", HTML_CONTENT_TYPE)

        if path in PROTECTED_PAGES:
            if method != "GET":
                raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "GET"})
            now = int(time.time())
            if self._authenticate(self._db(), now) is None:
                return self._redirect("/login?next=" + urllib.parse.quote(path, safe=""))
            return self._serve_static("index.html", HTML_CONTENT_TYPE)

        if path.startswith(EXAM_RESULT_PREFIX):
            if method != "GET":
                raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "GET"})
            exam_id = path[len(EXAM_RESULT_PREFIX):]
            if not EXAM_ID_RE.match(exam_id):
                raise ApiError(404, "not_found", "未找到")
            now = int(time.time())
            if self._authenticate(self._db(), now) is None:
                return self._redirect("/login?next=" + urllib.parse.quote(path, safe=""))
            return self._serve_static("index.html", HTML_CONTENT_TYPE)

        if path == "/favicon.ico":
            if method != "GET":
                raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "GET"})
            return self._serve_asset("favicon.ico")

        for prefix in ("/assets/", "/static/"):
            if path.startswith(prefix):
                if method != "GET":
                    raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "GET"})
                return self._serve_asset(path[len(prefix):])

        if path.startswith("/api/"):
            conn = self._db()
            now = int(time.time())
            session = self._authenticate(conn, now)
            if session is None:
                raise ApiError(401, "unauthorized", "未登录或登录已过期")
            return self._route_protected_api(conn, now, session, method, path)

        raise ApiError(404, "not_found", "未找到")

    def _route_protected_api(self, conn, now, session, method, path):
        if path == "/api/logout":
            if method != "POST":
                raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "POST"})
            return self._handle_logout(conn, now, session)

        if path == "/api/banks":
            if method != "GET":
                raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "GET"})
            return self._send_json(200, {"items": quiz.get_banks(conn), "default": db.DEFAULT_BANK})

        if path == "/api/bootstrap":
            if method != "GET":
                raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "GET"})
            return self._send_json(200, quiz.get_bootstrap(conn, now, bank=_bank_from_query(self)))

        if path == "/api/catalog":
            if method != "GET":
                raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "GET"})
            return self._send_json(200, quiz.get_catalog(conn, now, bank=_bank_from_query(self)))

        if path.startswith("/api/questions/"):
            if method != "GET":
                raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "GET"})
            qid = path[len("/api/questions/"):]
            return self._send_json(200, quiz.get_question_detail(conn, qid, now))

        if path == "/api/answers":
            if method != "POST":
                raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "POST"})
            return self._handle_answers(conn, now)

        if path == "/api/progress":
            if method != "PUT":
                raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "PUT"})
            return self._handle_progress(conn, now)

        if path == "/api/wrong-book":
            if method != "GET":
                raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "GET"})
            return self._send_json(200, quiz.get_wrong_book(conn, now, bank=_bank_from_query(self)))

        if path == "/api/wrong-book/redo-queue":
            if method != "POST":
                raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "POST"})
            return self._handle_redo_queue(conn, now)

        if path == "/api/wrong-book/master":
            if method != "POST":
                raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "POST"})
            return self._handle_wrong_master(conn, now, unmaster=False)

        if path == "/api/wrong-book/unmaster":
            if method != "POST":
                raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "POST"})
            return self._handle_wrong_master(conn, now, unmaster=True)

        if path == "/api/exams":
            if method == "POST":
                return self._handle_create_exam(conn, now)
            if method == "GET":
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                raw_limit = query.get("limit", [None])[0]
                return self._send_json(
                    200, exams.list_exams(conn, raw_limit, now=now, bank=_bank_from_query(self))
                )
            raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "GET, POST"})

        if path == "/api/exams/active":
            if method != "GET":
                raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "GET"})
            return self._send_json(
                200, exams.get_active_exam(conn, now, bank=_bank_from_query(self))
            )

        if path.startswith("/api/exams/"):
            rest = path[len("/api/exams/"):]
            parts = rest.split("/")
            exam_id = parts[0]
            if len(parts) == 1 and exam_id:
                if method != "GET":
                    raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "GET"})
                return self._send_json(200, exams.get_exam(conn, exam_id, now))
            if len(parts) == 2 and exam_id:
                action = parts[1]
                if action == "answers":
                    if method != "PUT":
                        raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "PUT"})
                    return self._handle_exam_answer(conn, now, exam_id)
                if action == "submit":
                    if method != "POST":
                        raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "POST"})
                    return self._handle_exam_submit(conn, now, exam_id)
                if action == "abandon":
                    if method != "POST":
                        raise ApiError(405, "method_not_allowed", "方法不允许", {"Allow": "POST"})
                    return self._handle_exam_abandon(conn, now, exam_id)

        raise ApiError(404, "not_found", "未找到")

    # ---- authentication helpers -------------------------------------------
    def _authenticate(self, conn, now):
        raw_cookie = self.headers.get("Cookie")
        token = _extract_cookie(raw_cookie, auth.COOKIE_NAME)
        if not token:
            return None
        self._session_token_seen = True
        token_hash = auth.hash_token(token)
        row = auth.lookup_session(conn, token_hash, now)
        if row is None:
            return None
        config = self._config
        if now - int(row["last_seen_at"]) >= auth.SLIDING_RENEW_SECONDS:
            new_expires = now + config.session_seconds
            auth.renew_session(conn, token_hash, now, new_expires)
            self._pending_cookies.append(
                auth.build_session_cookie(token, config.session_seconds, config.cookie_secure)
            )
        return {"token": token, "token_hash": token_hash, "row": row}

    # ---- write-request validation -----------------------------------------
    def _require_json_content_type(self, allow_missing_empty=False):
        raw = self.headers.get("Content-Type")
        if raw is None:
            if allow_missing_empty and len(self._body) == 0:
                return
            raise ApiError(415, "unsupported_media_type", "Content-Type 必须为 application/json")
        media_type = raw.split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            raise ApiError(415, "unsupported_media_type", "Content-Type 必须为 application/json")

    def _check_cross_origin(self):
        origin = self.headers.get("Origin")
        if origin is not None:
            host = self.headers.get("Host") or ""
            if not self._same_origin(origin, host):
                raise ApiError(403, "forbidden", "跨源请求被拒绝")
        sec_fetch_site = self.headers.get("Sec-Fetch-Site")
        if sec_fetch_site is not None and sec_fetch_site.strip().lower() == "cross-site":
            raise ApiError(403, "forbidden", "跨源请求被拒绝")

    @staticmethod
    def _same_origin(origin: str, host: str) -> bool:
        if not host:
            return False
        try:
            origin_parts = urllib.parse.urlsplit(origin)
            host_parts = urllib.parse.urlsplit("//" + host)
        except ValueError:
            return False
        if origin_parts.scheme not in ("http", "https") or not origin_parts.hostname:
            return False
        if not host_parts.hostname:
            return False
        try:
            origin_port = origin_parts.port or (443 if origin_parts.scheme == "https" else 80)
            host_port = host_parts.port or (443 if origin_parts.scheme == "https" else 80)
        except ValueError:
            return False
        return origin_parts.hostname.lower() == host_parts.hostname.lower() and origin_port == host_port

    def _parse_json_object(self) -> dict:
        if not self._body:
            raise ApiError(400, "bad_request", "请求体必须是 JSON 对象")
        try:
            text = self._body.decode("utf-8")
            data = json.loads(text)
        except (UnicodeDecodeError, ValueError):
            raise ApiError(400, "bad_request", "请求体不是合法的 JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "bad_request", "请求体必须是 JSON 对象")
        return data

    # ---- endpoint handlers -------------------------------------------------
    def _handle_login(self):
        self._require_json_content_type()
        self._check_cross_origin()
        data = self._parse_json_object()
        passcode = data.get("passcode")
        if not isinstance(passcode, str):
            raise ApiError(400, "bad_request", "passcode 必须为字符串")

        config = self._config
        conn = self._db()
        now = int(time.time())
        ip = self.client_address[0] if self.client_address else ""

        state = auth.failure_state(conn, ip, now)
        if state["ip_count"] >= auth.IP_FAILURE_LIMIT or state["global_count"] >= auth.GLOBAL_FAILURE_LIMIT:
            retry_after = auth.retry_after_seconds(state, now)
            self._sleep_delay(2.0)
            raise ApiError(
                429, "rate_limited", "尝试次数过多，请稍后再试",
                {"Retry-After": str(retry_after)},
            )

        auth_row = auth.load_auth_row(conn)
        if auth_row is None:
            raise ApiError(500, "internal", "服务器内部错误")
        ok = auth.verify_passcode(passcode, auth_row)

        if ok:
            auth.clear_ip_failures(conn, ip)
            auth.cleanup_expired_sessions(conn, now)
            auth.cleanup_old_failures(conn, now)
            token = secrets.token_urlsafe(32)
            token_hash = auth.hash_token(token)
            expires_at = now + config.session_seconds
            user_agent = self.headers.get("User-Agent")
            auth.create_session(
                conn, token_hash, now, expires_at, ip,
                (user_agent or "")[:256] or None,
            )
            db.record_event(conn, "login_ok", ts=now)
            self._pending_cookies.append(
                auth.build_session_cookie(token, config.session_seconds, config.cookie_secure)
            )
            return self._send_json(200, {"ok": True, "expires_at": expires_at})

        auth.record_failure(conn, ip, now)
        db.record_event(conn, "login_fail", ts=now)
        self._sleep_delay(auth.failure_delay_seconds(state["ip_count"] + 1))
        raise ApiError(401, "invalid_passcode", "口令不正确")

    def _handle_logout(self, conn, now, session):
        self._require_json_content_type(allow_missing_empty=True)
        self._check_cross_origin()
        if self._body:
            try:
                parsed = json.loads(self._body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise ApiError(400, "bad_request", "请求体不是合法的 JSON")
            if not isinstance(parsed, dict):
                raise ApiError(400, "bad_request", "请求体必须是 JSON 对象")
        auth.delete_session(conn, session["token_hash"])
        db.record_event(conn, "logout", ts=now)
        self._session_token_seen = False
        self._pending_cookies = [auth.build_clear_cookie(self._config.cookie_secure)]
        return self._send_json(200, {"ok": True})

    def _handle_answers(self, conn, now):
        self._require_json_content_type()
        self._check_cross_origin()
        data = self._parse_json_object()
        result = quiz.submit_answer(
            conn,
            data.get("qid"),
            data.get("mode"),
            data.get("selected"),
            data.get("attempt_id"),
            now=now,
            round_id=data.get("round_id"),
        )
        return self._send_json(200, result)

    def _handle_progress(self, conn, now):
        self._require_json_content_type()
        self._check_cross_origin()
        data = self._parse_json_object()
        result = quiz.update_progress(
            conn, data.get("qid"), data.get("mode"), now=now, bank=_bank_from_body(data)
        )
        return self._send_json(200, result)

    def _handle_create_exam(self, conn, now):
        self._require_json_content_type()
        self._check_cross_origin()
        data = self._parse_json_object()
        result = exams.create_exam(
            conn,
            chapters=data.get("chapters"),
            duration_minutes=data.get("duration_minutes"),
            question_count=data.get("question_count"),
            single_ratio=data.get("single_ratio"),
            multi_ratio=data.get("multi_ratio"),
            now=now,
            bank=_bank_from_body(data),
            single_count=data.get("single_count"),
            multi_count=data.get("multi_count"),
        )
        return self._send_json(201, result)

    def _handle_exam_answer(self, conn, now, exam_id):
        self._require_json_content_type()
        self._check_cross_origin()
        data = self._parse_json_object()
        result = exams.save_exam_answer(
            conn, exam_id, data.get("qid"), data.get("selected"), now=now
        )
        return self._send_json(200, result)

    def _handle_exam_submit(self, conn, now, exam_id):
        self._require_json_content_type()
        self._check_cross_origin()
        self._parse_json_object()
        result = exams.submit_exam(conn, exam_id, now=now)
        return self._send_json(200, result)

    def _handle_exam_abandon(self, conn, now, exam_id):
        self._require_json_content_type()
        self._check_cross_origin()
        self._parse_json_object()
        result = exams.abandon_exam(conn, exam_id, now=now)
        return self._send_json(200, result)

    def _handle_redo_queue(self, conn, now):
        self._require_json_content_type()
        self._check_cross_origin()
        data = self._parse_json_object()
        result = wrongbook.build_redo_queue(
            conn,
            scope=data.get("scope"),
            limit=data.get("limit"),
            first_qid=data.get("first_qid"),
            now=now,
            bank=_bank_from_body(data),
        )
        return self._send_json(200, result)

    def _handle_wrong_master(self, conn, now, unmaster: bool):
        self._require_json_content_type()
        self._check_cross_origin()
        data = self._parse_json_object()
        qid = data.get("qid")
        bank = _bank_from_body(data)
        if unmaster:
            result = wrongbook.unmaster(conn, qid, now=now, bank=bank)
        else:
            result = wrongbook.master(conn, qid, now=now, bank=bank)
        return self._send_json(200, result)

    # ---- response helpers --------------------------------------------------
    def _sleep_delay(self, seconds: float):
        if self._config.login_delay_disabled:
            return
        try:
            time.sleep(seconds)
        except Exception:
            pass

    def _send_response(self, status, body: bytes = b"", content_type: str | None = None,
                       extra_headers=None):
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        for cookie in self._pending_cookies:
            self.send_header("Set-Cookie", cookie)
        if getattr(self, "close_connection", False):
            self.send_header("Connection", "close")
        self.end_headers()
        if body and self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

    def _send_json(self, status, payload, extra_headers=None):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_response(status, body, JSON_CONTENT_TYPE, extra_headers)

    def _send_error(self, exc: ApiError):
        headers = dict(exc.headers)
        if (
            exc.status == 401
            and self._session_token_seen
            and not self._pending_cookies
        ):
            self._pending_cookies.append(
                auth.build_clear_cookie(self._config.cookie_secure)
            )
        body = json.dumps(
            {"error": {"code": exc.code, "message": exc.message}},
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        self._send_response(exc.status, body, JSON_CONTENT_TYPE, headers)

    def _redirect(self, location: str, status: int = 302):
        self._send_response(status, b"", None, {"Location": location})

    def _serve_static(self, filename: str, content_type: str):
        try:
            resource = importlib.resources.files("app").joinpath("static").joinpath(filename)
            if not resource.is_file():
                raise FileNotFoundError(filename)
            data = resource.read_bytes()
        except (FileNotFoundError, IsADirectoryError, OSError, KeyError):
            raise ApiError(404, "not_found", "资源不存在")
        return self._send_response(200, data, content_type)

    def _serve_asset(self, name: str):
        entry = ASSET_FILES.get(name)
        if entry is None:
            raise ApiError(404, "not_found", "资源不存在")
        content_type, visibility = entry
        if visibility == "protected":
            now = int(time.time())
            if self._authenticate(self._db(), now) is None:
                return self._redirect("/login?next=" + urllib.parse.quote("/", safe=""))
        return self._serve_static(name, content_type)
