#!/usr/bin/env python3
"""把 sizheng-quiz 构建为 Windows 单文件可执行程序（PyInstaller onefile，仅标准库脚本）。

用法（在 Windows 上执行）：
    py scripts/build_windows.py
    py scripts/build_windows.py --output-dir D:/some/dir
    py scripts/build_windows.py --source <仓库根> --no-verify
    py scripts/build_windows.py --work-dir C:/tmp/pyinstaller-work   # 保留构建中间文件

默认产物（与源码目录分开存放）：
    <工作目录>/sizheng-quiz-v3-dist/sizheng-quiz.exe
    <工作目录>/sizheng-quiz-v3-dist/README.txt      （面向用户的中文使用说明）

要点：
- 入口为 scripts/windows_entry.py（自动追加 --open-browser；未指定数据目录时 Windows 默认
  使用 %LOCALAPPDATA%\\sizheng-quiz-v3；兼容尚未实现 --open-browser/--no-browser 的后端）。
- app/data 与 app/static 通过 --add-data 打入包内 app/data、app/static，供
  importlib.resources.files("app") 在冻结环境中读取；--paths 指向仓库根，--collect-submodules app
  确保 app 包下全部模块被打包（与当前工作目录无关）。
  app/data 下含两套题库：questions.json（思想道德与法治）与 questions_history.json（中国近现代史纲要）。
- 构建前检查 PyInstaller 是否已安装（不自动联网安装）；构建后自检：
  1) exe --help 返回 0 且包含 usage/--port；
  2) 以 --host 127.0.0.1 --port 0 --data-dir <临时目录> --no-browser 启动（SZ_QUIZ_LOGIN_DELAY=0、
     SZ_QUIZ_PASSCODE=test-passcode），解析 stdout 的 Listening on URL；
     GET /healthz -> 200 {"ok":true}；GET / 未登录 -> 302；GET /login -> 200；
     用测试口令登录后 GET /api/banks，两套题库的题目数与 app/data 下两个 JSON 一致；
     再 GET /api/bootstrap?bank=<code> 校验各题库总数；
     最后结束进程树并清理临时数据目录。
- 自检失败返回非零并打印 stderr 尾部。
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import http.client
import importlib.util
import json
import locale
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
# 成品与源码分开存放：默认输出到工作目录（源码目录的上一级）下的独立成品目录，
# 与旧版成品目录 sizheng-quiz-dist 互不覆盖。
DEFAULT_OUTPUT_DIR = str((_REPO_ROOT.parent.parent / "sizheng-quiz-v3-dist").as_posix())
DEFAULT_NAME = "sizheng-quiz"
README_FILENAME = "README.txt"

# 打包前必须存在的源文件（相对 --source）
REQUIRED_FILES = (
    "app/__init__.py",
    "app/server.py",
    "app/data/questions.json",
    "app/data/questions_history.json",
    "app/static/index.html",
    "app/static/login.html",
    "scripts/windows_entry.py",
)

VERIFY_PASSCODE = "test-passcode"
LISTENING_RE = re.compile(r"Listening on (http://\S+)")
HELP_TIMEOUT_SECONDS = 120.0
SERVER_START_TIMEOUT_SECONDS = 120.0
HTTP_TIMEOUT_SECONDS = 15.0


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _fail(message: str, code: int = 1) -> int:
    print(f"错误：{message}", file=sys.stderr)
    return code


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _decode_output(data: bytes | None) -> str:
    """尽量无损地解码子进程输出（UTF-8 / 系统区域编码 / mbcs / latin-1）。"""
    if not data:
        return ""
    encodings: list[str] = ["utf-8"]
    preferred = locale.getpreferredencoding(False)
    if preferred and preferred.lower().replace("-", "") != "utf8":
        encodings.append(preferred)
    if os.name == "nt":
        encodings.append("mbcs")
    encodings.append("latin-1")
    seen: set[str] = set()
    for encoding in encodings:
        key = encoding.lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def _quote_arg(arg: str) -> str:
    if not arg or any(ch in arg for ch in ' \t"'):
        return '"' + arg.replace('"', '\\"') + '"'
    return arg


# 题库代码 -> 源题库文件名（与 app/db.py 的 BANK_DEFS 保持一致）
BANK_SOURCES = (
    ("sizheng", "questions.json"),
    ("history", "questions_history.json"),
)


def _question_counts(source: Path) -> dict[str, int]:
    """读取源题库各 bank 的题目总数（用于与冻结程序启动后导入的数量比对）。

    读不到或结构不符的 bank 不会出现在返回值中（跳过比对）。
    """
    counts: dict[str, int] = {}
    for code, filename in BANK_SOURCES:
        try:
            raw = (source / "app" / "data" / filename).read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        questions = data.get("questions") if isinstance(data, dict) else None
        if isinstance(questions, list):
            counts[code] = len(questions)
    return counts


# ---------------------------------------------------------------------------
# PyInstaller 检查与构建命令
# ---------------------------------------------------------------------------

def check_pyinstaller() -> tuple[bool, str]:
    """确认当前 Python 环境可用 PyInstaller；返回 (是否可用, 版本或原因)。"""
    if importlib.util.find_spec("PyInstaller") is None:
        return False, "未检测到 PyInstaller（当前 Python 环境中未安装）。"
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "PyInstaller", "--version"],
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"无法运行 PyInstaller：{exc}"
    output = _decode_output(proc.stdout or b"").strip() or _decode_output(proc.stderr or b"").strip()
    if proc.returncode != 0 or not output:
        return False, f"PyInstaller 不可用（返回码 {proc.returncode}）：{output[-300:]}"
    return True, output.splitlines()[-1].strip()


def pyinstaller_command(
    source: Path,
    output_dir: Path,
    build_dir: Path,
    spec_dir: Path,
    name: str = DEFAULT_NAME,
) -> list[str]:
    """构造 PyInstaller onefile 构建命令（全部使用绝对路径，与 cwd 无关）。"""
    data_dir = source / "app" / "data"
    static_dir = source / "app" / "static"
    entry = source / "scripts" / "windows_entry.py"
    sep = os.pathsep  # Windows 下为 ';'
    return [
        sys.executable,
        "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--console",
        "--noupx",
        "--name", name,
        "--distpath", str(output_dir),
        "--workpath", str(build_dir),
        "--specpath", str(spec_dir),
        "--paths", str(source),
        "--collect-submodules", "app",
        "--add-data", f"{data_dir}{sep}app/data",
        "--add-data", f"{static_dir}{sep}app/static",
        str(entry),
    ]


# ---------------------------------------------------------------------------
# 自检：--help 与真实启动服务
# ---------------------------------------------------------------------------

def verify_help(exe: Path, timeout: float = HELP_TIMEOUT_SECONDS) -> str | None:
    """运行 `exe --help --no-browser`：不应触发自动开浏览器，返回 0 且包含 usage/--port。"""
    command = [str(exe), "--help", "--no-browser"]
    try:
        proc = subprocess.run(command, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return f"运行 --help 超时（{timeout:.0f} 秒）"
    except OSError as exc:
        return f"无法运行可执行文件：{exc}"
    stdout = _decode_output(proc.stdout)
    stderr = _decode_output(proc.stderr)
    if proc.returncode != 0:
        detail = (stderr or stdout).strip()
        return f"--help 返回码 {proc.returncode}：{detail[-400:]}"
    combined = (stdout + "\n" + stderr).lower()
    if "usage" not in combined and "用法" not in combined:
        return "--help 输出中未找到 usage/用法"
    if "--port" not in combined:
        return "--help 输出中未找到 --port 选项"
    return None


class _ProcessCapture:
    """后台读取子进程 stdout/stderr，避免管道写满阻塞，并支持等待启动横幅。"""

    def __init__(self, proc: subprocess.Popen) -> None:
        self.proc = proc
        self.stdout_lines: queue.Queue[str | None] = queue.Queue()
        self.stderr_tail: collections.deque[str] = collections.deque(maxlen=80)
        self._stdout_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)

    def start(self) -> None:
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _read_stdout(self) -> None:
        try:
            stream = self.proc.stdout
            if stream is None:
                return
            for raw in iter(stream.readline, b""):
                self.stdout_lines.put(_decode_output(raw).rstrip("\r\n"))
        except (OSError, ValueError):
            pass
        finally:
            self.stdout_lines.put(None)

    def _read_stderr(self) -> None:
        try:
            stream = self.proc.stderr
            if stream is None:
                return
            for raw in iter(stream.readline, b""):
                self.stderr_tail.append(_decode_output(raw).rstrip("\r\n"))
        except (OSError, ValueError):
            pass

    def stderr_text(self) -> str:
        return "\n".join(self.stderr_tail)

    def wait_for_url(self, timeout: float) -> str | None:
        """等待 stdout 出现 `Listening on http://...`；进程退出或超时返回 None。"""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                line = self.stdout_lines.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                if self.proc.poll() is not None:
                    # 进程已退出：再短暂等待 EOF 排空剩余行
                    try:
                        line = self.stdout_lines.get(timeout=1.0)
                    except queue.Empty:
                        return None
                else:
                    continue
            if line is None:
                return None
            match = LISTENING_RE.search(line)
            if match:
                return match.group(1)


def _http_request(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = HTTP_TIMEOUT_SECONDS,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        data = response.read()
        response_headers = {k.lower(): v for k, v in response.getheaders()}
        return response.status, response_headers, data
    finally:
        conn.close()


def _terminate_process_tree(proc: subprocess.Popen, timeout: float = 10.0) -> None:
    """结束进程（Windows onefile 为父子进程，用 taskkill /T 结束整棵进程树）。"""
    if proc.poll() is None:
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    timeout=20,
                )
            except (OSError, subprocess.SubprocessError):
                pass
        else:
            try:
                proc.terminate()
            except OSError:
                pass
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass


def _wait_port_closed(host: str, port: int, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.4):
                time.sleep(0.15)
        except OSError:
            return True
    return False


def verify_server(
    exe: Path,
    source: Path,
    startup_timeout: float = SERVER_START_TIMEOUT_SECONDS,
) -> tuple[str | None, str]:
    """真实启动冻结程序并做 HTTP 自检；返回 (失败原因或 None, 成功摘要)。"""
    expected_counts = _question_counts(source)
    with tempfile.TemporaryDirectory(
        prefix="sizheng-quiz-verify-",
        ignore_cleanup_errors=True,
    ) as tmp:
        tmp_path = Path(tmp)
        data_dir = tmp_path / "data"
        # onefile 运行时会解压到 %TEMP%\\_MEIxxxx；把 TMP/TEMP 指到自检临时目录，
        # 这样 taskkill 强制结束后残留的 _MEI 目录也会随 TemporaryDirectory 一并清理。
        runtime_tmp = tmp_path / "tmp"
        runtime_tmp.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["SZ_QUIZ_LOGIN_DELAY"] = "0"
        env["SZ_QUIZ_PASSCODE"] = VERIFY_PASSCODE
        env["SZ_QUIZ_CONFIG"] = str(tmp_path / "no-such-config.json")
        env["TMP"] = str(runtime_tmp)
        env["TEMP"] = str(runtime_tmp)
        env["TMPDIR"] = str(runtime_tmp)
        for key in (
            "SZ_QUIZ_DATA_DIR",
            "SZ_QUIZ_HOST",
            "SZ_QUIZ_PORT",
            "SZ_QUIZ_SESSION_DAYS",
            "SZ_QUIZ_OPEN_BROWSER",
        ):
            env.pop(key, None)

        command = [
            str(exe),
            "--host", "127.0.0.1",
            "--port", "0",
            "--data-dir", str(data_dir),
            "--no-browser",
        ]
        try:
            proc = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                cwd=str(tmp_path),
            )
        except OSError as exc:
            return f"无法启动可执行文件：{exc}", ""

        capture = _ProcessCapture(proc)
        capture.start()
        host = "127.0.0.1"
        port = 0
        try:
            started = time.monotonic()
            url = capture.wait_for_url(startup_timeout)
            if url is None:
                code = proc.poll()
                tail = capture.stderr_text().strip()
                detail = f"未在 {startup_timeout:.0f} 秒内看到 Listening on 启动横幅"
                if code is not None:
                    detail += f"（进程已退出，返回码 {code}）"
                if tail:
                    detail += "\n---- stderr 尾部 ----\n" + "\n".join(tail.splitlines()[-20:])
                return detail, ""

            parsed = urllib.parse.urlsplit(url)
            host = parsed.hostname or "127.0.0.1"
            if parsed.port is None:
                return f"启动横幅 URL 缺少端口：{url}", ""
            port = parsed.port
            startup_seconds = time.monotonic() - started

            # 1) /healthz -> 200 {"ok":true}
            status, _headers, body = _http_request(host, port, "GET", "/healthz")
            if status != 200:
                return f"GET /healthz 返回 {status}，期望 200", ""
            try:
                health = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return f"GET /healthz 响应不是合法 JSON：{body[:200]!r}", ""
            if not isinstance(health, dict) or health.get("ok") is not True:
                return f"GET /healthz 响应不是 {{\"ok\":true}}：{health!r}", ""

            # 2) 未登录 GET / -> 302 到 /login
            status, headers, _body = _http_request(host, port, "GET", "/")
            if status != 302:
                return f"未登录 GET / 返回 {status}，期望 302", ""
            location = headers.get("location", "")
            if not location.startswith("/login"):
                return f"未登录 GET / 的 Location 异常：{location!r}", ""

            # 3) GET /login -> 200（login.html 通过 importlib.resources 从 app/static 读取）
            status, _headers, body = _http_request(host, port, "GET", "/login")
            if status != 200:
                return f"GET /login 返回 {status}，期望 200（静态资源读取失败？）", ""
            if b"<html" not in body.lower():
                return "GET /login 返回内容不像 HTML 页面", ""

            # 4) 测试口令登录 + 题库校验（验证两套题库 JSON 均已从冻结资源导入）
            login_body = json.dumps({"passcode": VERIFY_PASSCODE}).encode("utf-8")
            status, headers, body = _http_request(
                host,
                port,
                "POST",
                "/api/login",
                body=login_body,
                headers={"Content-Type": "application/json"},
            )
            if status != 200:
                return f"POST /api/login 返回 {status}：{body[:200]!r}", ""
            set_cookie = headers.get("set-cookie", "")
            if "sz_session=" not in set_cookie:
                return f"POST /api/login 未返回 sz_session cookie：{set_cookie!r}", ""
            cookie = set_cookie.split(";", 1)[0]

            status, _headers, body = _http_request(
                host,
                port,
                "GET",
                "/api/banks",
                headers={"Cookie": cookie},
            )
            if status != 200:
                return f"登录后 GET /api/banks 返回 {status}：{body[:200]!r}", ""
            try:
                banks_payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return f"GET /api/banks 响应不是合法 JSON：{body[:200]!r}", ""
            items = banks_payload.get("items") if isinstance(banks_payload, dict) else None
            if not isinstance(items, list) or not items:
                return f"GET /api/banks 未返回题库列表：{str(banks_payload)[:200]}", ""
            listed = {item.get("code"): item for item in items if isinstance(item, dict)}
            for code, _filename in BANK_SOURCES:
                if code not in listed:
                    return f"GET /api/banks 缺少题库 {code}：{str(items)[:200]}", ""

            observed: dict[str, int] = {}
            for code, filename in BANK_SOURCES:
                status, _headers, body = _http_request(
                    host,
                    port,
                    "GET",
                    f"/api/bootstrap?bank={urllib.parse.quote(code)}",
                    headers={"Cookie": cookie},
                )
                if status != 200:
                    return f"登录后 GET /api/bootstrap?bank={code} 返回 {status}：{body[:200]!r}", ""
                try:
                    bootstrap = json.loads(body.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    return f"GET /api/bootstrap?bank={code} 响应不是合法 JSON：{body[:200]!r}", ""
                bank = bootstrap.get("bank") if isinstance(bootstrap, dict) else None
                total = bank.get("total") if isinstance(bank, dict) else None
                if not isinstance(total, int) or total <= 0:
                    return f"GET /api/bootstrap?bank={code} 未返回有效题库总数：{str(bootstrap)[:200]}", ""
                if bank.get("code") != code:
                    return f"GET /api/bootstrap?bank={code} 返回的题库代码异常：{bank.get('code')!r}", ""
                listed_total = listed[code].get("total")
                if isinstance(listed_total, int) and listed_total != total:
                    return (
                        f"题库 {code} 数量不一致：/api/banks 为 {listed_total} 题，"
                        f"/api/bootstrap 为 {total} 题",
                        "",
                    )
                expected = expected_counts.get(code)
                if expected is not None and total != expected:
                    return (
                        f"题库 {code} 总数不一致：冻结程序导入 {total} 题，"
                        f"源 {filename} 为 {expected} 题",
                        "",
                    )
                observed[code] = total

            summary = (
                f"启动 {startup_seconds:.1f}s；/healthz ok；未登录 / 302 -> {location}；"
                f"/login 200；题库 " + "、".join(f"{code} {n} 题" for code, n in observed.items())
            )
            return None, summary
        except (OSError, http.client.HTTPException) as exc:
            tail = capture.stderr_text().strip()
            detail = f"HTTP 自检异常：{exc}"
            if tail:
                detail += "\n---- stderr 尾部 ----\n" + "\n".join(tail.splitlines()[-20:])
            return detail, ""
        finally:
            _terminate_process_tree(proc)
            if port:
                _wait_port_closed(host, port)
            # 给被结束的进程一点时间释放 _MEI 解压目录中的文件句柄，便于临时目录清理。
            time.sleep(0.2)
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# 面向用户的 README.txt
# ---------------------------------------------------------------------------

def build_readme(exe_name: str = DEFAULT_NAME + ".exe") -> str:
    return f"""刷题程序（Windows 单文件版）使用说明
