"""Command-line entry point for the sizheng-quiz HTTP service."""

from __future__ import annotations

import argparse
import errno
import json
import os
import signal
import sqlite3
import sys
import threading
import time
import webbrowser
from pathlib import Path

from app import api, auth, db

VERSION = "3.0.0"
# 旧版（单题库）默认 8765；这里改用 8766 以便新旧程序可同时运行、互不冲突。
DEFAULT_PORT = 8766


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sizheng-quiz",
        description="《思想道德与法治》刷题 webapp 服务（Python 标准库，无需第三方依赖）",
    )
    parser.add_argument("--version", action="version", version="sizheng-quiz %s" % VERSION)
    parser.add_argument(
        "--host", default=None,
        help="监听地址（默认 0.0.0.0；可用 SZ_QUIZ_HOST 覆盖；仅本机访问可设 127.0.0.1）",
    )
    parser.add_argument(
        "--port", type=int, default=None,
        help="监听端口（默认 %d；可用 SZ_QUIZ_PORT 覆盖；0 表示由系统分配空闲端口）" % DEFAULT_PORT,
    )
    # argparse 会再对 help 做一次 %-格式化，因此字面百分号必须写成 %%%% 。
    parser.add_argument(
        "--data-dir", default=None,
        help="用户数据目录（默认 ${XDG_DATA_HOME:-$HOME/.local/share}/%s，Windows 默认 %%%%LOCALAPPDATA%%%%\\%s；可用 SZ_QUIZ_DATA_DIR 覆盖）"
             % (db.APP_DIR_NAME, db.APP_DIR_NAME),
    )
    parser.add_argument(
        "--session-days", type=float, default=None,
        help="会话有效期天数（默认 7；可用 SZ_QUIZ_SESSION_DAYS 覆盖；支持小数）",
    )
    browser_group = parser.add_mutually_exclusive_group()
    browser_group.add_argument(
        "--open-browser", action="store_true",
        help="启动后在默认浏览器打开本机 http://127.0.0.1:<port>/（也可设 SZ_QUIZ_OPEN_BROWSER=1）",
    )
    browser_group.add_argument(
        "--no-browser", action="store_true",
        help="不自动打开浏览器（覆盖 SZ_QUIZ_OPEN_BROWSER=1）",
    )
    return parser


def _should_open_browser(args) -> bool:
    if getattr(args, "no_browser", False):
        return False
    if getattr(args, "open_browser", False):
        return True
    return (os.environ.get("SZ_QUIZ_OPEN_BROWSER") or "").strip() == "1"


def _browser_url(host: str, port: int) -> str:
    if host in ("", "0.0.0.0", "::", "[::]"):
        display_host = "127.0.0.1"
    elif ":" in host and not host.startswith("["):
        display_host = "[%s]" % host
    else:
        display_host = host
    return "http://%s:%d/" % (display_host, port)


def _is_port_unavailable(exc: OSError) -> bool:
    if exc.errno in (errno.EADDRINUSE, errno.EACCES):
        return True
    if getattr(exc, "winerror", None) in (10013, 10048):
        return True
    return False


def _login_delay_disabled() -> bool:
    raw = os.environ.get("SZ_QUIZ_LOGIN_DELAY")
    if raw is None:
        return False
    try:
        return float(raw.strip()) == 0.0
    except ValueError:
        return False


def _chmod_db_files(db_path: Path):
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(db_path) + suffix)
        if candidate.exists():
            try:
                os.chmod(candidate, 0o600)
            except OSError:
                pass


