#!/usr/bin/env python3
"""把 app/ 打包为单个可执行 Python zipapp 文件（仅标准库）。

用法：
    python3 scripts/build_app.py
    python3 scripts/build_app.py --output /path/to/sizheng-quiz.app
    python3 scripts/build_app.py --source /path/to/repo --no-verify

默认输出 ~/Executable/App/sizheng-quiz.app，权限 755，可直接运行。
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

DEFAULT_OUTPUT = "~/Executable/App/sizheng-quiz.app"

# 打包前必须存在的源文件（相对 --source）
REQUIRED_FILES = (
    "app/__init__.py",
    "app/server.py",
    "app/data/questions.json",
    "app/static/index.html",
    "app/static/login.html",
)

# 打包后 zip 内必须出现的条目
EXPECTED_ENTRIES = (
    "__main__.py",
    "app/__init__.py",
    "app/server.py",
    "app/data/questions.json",
    "app/static/index.html",
    "app/static/login.html",
)

MAIN_PY = "from app.server import main\nraise SystemExit(main())\n"

# 排除的目录名与文件模式（临时文件、缓存、运行期数据库等）
EXCLUDE_DIRS = {
    "__pycache__",
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".DS_Store",
}
EXCLUDE_FILE_PATTERNS = (
    "*.pyc",
    "*.pyo",
    "*.pyd",
    "*.db",
    "*.db-wal",
    "*.db-shm",
    "*.db-journal",
    "*.sqlite",
    "*.sqlite3",
    "*.tmp",
    "*.swp",
    "*~",
    ".DS_Store",
)


def _ignore_entries(_directory: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        if name in EXCLUDE_DIRS:
            ignored.add(name)
            continue
        for pattern in EXCLUDE_FILE_PATTERNS:
            if fnmatch.fnmatch(name, pattern):
                ignored.add(name)
                break
    return ignored


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fail(message: str) -> int:
    print(f"错误：{message}", file=sys.stderr)
    return 1


def build_app(
    source: Path,
    output: Path,
    *,
    verify: bool = True,
) -> int:
    """执行打包；成功返回 0，失败返回非 0。"""
    source = source.resolve()
    output = output.expanduser().resolve()

    if not source.is_dir():
        return _fail(f"源码目录不存在：{source}")

    missing = [rel for rel in REQUIRED_FILES if not (source / rel).is_file()]
    if missing:
        print("错误：缺少必需文件，无法打包：", file=sys.stderr)
        for rel in missing:
            print(f"  - {rel}", file=sys.stderr)
        return 1

    output.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="sizheng-quiz-pack-") as tmp:
        staging = Path(tmp) / "staging"
        staging.mkdir()
        shutil.copytree(
            source / "app",
            staging / "app",
            ignore=_ignore_entries,
        )
        (staging / "__main__.py").write_text(MAIN_PY, encoding="utf-8")

        # 先写入同目录临时文件，再原子替换目标，保证重复运行幂等且不残留半成品。
        tmp_target = output.parent / f".{output.name}.tmp-{os.getpid()}"
        try:
            import zipapp

            zipapp.create_archive(
                staging,
                target=tmp_target,
                interpreter="/usr/bin/env python3",
                compressed=True,
            )
            os.chmod(tmp_target, 0o755)
            os.replace(tmp_target, output)
        except Exception as exc:  # noqa: BLE001 - 打包失败统一报错
            try:
                tmp_target.unlink(missing_ok=True)
            except OSError:
                pass
            return _fail(f"生成 zipapp 失败：{exc}")

    os.chmod(output, 0o755)

    with zipfile.ZipFile(output, "r") as archive:
        names = archive.namelist()
    file_count = len([n for n in names if not n.endswith("/")])
    size = output.stat().st_size
    digest = _sha256_of(output)

    print(f"输出路径：{output}")
    print(f"字节数：{size}")
    print(f"sha256：{digest}")
    print(f"包含文件数：{file_count}")

    if verify:
        error = verify_archive(output, names)
        if error:
            return _fail(f"打包后自检失败：{error}")
        print("自检通过：zip 条目完整，--help 返回 0。")

    return 0


def verify_archive(output: Path, names: list[str]) -> str | None:
    """校验 zip 条目与直接运行 `--help`；成功返回 None，失败返回原因。"""
    missing_entries = [entry for entry in EXPECTED_ENTRIES if entry not in names]
    if missing_entries:
        return "zip 中缺少条目：" + ", ".join(missing_entries)

    is_windows = os.name == "nt"
    if not is_windows:
        try:
            mode = output.stat().st_mode
        except OSError as exc:
            return f"无法读取输出文件属性：{exc}"
        if not (mode & stat.S_IXUSR):
            return "输出文件缺少可执行权限"

    # POSIX 可直接执行 zipapp（依赖 shebang 与可执行位）；
    # Windows 没有 shebang/可执行位机制，改用当前解释器运行 zipapp。
    command = (
        [sys.executable, str(output), "--help"]
        if is_windows
        else [str(output), "--help"]
    )
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except subprocess.TimeoutExpired:
        return "运行 --help 超时（10 秒）"
    except OSError as exc:
        return f"无法直接运行输出文件：{exc}"

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        return f"--help 返回码 {proc.returncode}：{detail[:300]}"

    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    lowered = combined.lower()
    if not any(token in lowered for token in ("usage", "help", "用法")):
        return "--help 输出中未找到 usage/help/用法"
    return None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    default_source = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        prog="build_app.py",
        description="把 app/ 打包为单个可执行 Python zipapp（~/Executable/App/sizheng-quiz.app）。",
        epilog=(
            "示例：\n"
            "  python3 scripts/build_app.py\n"
            "  python3 scripts/build_app.py --output /tmp/sizheng-quiz.app\n"
            "  python3 scripts/build_app.py --source . --no-verify"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--output",
        "-o",
        default=DEFAULT_OUTPUT,
        help=f"输出文件路径（默认：{DEFAULT_OUTPUT}）",
    )
    parser.add_argument(
        "--source",
        "-s",
        default=str(default_source),
        help=f"项目根目录，需包含 app/（默认：{default_source}）",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="跳过打包后的 zip 条目与 --help 自检",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    output = Path(os.path.expanduser(args.output))
    return build_app(
        Path(args.source),
        output,
        verify=not args.no_verify,
    )


if __name__ == "__main__":
    raise SystemExit(main())