================================================================

一、这是什么
  {exe_name} 是一个单文件程序，内置了刷题网页、后端服务和两套题库：
      · 思想道德与法治      764 题（单选 445 / 多选 319）
      · 中国近现代史纲要    868 题（单选 489 / 多选 379）
  两套题库彼此独立存放、独立统计；做题记录、错题本、模考成绩都按题库分别保存，互不干扰。
  不需要安装 Python，也不需要联网；双击即可在本机启动服务，用浏览器做题。
  功能包括：顺序刷题、模考（自选章节/时长，并直接指定单选题与多选题各自的数量，自动组卷与计时，
  交卷后查看百分制成绩、错题与答案）、错题本（考试错题 / 练习错题 / 已掌握分类，可手动标记已掌握，
  智能重刷会优先抽取易错和可能遗忘的题）。
  所有作答记录只保存在这台电脑上。

二、运行环境
  Windows 10 / Windows 11（64 位）。
  首次运行时，如果 Windows 弹出“已保护你的电脑”(SmartScreen) 或安全软件提示，
  请选择“更多信息 → 仍要运行”，或在安全软件中选择允许运行。
  （单文件程序启动时会先解压运行组件，偶尔会被安全软件误报，属于正常现象。）

三、如何启动
  1. 双击 {exe_name}。
  2. 会弹出一个黑色命令行窗口，显示类似下面的内容：
       Listening on http://0.0.0.0:8766
       Data directory: C:\\Users\\<你的用户名>\\AppData\\Local\\sizheng-quiz-v3
     启动需要几秒钟，请稍等。
  3. 程序会自动用默认浏览器打开 http://127.0.0.1:8766/ 。
     如果没有自动打开，请手动在浏览器地址栏输入：http://127.0.0.1:8766/
  4. 首次打开会进入登录页，输入登录口令：1145141919810
  5. 进入后可在页面顶部中间的题库下拉框中切换“思想道德与法治 / 中国近现代史纲要”，
     程序会记住你上次选择的题库。

  注意：做题期间请不要关闭那个黑色命令行窗口；关闭窗口或按 Ctrl+C 就会停止服务。

