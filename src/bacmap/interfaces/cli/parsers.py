"""CLI 子命令组注册辅助。

约定：调用命令组但不带子命令（``bacmap``、``bacmap task``、``bacmap start`` …）
等价于在该层加 ``-h``——打印本层帮助并以 0 退出，而不是抛 usage 错误退出 2。
只有真正"参数不合法"（未知子命令、缺必填选项）才继续由 argparse 报错。
"""

from __future__ import annotations

import argparse
import functools
from typing import Any


def _print_help(parser: argparse.ArgumentParser, _args: argparse.Namespace) -> None:
    parser.print_help()


def add_subcommands(
    parser: argparse.ArgumentParser,
    *,
    dest: str,
    metavar: str | None = None,
) -> Any:
    """在 ``parser`` 下注册子命令组，省略子命令时打印本层帮助。

    返回 argparse 的 ``_SubParsersAction``（供 ``.add_parser()`` 使用）；
    子命令解析成功时其自身的 ``set_defaults(func=...)`` 会覆盖本层的帮助默认值。
    """
    sub = parser.add_subparsers(dest=dest, metavar=metavar)
    parser.set_defaults(func=functools.partial(_print_help, parser))
    return sub
