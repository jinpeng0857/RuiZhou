"""共享活动 Gold 的定位、读取和样本身份校验。"""
from __future__ import annotations

import argparse
import json
from collections.abc import Mapping
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _validate_relative_path(value: str) -> str:
    if not value or "\\" in value or value.startswith("/"):
        raise ValueError("paths must be non-empty relative POSIX paths")
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("paths cannot contain empty, '.' or '..' segments")
    if len(value) >= 2 and value[1] == ":":
        raise ValueError("absolute drive paths are not allowed")
    return value


class SourcePdfBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    page_count: int = Field(ge=1)

    _path = field_validator("path")(_validate_relative_path)


_GOLD_RELATIVE_PATH = Path("data/evaluation/preprocessing_gold/gold_set.json")


class MissingGoldModuleError(ValueError):
    """活动 Gold 未提供指定模块的标注。"""


def active_gold_path(project_root: Path | None = None) -> Path:
    """返回仓库中的唯一活动前处理 Gold 路径。"""
    return (project_root or Path.cwd()) / _GOLD_RELATIVE_PATH


def add_sample_id_argument(parser: argparse.ArgumentParser) -> None:
    """为独立评估器添加模块样本选择参数。"""
    parser.add_argument("--sample-id", required=True, help="活动 Gold 中的模块样本 ID")


def load_gold_document(path: Path, doc_id: str) -> Mapping[str, object]:
    """从共享文档目录读取唯一 PDF 身份记录。"""
    return load_gold_document_from_payload(_read_json_object(path), doc_id)


def list_gold_samples(
    path: Path,
    module_name: str,
    doc_id: str | None = None,
    *,
    include_superseded: bool = False,
) -> list[Mapping[str, object]]:
    """按共享 doc_id 列出模块样本；默认只返回活动标注。"""
    payload = _read_json_object(path)
    samples = _read_module_samples(payload, module_name)
    matching = [sample for sample in samples
                if (doc_id is None or sample.get("doc_id") == doc_id)
                and (include_superseded or sample.get("annotation_status") != "superseded")]
    return [_attach_document_source(payload, sample, module_name == "assets")
            for sample in matching]


def load_gold_sample(
    path: Path,
    module_name: str,
    sample_id: str,
    *,
    doc_id: str | None = None,
) -> Mapping[str, object]:
    """按模块与 sample_id 读取唯一活动样本并绑定共享 PDF 身份。"""
    payload = _read_json_object(path)
    try:
        samples = _read_module_samples(payload, module_name)
    except MissingGoldModuleError as exc:
        raise MissingGoldModuleError(
            f"{exc}; 请求的 sample_id 为 {sample_id!r}"
        ) from exc
    matches = [sample for sample in samples
               if sample["sample_id"] == sample_id
               and sample.get("annotation_status") != "superseded"
               and (doc_id is None or sample.get("doc_id") == doc_id)]
    if len(matches) != 1:
        raise ValueError(
            f"活动 Gold 中 module_gold.{module_name} 的 sample_id {sample_id!r} "
            f"匹配到 {len(matches)} 条活动记录；要求恰好一条"
        )
    return _attach_document_source(payload, matches[0], module_name == "assets")


def without_gold_metadata(sample: Mapping[str, object]) -> dict[str, object]:
    """移除调度身份字段，留下模块评分 schema 所需的标注。"""
    return {key: value for key, value in sample.items()
            if key not in {"sample_id", "annotation_status", "source_pdf"}}


def _attach_document_source(
    gold_set: Mapping[str, object], sample: Mapping[str, object],
    include_source: bool,
) -> Mapping[str, object]:
    doc_id = sample.get("doc_id")
    documents = gold_set.get("documents")
    if not isinstance(documents, list):
        return sample
    if not isinstance(doc_id, str):
        raise ValueError("活动 Gold 样本 doc_id 必须是非空字符串")
    document = load_gold_document_from_payload(gold_set, doc_id)
    source_pdf = document["source_pdf"]
    bound = dict(sample)
    if include_source and isinstance(source_pdf, Mapping):
        if "source_pdf_path" in source_pdf:
            bound["source_pdf_path"] = source_pdf["source_pdf_path"]
        elif "path" in source_pdf:
            bound["source_pdf_path"] = source_pdf["path"]
        if "source_pdf_sha256" in source_pdf:
            bound["source_pdf_sha256"] = source_pdf["source_pdf_sha256"]
        elif "sha256" in source_pdf:
            bound["source_pdf_sha256"] = source_pdf["sha256"]
    return bound


def load_gold_document_from_payload(
    gold_set: Mapping[str, object], doc_id: str,
) -> Mapping[str, object]:
    documents = gold_set.get("documents")
    if not isinstance(documents, list):
        raise ValueError("活动 Gold 必须包含 documents 数组")
    matches = [row for row in documents
               if isinstance(row, Mapping) and row.get("doc_id") == doc_id]
    if len(matches) != 1:
        raise ValueError(f"活动 Gold 中 doc_id {doc_id!r} 匹配到 {len(matches)} 条文档记录")
    source_pdf = matches[0].get("source_pdf")
    if not isinstance(source_pdf, Mapping):
        raise ValueError(f"活动 Gold 文档 {doc_id!r} 缺少 source_pdf 对象")
    SourcePdfBinding.model_validate(source_pdf)
    return matches[0]


def _read_module_samples(
    gold_set: Mapping[str, object], module_name: str,
) -> list[Mapping[str, object]]:
    module_gold = gold_set.get("module_gold")
    if not isinstance(module_gold, Mapping):
        raise ValueError("活动 Gold 必须包含 module_gold 对象")
    module = module_gold.get(module_name)
    if not isinstance(module, Mapping):
        raise MissingGoldModuleError(f"活动 Gold 缺少 module_gold.{module_name} 模块标注")
    samples = module.get("samples")
    if not isinstance(samples, list):
        raise ValueError(f"module_gold.{module_name}.samples 必须是数组")
    valid_samples = []
    sample_ids = set()
    for sample in samples:
        if not isinstance(sample, Mapping):
            raise ValueError(f"module_gold.{module_name}.samples 每条记录必须是对象")
        sample_id = sample.get("sample_id")
        if not isinstance(sample_id, str) or not sample_id.strip():
            raise ValueError(f"module_gold.{module_name}.samples sample_id 必须是非空字符串")
        if sample_id in sample_ids:
            raise ValueError(f"module_gold.{module_name}.samples 中 sample_id {sample_id!r} 重复")
        sample_ids.add(sample_id)
        status = sample.get("annotation_status", "active")
        if not isinstance(status, str) or status not in {"active", "candidate", "superseded"}:
            raise ValueError(f"Gold 样本 {sample_id!r} 的 annotation_status 无效: {status!r}")
        valid_samples.append(sample)
    return valid_samples


def _read_json_object(path: Path) -> Mapping[str, object]:
    if not path.is_file():
        raise FileNotFoundError(f"活动 Gold 文件不存在: {path}")
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, Mapping):
        raise ValueError(f"活动 Gold JSON 根节点必须是对象: {path}")
    return payload