四、手机访问（同一 Wi-Fi）
  1. 让手机和电脑连接同一个 Wi-Fi（或同一个手机热点）。
  2. 在电脑上按 Win+R，输入 cmd 回车，运行 ipconfig，找到当前联网网卡的“IPv4 地址”
     （例如 192.168.1.23）。
  3. 在手机浏览器打开：http://<电脑的 IPv4 地址>:8766/
     （例如 http://192.168.1.23:8766/）
  4. 输入相同的登录口令：1145141919810

  防火墙提示：
  - 第一次启动时 Windows 防火墙可能弹出“是否允许访问网络”，
    请勾选“专用网络”并点击“允许访问”。
  - 如果手机打不开页面：先确认手机和电脑是否在同一 Wi-Fi；再检查 Windows 防火墙是否允许
    本程序（Windows 安全中心 → 防火墙和网络保护 → 允许应用通过防火墙 → 找到
    {exe_name} 并勾选“专用”）；也可以临时关闭电脑上的 VPN/代理软件再试。
  - 如果只在本机使用、不需要手机访问，可以加 --host 127.0.0.1 启动（见“命令行参数”）。

五、登录口令
  默认登录口令：1145141919810
  登录成功后浏览器会记住登录状态（默认约 7 天）；关闭浏览器或重启程序后一般无需重新输入。
  如要更换口令，可在启动前设置环境变量 SZ_QUIZ_PASSCODE 再运行程序。

