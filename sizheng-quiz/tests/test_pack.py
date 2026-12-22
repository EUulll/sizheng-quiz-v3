"""tests/test_pack.py — scripts/build_app.py 单文件打包测试（标准库 unittest）。"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BUILD_SCRIPT = REPO_ROOT / "scripts" / "build_app.py"
IS_WINDOWS = os.name == "nt"


def run_zipapp(output: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run the zipapp's ``--help`` the way the current platform supports.

    POSIX execs the file directly (shebang + 755); Windows cannot exec a
    shebang script, so it is handed to the interpreter explicitly.
    """
    if IS_WINDOWS:
        cmd = [sys.executable, str(output), *args]
    else:
        cmd = [str(output), *args]
    return subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15
    )


def assert_executable_zipapp(case: unittest.TestCase, output: Path) -> None:
    case.assertTrue(output.is_file())
    raw = output.read_bytes()
    case.assertTrue(raw.startswith(b"#!/usr/bin/env python3\n"), raw[:40])
    if not IS_WINDOWS:
        mode = stat.S_IMODE(output.stat().st_mode)
        case.assertEqual(mode, 0o755)
        case.assertTrue(os.access(output, os.X_OK))
    else:
        # os.chmod(0o755) is a no-op for permission bits on Windows; the
        # packaged file must at least be readable and a valid zip archive.
        case.assertTrue(os.access(output, os.R_OK))
        case.assertTrue(zipfile.is_zipfile(output))

