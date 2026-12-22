#!/usr/bin/env python3
"""把源代码仓库 + AGENT.md 打包成单个 ZIP 文件（默认 ~/Executable/App/sizheng-quiz-src.zip）。

用法：
    python3 scripts/pack_source.py
    python3 scripts/pack_source.py --output /path/to/out.zip
    python3 scripts/pack_source.py --source /path/to/repo --top sizheng-quiz

仅标准库；归档内顶层目录为 sizheng-quiz/（含 AGENT.md、README.md、app/、scripts/、
tests/、docs/、run.sh、.gitignore 等），排除 .git、缓存、运行期数据（*.db / *.log / *.pid / *.tmp）。
输出确定性：文件排序、固定时间戳（2026-01-01），相同输入产生相同字节。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import zipfile
from pathlib import Path

FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)
EXCLUDE_DIRS = {".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "stage", "node_modules"}
EXCLUDE_SUFFIXES = (".pyc", ".pyo", ".log", ".pid", ".tmp", ".swp", ".swo", "~")
EXCLUDE_NAMES = {"quiz.db", "quiz.db-wal", "quiz.db-shm", ".DS_Store"}
REQUIRED = [
    "AGENT.md",
    "README.md",
    "app/server.py",
    "app/data/questions.json",
    "app/data/questions_history.json",
    "app/static/index.html",
    "run.sh",
]


def default_repo() -> Path:
    return Path(__file__).resolve().parent.parent


def iter_files(source: Path):
    for root, dirs, files in os.walk(source):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDE_DIRS)
        for name in sorted(files):
            if name in EXCLUDE_NAMES or name.endswith(EXCLUDE_SUFFIXES):
                continue
            p = Path(root) / name
            rel = p.relative_to(source).as_posix()
            yield rel, p


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="把 sizheng-quiz 源代码 + AGENT.md 打包成单个 ZIP 文件（默认 ~/Executable/App/sizheng-quiz-src.zip）"
    )
    parser.add_argument(
        "--output", "-o",
        default=str(Path.home() / "Executable" / "App" / "sizheng-quiz-src.zip"),
        help="输出 ZIP 路径（默认 ~/Executable/App/sizheng-quiz-src.zip）",
    )
    parser.add_argument("--source", "-s", default=str(default_repo()), help="源码仓库根目录（默认脚本所在仓库）")
    parser.add_argument("--top", default="sizheng-quiz", help="归档内顶层目录名（默认 sizheng-quiz）")
    args = parser.parse_args(argv)

    source = Path(args.source).expanduser().resolve()
    output = Path(args.output).expanduser().resolve()
    if not source.is_dir():
        print(f"错误：源码目录不存在：{source}", file=sys.stderr)
        return 1

    missing = [r for r in REQUIRED if not (source / r).is_file()]
    if missing:
        print("错误：缺少必需文件：" + ", ".join(missing), file=sys.stderr)
        return 1

    top = args.top.strip("/") or "sizheng-quiz"
    files = list(iter_files(source))
    if not any(rel == "AGENT.md" for rel, _ in files):
        print("错误：AGENT.md 不在归档列表中", file=sys.stderr)
        return 1

    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_name(output.name + ".tmp")
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            for rel, p in files:
                if output == p or tmp == p:
                    continue
                info = zipfile.ZipInfo(f"{top}/{rel}", date_time=FIXED_ZIP_TIME)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = (0o644 & 0xFFFF) << 16
                if os.access(p, os.X_OK) and p.suffix in (".sh", ".py", ".app"):
                    info.external_attr = (0o755 & 0xFFFF) << 16
                zf.writestr(info, p.read_bytes())
        with zipfile.ZipFile(tmp) as zf:
            bad = zf.testzip()
            names = zf.namelist()
        if bad is not None:
            raise RuntimeError(f"zip 自检失败：{bad}")
        os.replace(tmp, output)
    except BaseException as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        print(f"错误：打包失败：{exc}", file=sys.stderr)
        return 1

    data = output.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    print(f"输出路径：{output}")
    print(f"文件数：{len(names)}（{len(files)} 个源文件）")
    print(f"字节数：{len(data)}")
    print(f"sha256：{sha}")
    print("包含：top dir = " + top + "/ ，AGENT.md = " + ("yes" if any(n == top + "/AGENT.md" for n in names) else "NO"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
