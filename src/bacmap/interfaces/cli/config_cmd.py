"""``bacmap config``：配置模板初始化与路径诊断。"""

from __future__ import annotations

import argparse
import contextlib
import os
import tempfile
from pathlib import Path
from typing import Any

from bacmap.interfaces.cli.parsers import add_subcommands
from bacmap.interfaces.cli.terminal import safe_print, safe_print_json
from bacmap.interfaces.i18n import T


def _template_path() -> Path:
    packaged = Path(__file__).resolve().parents[2] / "config.example.toml"
    if packaged.is_file():
        return packaged
    # 源码树布局：configs/config.example.toml（v0.1.4 起模板集中在 configs/）
    return Path(__file__).resolve().parents[4] / "configs" / "config.example.toml"


def _xdg_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base).expanduser() if base else Path.home() / ".config"
    return root / "bacmap" / "config.toml"


def _destination(args: argparse.Namespace) -> Path:
    if args.user:
        return _xdg_path()
    if args.project:
        return Path.cwd() / "config.toml"
    return Path(args.home).expanduser() / "config.toml"


def _emit(data: Any, as_json: bool) -> None:
    if as_json:
        safe_print_json(data, indent=2)
    else:
        safe_print(data)


def config_init(args: argparse.Namespace) -> None:
    dest = _destination(args)
    template = _template_path()
    if not template.is_file():
        raise SystemExit(T(f"template missing: {template}", f"模板缺失：{template}"))
    if dest.is_symlink():
        raise SystemExit(
            T(
                f"refusing to write config through a symlink: {dest}",
                f"拒绝经符号链接写入配置：{dest}",
            )
        )
    if dest.exists() and dest.is_dir():
        raise SystemExit(
            T(
                f"config destination is a directory: {dest}",
                f"配置目标路径是目录：{dest}",
            )
        )
    if dest.exists() and not args.force:
        raise SystemExit(
            T(
                f"config already exists: {dest} (use --force to overwrite)",
                f"配置已存在：{dest}（覆盖请加 --force）",
            )
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    content = template.read_bytes()
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    if args.json:
        _emit(
            {
                "created": str(dest),
                "template": str(template),
                "usage": (
                    f'export BACMAP_CONFIG="{dest}"' if args.project else "automatic"
                ),
            },
            True,
        )
        return
    safe_print(T(f"Created {dest}", f"已创建 {dest}"))
    if args.project:
        safe_print(
            T(
                f'set before use: export BACMAP_CONFIG="{dest}"',
                f'使用前设置：export BACMAP_CONFIG="{dest}"',
            )
        )
    elif args.user:
        safe_print(
            T(
                "This path takes effect automatically when BACMAP_CONFIG is unset"
                " and $BACMAP_HOME/config.toml does not exist.",
                "该路径会在未设置 BACMAP_CONFIG 且 $BACMAP_HOME/config.toml 不存在时自动生效。",
            )
        )
    else:
        safe_print(
            T(
                "bacmap reads this path automatically;"
                " use BACMAP_CONFIG to point to another file explicitly.",
                "bacmap 会自动读取该路径；也可用 BACMAP_CONFIG 显式指定其他文件。",
            )
        )


def config_path_cmd(args: argparse.Namespace) -> None:
    from bacmap.config import config_path

    active = config_path(args.home)
    if args.json:
        _emit(
            {
                "path": str(active),
                "exists": active.is_file(),
                "template": str(_template_path()),
                "bacmap_config_env": os.environ.get("BACMAP_CONFIG", ""),
            },
            True,
        )
    else:
        state = (
            T("exists", "存在")
            if active.is_file()
            else T("not found (using defaults)", "不存在（使用默认值）")
        )
        safe_print(f"{active}  {state}")
        safe_print(T(f"template: {_template_path()}", f"模板：{_template_path()}"))


def add_parser(sub: Any, add_home: Any, add_json: Any) -> None:
    p = sub.add_parser("config", help=T("config template and paths", "配置模板与路径"))
    s = add_subcommands(p, dest="config_command")

    init = s.add_parser(
        "init",
        help=T("create config.toml from template", "从模板创建 config.toml"),
    )
    location = init.add_mutually_exclusive_group()
    location.add_argument(
        "--user", action="store_true",
        help=T(
            "write to the XDG config directory (default ~/.config/bacmap/config.toml)",
            "写入 XDG 配置目录（默认 ~/.config/bacmap/config.toml）",
        ),
    )
    location.add_argument(
        "--project", action="store_true",
        help=T(
            "write config.toml in the current directory (gitignored in a source checkout)",
            "写入当前目录 config.toml（源码检出中已被 gitignore）",
        ),
    )
    init.add_argument(
        "--force", action="store_true",
        help=T("overwrite an existing file", "覆盖已有文件"),
    )
    add_home(init)
    add_json(init)
    init.set_defaults(func=config_init)

    path = s.add_parser("path", help=T("show the active config file", "显示当前生效的配置文件"))
    add_home(path)
    add_json(path)
    path.set_defaults(func=config_path_cmd)