FAKE_SERVER = '''"""假 server，用于打包测试。"""

import argparse


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="sizheng-quiz")
    parser.add_argument("--version", action="store_true", help="显示版本")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址")
    parser.add_argument("--port", type=int, default=8765, help="监听端口")
    parser.parse_args(argv)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def make_fake_project(root: Path) -> Path:
    """创建最小假项目并返回其根目录。"""
    (root / "app" / "static").mkdir(parents=True)
    (root / "app" / "data").mkdir(parents=True)
    (root / "app" / "__init__.py").write_text("", encoding="utf-8")
    (root / "app" / "server.py").write_text(FAKE_SERVER, encoding="utf-8")
    (root / "app" / "api.py").write_text("# helper\n", encoding="utf-8")
    (root / "app" / "static" / "index.html").write_text(
        "<!doctype html><title>index</title>\n", encoding="utf-8"
    )
    (root / "app" / "static" / "login.html").write_text(
        "<!doctype html><title>login</title>\n", encoding="utf-8"
    )
    (root / "app" / "data" / "questions.json").write_text(
        '{"schema": 1, "questions": []}\n', encoding="utf-8"
    )
    return root


def run_build(source: Path, output: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(BUILD_SCRIPT),
            "--source",
            str(source),
            "--output",
            str(output),
            *extra,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


class BuildAppTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sizheng-quiz-test-pack-")
        self.tmp = Path(self._tmp.name)
        self.project = make_fake_project(self.tmp / "project")
        self.output = self.tmp / "out" / "nested" / "sizheng-quiz.app"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_build_creates_executable_zipapp(self) -> None:
        # 放入应被排除的缓存与运行期文件
        cache_dir = self.project / "app" / "__pycache__"
        cache_dir.mkdir()
        (cache_dir / "server.cpython-314.pyc").write_bytes(b"pyc")
        (self.project / "app" / "server.pyc").write_bytes(b"pyc")
        (self.project / "app" / "quiz.db").write_bytes(b"sqlite")
        (self.project / "app" / ".DS_Store").write_bytes(b"x")

        result = run_build(self.project, self.output)
        self.assertEqual(result.returncode, 0, msg=result.stderr + result.stdout)

        self.assertTrue(self.output.is_file())
        # 父目录自动创建（Windows 临时目录可能是 8.3 短路径，统一 resolve 后比较）
        self.assertEqual(
            self.output.parent.resolve(), (self.tmp / "out" / "nested").resolve()
        )

        raw = self.output.read_bytes()
        assert_executable_zipapp(self, self.output)

        with zipfile.ZipFile(self.output, "r") as zf:
            names = set(zf.namelist())
            self.assertIn("__main__.py", names)
            self.assertIn("app/__init__.py", names)
            self.assertIn("app/server.py", names)
            self.assertIn("app/static/index.html", names)
            self.assertIn("app/static/login.html", names)
            self.assertIn("app/data/questions.json", names)
            self.assertIn("app/api.py", names)
            main_src = zf.read("__main__.py").decode("utf-8")
            self.assertIn("from app.server import main", main_src)
            self.assertIn("raise SystemExit(main())", main_src)
            # 临时/缓存/运行期文件不得打入
            self.assertNotIn("app/__pycache__/server.cpython-314.pyc", names)
            self.assertNotIn("app/server.pyc", names)
            self.assertNotIn("app/quiz.db", names)
            self.assertNotIn("app/.DS_Store", names)
            self.assertFalse(any("__pycache__" in n for n in names))

        # 输出摘要包含路径、字节数、sha256、文件数（resolve 规避 8.3 短路径差异）
        out = result.stdout
        self.assertIn(str(self.output.resolve()), out)
        self.assertIn("sha256", out.lower())
        digest = hashlib.sha256(raw).hexdigest()
        self.assertIn(digest, out)
        self.assertIn(str(len(raw)), out)

        # 直接运行 --help（Windows 无法直接执行 shebang 脚本，改用解释器）
        proc = run_zipapp(self.output, "--help")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("usage", proc.stdout.lower())
        self.assertIn("--port", proc.stdout)

    def test_missing_required_file_fails(self) -> None:
        (self.project / "app" / "data" / "questions.json").unlink()
        result = run_build(self.project, self.output)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("app/data/questions.json", result.stderr)
        self.assertFalse(self.output.exists())

    def test_missing_everything_lists_all(self) -> None:
        shutil.rmtree(self.project / "app")
        (self.project / "app").mkdir()
        result = run_build(self.project, self.output)
        self.assertNotEqual(result.returncode, 0)
        for rel in (
            "app/__init__.py",
            "app/server.py",
            "app/data/questions.json",
            "app/static/index.html",
            "app/static/login.html",
        ):
            self.assertIn(rel, result.stderr)
        self.assertFalse(self.output.exists())

    def test_repeated_build_overwrites(self) -> None:
        first = run_build(self.project, self.output)
        self.assertEqual(first.returncode, 0, msg=first.stderr + first.stdout)
        first_digest = hashlib.sha256(self.output.read_bytes()).hexdigest()

        # 修改源码后重新打包，应覆盖旧文件并反映新内容
        server = self.project / "app" / "server.py"
        server.write_text(
            server.read_text(encoding="utf-8") + "\n# second build marker\n",
            encoding="utf-8",
        )
        second = run_build(self.project, self.output)
        self.assertEqual(second.returncode, 0, msg=second.stderr + second.stdout)
        second_digest = hashlib.sha256(self.output.read_bytes()).hexdigest()
        self.assertNotEqual(first_digest, second_digest)

        with zipfile.ZipFile(self.output, "r") as zf:
            self.assertIn(
                "second build marker",
                zf.read("app/server.py").decode("utf-8"),
            )
        proc = run_zipapp(self.output, "--help")
        self.assertEqual(proc.returncode, 0)

    def test_no_verify_skips_run(self) -> None:
        # server 的 --help 返回非 0 时，带自检应失败
        (self.project / "app" / "server.py").write_text(
            "def main(argv=None):\n    return 2\n", encoding="utf-8"
        )
        failed = run_build(self.project, self.output)
        self.assertNotEqual(failed.returncode, 0)
        self.assertTrue(self.output.exists())  # 文件已生成但自检失败

        skipped = run_build(self.project, self.output, "--no-verify")
        self.assertEqual(skipped.returncode, 0, msg=skipped.stderr + skipped.stdout)

    def test_script_help(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(BUILD_SCRIPT), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        for token in ("--output", "--source", "--no-verify"):
            self.assertIn(token, proc.stdout)


@unittest.skipUnless(
    all(
        (REPO_ROOT / rel).is_file()
        for rel in (
            "app/__init__.py",
            "app/server.py",
            "app/data/questions.json",
            "app/static/index.html",
            "app/static/login.html",
        )
    ),
    "真实项目 app/ 源文件尚未齐备，跳过真实打包测试",
)
class RealProjectPackTest(unittest.TestCase):
    def test_real_project_builds_and_help(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sizheng-quiz-real-pack-") as tmp:
            output = Path(tmp) / "sizheng-quiz.app"
            result = run_build(REPO_ROOT, output)
            self.assertEqual(result.returncode, 0, msg=result.stderr + result.stdout)
            assert_executable_zipapp(self, output)
            with zipfile.ZipFile(output, "r") as zf:
                names = set(zf.namelist())
                for entry in (
                    "__main__.py",
                    "app/server.py",
                    "app/static/index.html",
                    "app/static/login.html",
                    "app/data/questions.json",
                    "app/data/questions_history.json",
                ):
                    self.assertIn(entry, names)
            proc = run_zipapp(output, "--help")
            self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
            combined = (proc.stdout + proc.stderr).lower()
            self.assertTrue(
                any(token in combined for token in ("usage", "help", "用法"))
            )


if __name__ == "__main__":
    unittest.main()
