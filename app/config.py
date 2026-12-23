"""启动配置：CLI 使用显式根范围，服务使用 SQLite 中经本机确认的多根授权。"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import math
import os
from pathlib import Path
import tomllib
from typing import Sequence

from app.paths import checked_directory, validate_data_root


PROJECT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_FILE = PROJECT_DIR / "config.local.toml"


@dataclass(frozen=True, slots=True)
class Settings:
    DATA_DIR: Path = PROJECT_DIR / "data"
    ROOT_PATH: Path | None = None
    CLOUD_ENABLED: bool = False
    MODEL_PROVIDER: str = "mock"
    WRITE_ENABLED: bool = False
    MAX_FILES: int = 500
    MAX_PDF_PAGES: int = 200
    MAX_TEXT_CHARS: int = 200_000
    MAX_CHUNKS: int = 20_000
    MAX_DOCX_UNCOMPRESSED_MIB: int = 64
    PARSE_TIMEOUT_SECONDS: float = 30
    AUTO_UPDATE_ENABLED: bool = True
    LIGHT_SCAN_SECONDS: float = 30
    FULL_VERIFY_SECONDS: float = 86400
    STABLE_SAMPLE_SECONDS: float = 2
    # 仅由服务入口设置；CLI 默认仍受本次 ROOT_PATH 约束，不从 TOML 接收此开关。
    USE_SAVED_ROOTS: bool = False

# 按指定基准目录解析配置路径，并检查目录及祖先是否合规。
def _directory(value: object, base: Path, name: str, *, required: bool) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty directory path")
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = base / path
    return checked_directory(path, must_exist=required)


# 合并默认值、本机 TOML 与 CLI 授权，校验后生成启动配置。
# TOML 相对路径按配置文件目录解释，CLI 相对路径按工作目录解释；网页不能提交路径授权。
def load_settings(argv: Sequence[str] = (), *, service: bool = False) -> Settings:
    # 1. 解析配置文件与根授权参数；未显式指定配置时只尝试默认本机配置。
    parser = argparse.ArgumentParser(description="FileMindDemo configuration")
    parser.add_argument("--config", type=Path, help="Local TOML configuration")
    parser.add_argument("--root-path", help="Locally authorize a filesystem root")
    args = parser.parse_args(argv)
    config_file = (args.config or DEFAULT_CONFIG_FILE).expanduser().resolve()
    values = {}
    if args.config is not None or config_file.exists():
        with config_file.open("rb") as source:
            values = tomllib.load(source)

    allowed = set(Settings.__dataclass_fields__) - {'USE_SAVED_ROOTS'}
    # 2. 拒绝未知字段和错误类型，检查文件数上限与模型、云开关的组合。
    unknown = values.keys() - allowed
    if unknown:
        raise ValueError(f"Unknown configuration keys: {', '.join(sorted(unknown))}")
    for name in ("CLOUD_ENABLED", "WRITE_ENABLED", "AUTO_UPDATE_ENABLED"):
        if name in values and type(values[name]) is not bool:
            raise ValueError(f"{name} must be a boolean")
    for name in ('MAX_FILES', 'MAX_PDF_PAGES', 'MAX_TEXT_CHARS', 'MAX_CHUNKS',
                 'MAX_DOCX_UNCOMPRESSED_MIB'):
        value = values.get(name, Settings.__dataclass_fields__[name].default)
        if type(value) is not int or value <= 0:
            raise ValueError(f'{name} must be a positive integer')
    timeout = values.get('PARSE_TIMEOUT_SECONDS', 30)
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or timeout <= 0):
        raise ValueError('PARSE_TIMEOUT_SECONDS must be a finite positive number')
    for name in ('LIGHT_SCAN_SECONDS', 'FULL_VERIFY_SECONDS', 'STABLE_SAMPLE_SECONDS'):
        value = values.get(name, Settings.__dataclass_fields__[name].default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError(f'{name} must be a finite positive number')
    provider = values.get("MODEL_PROVIDER", "mock")
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError("MODEL_PROVIDER must be a non-empty string")
    if not values.get("CLOUD_ENABLED", False) and provider != "mock":
        raise ValueError("Only MODEL_PROVIDER=mock is supported when cloud is disabled")
    # 3. 按配置文件所在目录解析 TOML 路径，再用 CLI 根授权覆盖 TOML 的根设置。
    if "DATA_DIR" in values:
        values["DATA_DIR"] = _directory(values["DATA_DIR"], config_file.parent, "DATA_DIR", required=False)
    if "ROOT_PATH" in values:
        if service:
            if not isinstance(values['ROOT_PATH'], str) or not values['ROOT_PATH'].strip():
                raise ValueError('ROOT_PATH must be a non-empty directory path')
            # 服务只把旧配置当位置提示；丢失、权限或链接异常留给根级诊断，不全局退出。
            # 此处不授予访问权：真正授权来自 SQLite，使用时仍逐层拒绝链接/设备异常。
            legacy = Path(values['ROOT_PATH']).expanduser()
            values['ROOT_PATH'] = Path(os.path.abspath(legacy if legacy.is_absolute() else config_file.parent / legacy))
        else:
            values['ROOT_PATH'] = _directory(values['ROOT_PATH'], config_file.parent, 'ROOT_PATH', required=True)
    if args.root_path is not None:
        values["ROOT_PATH"] = _directory(args.root_path, Path.cwd(), "ROOT_PATH", required=True)
    configuration = Settings(**values)
    # 4. 构造最终配置并验证应用数据位于资料根外，不在加载时创建数据库或扫描资料。
    if configuration.ROOT_PATH is not None:
        if service:
            if configuration.DATA_DIR.is_relative_to(configuration.ROOT_PATH):
                raise ValueError('DATA_DIR must be outside ROOT_PATH')
        else:
            validate_data_root(configuration.DATA_DIR, configuration.ROOT_PATH)
    if service and args.root_path is None:
        from dataclasses import replace
        configuration = replace(configuration, USE_SAVED_ROOTS=True)
    return configuration


# 保存不可变启动配置快照；网页处理器不能通过查询参数、请求体或上传文件重新加载根授权。
settings = load_settings(service=True)
DATA_DIR = settings.DATA_DIR
ROOT_PATH = settings.ROOT_PATH
CLOUD_ENABLED = settings.CLOUD_ENABLED
MODEL_PROVIDER = settings.MODEL_PROVIDER
WRITE_ENABLED = settings.WRITE_ENABLED
MAX_FILES = settings.MAX_FILES
