"""命令行配置、错误和 JSON 报告的共用处理。"""

import argparse
import json
from pathlib import Path
import sys


DEFAULT_PIPELINE_CONFIG = Path("config/pipeline.yaml")


def add_pipeline_config_argument(parser: argparse.ArgumentParser) -> None:
    """注册解析和清洗共用的可选 YAML 路径。"""
    parser.add_argument("--config", type=Path, default=DEFAULT_PIPELINE_CONFIG,
                        help="可选的流水线 YAML 配置（默认：%(default)s）")


def load_pipeline_config(path: Path) -> dict:
    """读取 UTF-8 YAML 映射，允许配置文件缺失或内容为空。"""
    if not path.exists():
        return {}
    import yaml

    try:
        values = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise ValueError(
            f"Invalid pipeline configuration ({type(exc).__name__})") from exc
    return config_mapping(values, "pipeline config")


def config_mapping(value: object, location: str) -> dict:
    """校验配置节，允许 YAML null 表示空节。"""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{location}: expected a YAML mapping")
    return value


def report_cli_error(message: str | Exception, *, exit_code: int) -> int:
    """将诊断写到标准错误并返回调用入口的约定退出码。"""
    if isinstance(message, Exception):
        message = f"Operation failed ({type(message).__name__})"
    print(f"ERROR: {message}", file=sys.stderr)
    return exit_code


def write_json_report(path: Path, report: dict[str, object]) -> None:
    """按评测 CLI 的格式写 UTF-8 JSON 报告，按需创建父目录。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