def main(argv=None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    host = args.host if args.host is not None else (os.environ.get("SZ_QUIZ_HOST") or "0.0.0.0")
    host = host.strip() or "0.0.0.0"

    if args.port is not None:
        port = args.port
    else:
        raw_port = os.environ.get("SZ_QUIZ_PORT")
        if raw_port:
            try:
                port = int(raw_port)
            except ValueError:
                print("错误：SZ_QUIZ_PORT 必须是整数", file=sys.stderr)
                return 2
        else:
            port = DEFAULT_PORT
    if port < 0 or port > 65535:
        print("错误：端口必须在 0–65535 之间", file=sys.stderr)
        return 2

    if args.data_dir is not None:
        data_dir = Path(args.data_dir).expanduser()
    elif os.environ.get("SZ_QUIZ_DATA_DIR"):
        data_dir = Path(os.environ["SZ_QUIZ_DATA_DIR"]).expanduser()
    else:
        data_dir = db.default_data_dir()

    if args.session_days is not None:
        days = args.session_days
    else:
        raw_days = os.environ.get("SZ_QUIZ_SESSION_DAYS")
        if raw_days:
            try:
                days = float(raw_days)
            except ValueError:
                print("错误：SZ_QUIZ_SESSION_DAYS 必须是数字", file=sys.stderr)
                return 2
        else:
            days = 7.0
    try:
        session_seconds = auth.session_seconds_from_days(days)
    except ValueError as exc:
        print("错误：会话有效期无效：%s" % exc, file=sys.stderr)
        return 2

    cookie_secure = os.environ.get("SZ_QUIZ_COOKIE_SECURE") == "1"

    try:
        data_dir = db.ensure_data_dir(data_dir)
    except OSError as exc:
        print("错误：无法创建数据目录 %s：%s" % (data_dir, exc), file=sys.stderr)
        return 1
    db_path = data_dir / "quiz.db"

    try:
        db.init_db(db_path)
    except FileNotFoundError as exc:
        print("错误：找不到题库 questions.json：%s" % exc, file=sys.stderr)
        return 1
    except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        print("错误：题库 questions.json 格式无效：%s" % exc, file=sys.stderr)
        return 1
    except sqlite3.Error as exc:
        print("错误：初始化数据库失败：%s" % exc, file=sys.stderr)
        return 1
    except OSError as exc:
        print("错误：读取资源失败：%s" % exc, file=sys.stderr)
        return 1

    try:
        conn = db.connect(db_path)
        try:
            configured_passcode = auth.resolve_configured_passcode()
            auth.ensure_auth(conn, configured_passcode)
            now = int(time.time())
            db.record_event(conn, "startup", ts=now)
            auth.cleanup_expired_sessions(conn, now)
            auth.cleanup_old_failures(conn, now)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        print("错误：初始化认证数据失败：%s" % exc, file=sys.stderr)
        return 1
    _chmod_db_files(db_path)

    config = api.AppConfig(
        data_dir=data_dir,
        db_path=db_path,
        session_seconds=session_seconds,
        cookie_secure=cookie_secure,
        login_delay_disabled=_login_delay_disabled(),
    )

    try:
        httpd = api.QuizHTTPServer((host, port), config=config)
    except OSError as exc:
        if _is_port_unavailable(exc):
            print(
                "错误：端口 %d 已被占用（地址 %s）。请先停止占用进程，或使用 --port 指定其他端口。"
                % (port, host),
                file=sys.stderr,
            )
        else:
            print("错误：无法监听 %s:%d：%s" % (host, port, exc), file=sys.stderr)
        return 1

    actual_port = httpd.server_address[1]
    print("Listening on http://%s:%d" % (host, actual_port), flush=True)
    print("Data directory: %s" % data_dir, flush=True)

    stop_event = threading.Event()

    def _on_signal(signum, frame):
        stop_event.set()

    old_handlers = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            old_handlers[sig] = signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass

    worker = threading.Thread(
        target=httpd.serve_forever,
        kwargs={"poll_interval": 0.2},
        name="quiz-http",
        daemon=True,
    )
    worker.start()

    if _should_open_browser(args):
        browser_url = _browser_url(host, actual_port)

        def _open_browser():
            if stop_event.wait(0.4):
                return
            try:
                webbrowser.open(browser_url)
            except Exception:
                pass

        threading.Thread(target=_open_browser, name="open-browser", daemon=True).start()

    exit_code = 0
    try:
        while not stop_event.wait(0.5):
            if not worker.is_alive():
                exit_code = 1
                break
    except KeyboardInterrupt:
        stop_event.set()
    finally:
        try:
            httpd.shutdown()
        except Exception:
            pass
        worker.join(timeout=5.0)
        try:
            httpd.server_close()
        except Exception:
            pass
        for sig, handler in old_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
        db.checkpoint(db_path)
        _chmod_db_files(db_path)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
