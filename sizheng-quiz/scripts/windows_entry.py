#!/usr/bin/env python3
"""sizheng-quiz Windows 单文件可执行程序（PyInstaller）入口包装器。

由 scripts/build_windows.py 作为 PyInstaller 的分析入口（只在冻结成品里生效，
不影响源码直接运行 `python -m app.server`）。职责：

1. 自动打开浏览器：未显式传 ``--no-browser``（且不是 ``--help`` / ``-h`` /
   ``--version``）时，自动给 ``app.server.main()`` 追加 ``--open-browser``。
   若内置服务端尚未实现 ``--open-browser`` / ``--no-browser``（过渡期兼容旧版
   后端），则把这两个包装器参数过滤掉再调用 ``app.server.main()``，避免
   argparse 报未知参数错误。
2. Windows 默认数据目录：未通过 ``--data-dir`` / ``SZ_QUIZ_DATA_DIR`` 指定时，
   默认使用 ``%LOCALAPPDATA%\\sizheng-quiz``（与 `docs/04` 的 Windows 约定一致；
   后端已实现同样逻辑时等价，不冲突）。
3. 调用 ``app.server.main(argv)`` 并把返回码作为进程退出码。
"""

from __future__ import annotations

import inspect
import os
import sys
from pathlib import Path

OPEN_BROWSER_FLAG = "--open-browser"
NO_BROWSER_FLAG = "--no-browser"
INFO_FLAGS = ("-h", "--help", "--version")
DATA_DIR_FLAG = "--data-dir"


def _has_flag(argv: list[str], flag: str) -> bool:
    """argv 中是否出现 flag（支持 ``--flag`` 与 ``--flag=value`` 两种写法）。"""
    prefix = flag + "="
    return any(arg == flag or arg.startswith(prefix) for arg in argv)


def _server_supports_browser_flags(server_module) -> bool:
    """判断内置的 app.server 是否同时支持 --open-browser 与 --no-browser。"""
    builder = getattr(server_module, "_build_parser", None)
    if callable(builder):
        try:
            parser = builder()
        except Exception:  # noqa: BLE001 - 解析器构建失败时退回源码检测
            parser = None
        if parser is not None:
            options: set[str] = set()
            for action in getattr(parser, "_actions", ()) or ():
                options.update(getattr(action, "option_strings", ()) or ())
            if options:
                return OPEN_BROWSER_FLAG in options and NO_BROWSER_FLAG in options
    # 兜底：解析器被重构/冻结后无源码时返回 False（按旧后端处理，只影响自动开浏览器）。
    try:
        source = inspect.getsource(server_module)
    except (OSError, TypeError):
        return False
    return OPEN_BROWSER_FLAG in source and NO_BROWSER_FLAG in source


def prepare_argv(argv, server_module) -> list[str]:
    """整理传给 app.server.main() 的参数列表。"""
    prepared = list(argv)
    info_requested = any(arg in INFO_FLAGS for arg in prepared)
    supported = _server_supports_browser_flags(server_module)

    if supported:
        if (
            not info_requested
            and not _has_flag(prepared, NO_BROWSER_FLAG)
            and not _has_flag(prepared, OPEN_BROWSER_FLAG)
        ):
            prepared.append(OPEN_BROWSER_FLAG)
    else:
        # 兼容尚未实现浏览器开关的后端：吞掉包装器自己的参数，不影响其它 CLI 参数。
        prepared = [
            arg
            for arg in prepared
            if arg not in (OPEN_BROWSER_FLAG, NO_BROWSER_FLAG)
        ]
    return prepared


def default_windows_data_dir() -> str | None:
    """返回 Windows 默认数据目录 %LOCALAPPDATA%\\sizheng-quiz-v3；非 Windows 返回 None。

    与旧版（%LOCALAPPDATA%\\sizheng-quiz）分开，保证新旧程序互不干扰。
    """
    if os.name != "nt":
        return None
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        return None
    return os.path.join(local_app_data, "sizheng-quiz-v3")


def prepare_environment(argv, environ=None) -> None:
    """未显式指定 --data-dir / SZ_QUIZ_DATA_DIR / XDG_DATA_HOME 时，Windows 默认数据目录落到 %LOCALAPPDATA%。"""
    env = os.environ if environ is None else environ
    if _has_flag(list(argv), DATA_DIR_FLAG):
        return
    if env.get("SZ_QUIZ_DATA_DIR") or env.get("XDG_DATA_HOME"):
        return
    data_dir = default_windows_data_dir()
    if data_dir:
        env["SZ_QUIZ_DATA_DIR"] = data_dir


def _ensure_app_importable() -> None:
    """冻结环境里 app 由 PyInstaller 提供；直接 `py scripts/windows_entry.py` 开发运行时补上仓库根。"""
    try:
        import app  # noqa: F401
    except ImportError:
        repo_root = str(Path(__file__).resolve().parent.parent)
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)


def main(argv=None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    _ensure_app_importable()
    from app import server  # 延迟导入：PyInstaller 从这里收集 app.* 模块

    prepared = prepare_argv(argv, server)
    prepare_environment(prepared)
    return server.main(prepared)


if __name__ == "__main__":
    raise SystemExit(main())