六、模考组卷说明
  组卷时先勾选章节、选择时长，然后分别填写“单选题数量”和“多选题数量”。
  某一类可以填 0（例如只考单选就填 单选 30 / 多选 0），只要合计不少于 1 题即可。
  数量超过所选章节实际可用题目数时，程序会提示“可用 X 题、需要 Y 题”，请调小数量或增加章节。

七、数据保存位置与备份
  数据默认保存在：%LOCALAPPDATA%\\sizheng-quiz-v3
  即：C:\\Users\\<你的用户名>\\AppData\\Local\\sizheng-quiz-v3
  其中 quiz.db 是 SQLite 数据库，保存你的作答进度、每题作答次数、模考成绩与历史、错题本和登录会话。
  - 备份：先退出程序（按 Ctrl+C 或关闭窗口），再复制整个 sizheng-quiz-v3 文件夹（或其中的 quiz.db）。
  - 重置进度：先退出程序，把 quiz.db（以及同目录下的 quiz.db-wal、quiz.db-shm）删除或移走，
    再重新启动程序即可。
  - 恢复：退出程序后，用备份的 quiz.db 覆盖回去，再重新启动。

  与旧版程序的关系：
  - 旧版程序使用端口 8765、数据目录 %LOCALAPPDATA%\\sizheng-quiz，与本程序完全隔离，
    两者可以同时安装、互不影响。
  - 旧版的作答记录如果已经迁移到本程序，会出现在默认题库“思想道德与法治”下；
    迁移只读取旧数据，不会修改旧数据目录中的任何文件。

