"""只读检查 Wiki 的元数据、图件和零件标号引用。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

from PIL import Image
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from qy_rag.parsing.markdown_parser import (
    UNVERIFIED_WIKI_STATUS,
    VERIFIED_WIKI_STATUS,
    parse_frontmatter,
)


_PART_REF_RE = re.compile(r"\[([A-Za-z0-9._-]+)#([A-Za-z0-9._-]+)\]")
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")


def _check_image_file(data_dir: Path, ref: str) -> str | None:
    raw = Path(ref.strip())
    path = raw if raw.is_absolute() else (data_dir / raw)
    if not path.is_file():
        return f"图片文件不存在: {path}"
    if path.stat().st_size <= 0:
        return f"图片文件为空 (0 bytes): {path}"
    try:
        with Image.open(path) as img:
            img.verify()
    except Exception as exc:  # noqa: BLE001
        return f"图片解码失败: {path} ({exc!r})"
    return None


def _extract_parts_table_keys(body: str) -> set[tuple[str, str]]:
    """从 '## 爆炸图标号对照表' 下方的 Markdown 表格提取 (图号, 图位标号) 集合。"""
    keys: set[tuple[str, str]] = set()
    in_section = False
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            in_section = "爆炸图标号对照表" in stripped
            continue
        if not in_section or not stripped.startswith("|"):
            continue
        cells = [c.strip().strip("`") for c in stripped.strip("|").split("|")]
        if len(cells) < 2:
            continue
        if cells[0] in ("图号", "标号") or all(set(c) <= {"-", ":"} for c in cells[:2]):
            continue
        keys.add((cells[0], cells[1]))
    return keys


def validate_wiki_file(
    wiki_path: Path,
    *,
    data_dir: Path,
) -> list[str]:
    """校验单条 Wiki，返回错误列表（空列表表示全部通过）。"""
    errors: list[str] = []
    if not wiki_path.is_file():
        return [f"Wiki 文件不存在: {wiki_path}"]
    try:
        meta, body, _ = parse_frontmatter(wiki_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return [f"无法读取 Wiki Frontmatter: {exc}"]
    if not meta:
        return ["缺少合法的 YAML Frontmatter"]

    for field in ("wiki_id", "title", "category", "status"):
        if not str(meta.get(field) or "").strip():
            errors.append(f"缺少必填字段: {field}")

    models = meta.get("models")
    if not models or (isinstance(models, list) and not any(str(m).strip() for m in models)):
        errors.append("缺少必填字段: models（至少包含 1 个适用机型或通用）")

    status = str(meta.get("status") or "").strip().lower()
    if status not in (UNVERIFIED_WIKI_STATUS, VERIFIED_WIKI_STATUS):
        errors.append(f"非法 status 值: {status!r}（仅允许 unverified | verified）")

    # 校验 linked_diagrams 资产存在性与可解码性
    diagrams = meta.get("linked_diagrams") or []
    if not isinstance(diagrams, list):
        errors.append("linked_diagrams 必须为列表")
    else:
        for idx, item in enumerate(diagrams, 1):
            if not isinstance(item, dict):
                errors.append(f"linked_diagrams[{idx}] 必须为对象")
                continue
            for req in ("diagram_code", "doc_id", "asset_ref"):
                if not str(item.get(req) or "").strip():
                    errors.append(f"linked_diagrams[{idx}] 缺少必填字段: {req}")
            page_no = item.get("page_no")
            if not isinstance(page_no, int) or page_no < 1:
                errors.append(f"linked_diagrams[{idx}] 的 page_no 必须为 >=1 的整数")
            asset_ref = str(item.get("asset_ref") or "").strip()
            if asset_ref:
                img_err = _check_image_file(data_dir, asset_ref)
                if img_err:
                    errors.append(f"linked_diagrams[{idx}] {img_err}")

    # 校验正文 [图号#标号] 是否在爆炸图标号对照表中有记录
    table_keys = _extract_parts_table_keys(body)
    for diagram_code, callout_no in _PART_REF_RE.findall(body):
        if (diagram_code, callout_no) not in table_keys:
            errors.append(
                f"正文引用 [{diagram_code}#{callout_no}] 在 '## 爆炸图标号对照表' 中无对应记录"
            )

    # 校验正文 Markdown 图片
    for raw_src in _MD_IMAGE_RE.findall(body):
        src = raw_src.strip()
        if "://" in src:
            continue
        img_err = _check_image_file(data_dir, src)
        if img_err:
            errors.append(f"正文图片校验失败: {img_err}")

    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读检查 Wiki 文件")
    parser.add_argument("wiki_path", type=Path, help="目标 Wiki Markdown 文件路径")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    errors = validate_wiki_file(args.wiki_path, data_dir=args.data_dir)

    payload = {
        "action": "validate",
        "wiki_path": str(args.wiki_path),
        "passed": len(errors) == 0,
        "error_count": len(errors),
        "errors": errors,
    }
    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        status_str = "PASS" if not errors else "FAIL"
        print(f"[{status_str}] validate -> {args.wiki_path} (errors={len(errors)})")
        for err in errors:
            print(f"  - {err}")
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