八、命令行参数（可选）
  可以在“命令提示符”或 PowerShell 中进入程序所在目录后以命令行方式运行，例如：
      {exe_name} --port 9000
  常用参数：
      --port <端口>       指定监听端口，默认 8766。端口被占用时程序会报错退出，换一个端口即可。
                          示例：{exe_name} --port 9000
      --host <地址>       指定监听地址，默认 0.0.0.0（允许同一局域网内的手机访问）。
                          只允许本机访问可写：{exe_name} --host 127.0.0.1
      --data-dir <目录>   指定数据保存目录（默认 %LOCALAPPDATA%\\sizheng-quiz-v3）。
                          示例：{exe_name} --data-dir D:\\quiz-data
      --no-browser        启动后不自动打开浏览器（适合脚本调用或不想弹出浏览器时）。
      --session-days <天数>  登录有效期（默认 7 天，可写小数，如 0.5）。
      --help              查看全部参数说明。
      --version           查看版本号。
  提示：命令行方式运行时，默认也会自动打开浏览器；加上 --no-browser 可关闭该行为。
  示例：{exe_name} --port 9000 --no-browser

九、如何退出
  - 点击黑色命令行窗口，按 Ctrl+C，程序会保存数据并退出。
  - 或者直接关闭黑色命令行窗口。
  - 只关闭浏览器标签页不会停止服务，黑色窗口还在运行，服务仍在后台运行。

十、其他说明
  - 本程序使用普通 HTTP（非 HTTPS），只适合在个人电脑或可信的家庭/宿舍局域网中使用，
    请不要把端口暴露到公网。
  - 程序不联网、无广告、无外部资源，断网也能正常使用。
  - 手机和电脑访问的是同一份数据，都保存在运行程序的那台电脑上。
  - 题库已内置在程序中；更换或新增题目后请使用新版程序，原有作答记录会尽量保留。
"""


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def build_windows(
    source: Path,
    output_dir: Path,
    *,
    verify: bool = True,
    work_dir: Path | None = None,
    name: str = DEFAULT_NAME,
    log=print,
) -> int:
    if os.name != "nt" or sys.platform != "win32":
        return _fail("scripts/build_windows.py 只能在 Windows 上构建 Windows 单文件可执行程序。")

    source = Path(source).resolve()
    output_dir = Path(output_dir).expanduser().resolve()

    if not source.is_dir():
        return _fail(f"源码目录不存在：{source}")

    missing = [rel for rel in REQUIRED_FILES if not (source / rel).is_file()]
    if missing:
        print("错误：缺少必需文件，无法构建：", file=sys.stderr)
        for rel in missing:
            print(f"  - {rel}", file=sys.stderr)
        return 1

    available, info = check_pyinstaller()
    if not available:
        print(f"错误：{info}", file=sys.stderr)
        print("请先安装 PyInstaller（需要联网，只需安装一次）：", file=sys.stderr)
        print(f'  "{sys.executable}" -m pip install pyinstaller', file=sys.stderr)
        return 2

    log(f"Python：{sys.version.split()[0]}（{sys.executable}）")
    log(f"PyInstaller：{info}")
    log(f"源码目录：{source}")
    log(f"输出目录：{output_dir}")

    output_dir.mkdir(parents=True, exist_ok=True)

    if work_dir is not None:
        work = Path(work_dir).expanduser().resolve()
        work.mkdir(parents=True, exist_ok=True)
        temp_work: str | None = None
    else:
        temp_work = tempfile.mkdtemp(prefix="sizheng-quiz-pyinstaller-")
        work = Path(temp_work)

    try:
        build_dir = work / "build"
        spec_dir = work / "spec"
        build_dir.mkdir(parents=True, exist_ok=True)
        spec_dir.mkdir(parents=True, exist_ok=True)

        command = pyinstaller_command(source, output_dir, build_dir, spec_dir, name=name)
        log("执行 PyInstaller：" + " ".join(_quote_arg(arg) for arg in command))
        started = time.monotonic()
        try:
            proc = subprocess.run(command, cwd=str(source), capture_output=True)
        except OSError as exc:
            return _fail(f"无法运行 PyInstaller：{exc}")
        elapsed = time.monotonic() - started
        if proc.returncode != 0:
            combined = _decode_output(proc.stdout) + "\n" + _decode_output(proc.stderr)
            tail = "\n".join(combined.strip().splitlines()[-40:])
            print(
                f"错误：PyInstaller 构建失败（返回码 {proc.returncode}，耗时 {elapsed:.1f}s）。",
                file=sys.stderr,
            )
            if tail:
                print("---- PyInstaller 输出（尾部）----", file=sys.stderr)
                print(tail, file=sys.stderr)
            return 1
        log(f"PyInstaller 构建完成，耗时 {elapsed:.1f}s")
    finally:
        if temp_work is not None:
            shutil.rmtree(temp_work, ignore_errors=True)

    exe = output_dir / f"{name}.exe"
    if not exe.is_file():
        return _fail(f"构建结束但未找到可执行文件：{exe}")

    size = exe.stat().st_size
    digest = _sha256_of(exe)
    log(f"输出文件：{exe}")
    log(f"文件大小：{size} 字节（{size / (1024 * 1024):.2f} MiB）")
    log(f"sha256：{digest}")

    readme_path = output_dir / README_FILENAME
    readme_text = build_readme(exe.name)
    readme_path.write_text(readme_text, encoding="utf-8-sig", newline="\r\n")
    log(f"使用说明：{readme_path}")

    if not verify:
        log("已按 --no-verify 跳过构建后自检。")
        log("构建完成。")
        return 0

    log("自检 1/2：运行 --help …")
    error = verify_help(exe)
    if error:
        return _fail(f"自检失败（--help）：{error}")
    log("自检通过：--help 返回 0，包含 usage 与 --port。")

    log("自检 2/2：启动服务并检查 /healthz、未登录 / 302、/login 与两套题库导入 …")
    error, summary = verify_server(exe, source)
    if error:
        return _fail(f"自检失败（启动服务）：{error}")
    log(f"自检通过：{summary}。")

    log("完成。")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    default_source = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        prog="build_windows.py",
        description=(
            "在 Windows 上用 PyInstaller 把 sizheng-quiz 构建为单文件可执行程序"
            f"（{DEFAULT_NAME}.exe），自检并生成 README.txt。"
        ),
        epilog=(
            "示例：\n"
            "  py scripts/build_windows.py\n"
            "  py scripts/build_windows.py --output-dir D:/sizheng-quiz-dist\n"
            "  py scripts/build_windows.py --no-verify\n"
            "  py scripts/build_windows.py --work-dir C:/tmp/pyi-work"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--output-dir",
        "-o",
        default=DEFAULT_OUTPUT_DIR,
        help=f"成品输出目录（默认：{DEFAULT_OUTPUT_DIR}）",
    )
    parser.add_argument(
        "--source",
        "-s",
        default=str(default_source),
        help=f"项目根目录，需包含 app/ 与 scripts/windows_entry.py（默认：{default_source}）",
    )
    parser.add_argument(
        "--work-dir",
        default=None,
        help="PyInstaller 中间文件目录（默认使用系统临时目录，构建完成后自动清理）",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="跳过构建后的 --help 与启动服务自检",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    args = parse_args(argv)
    return build_windows(
        Path(args.source),
        Path(args.output_dir),
        verify=not args.no_verify,
        work_dir=Path(args.work_dir) if args.work_dir else None,
    )


if __name__ == "__main__":
    raise SystemExit(main())
