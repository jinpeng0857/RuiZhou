"""售后工单本地脱敏、清洗过滤与 Wiki 生成脚本（支持 .xlsx / .csv，纯本地运行不联网）。

默认删除列：工单编号、工单创建时间、工单创建方式、服务方式、服务师傅。
清洗规则：
  1. 检修保养类：独立归入“检修保养”分组，不过滤。
  2. 非故障类（装机、培训、更新软件、试刀、回访等）：过滤并写入 *_filtered.xlsx 供抽查。
  3. 信息不全（缺有效处理方式、缺故障描述、纯换件复读无现象）：过滤并写入 *_filtered.xlsx。
  4. 文本轻量清洗（去多余空白与连续重复词）+ 精确去重并统计出现次数。

示例：
    python -B scripts/process_work_orders.py input.xlsx
    python -B scripts/process_work_orders.py input.xlsx --to-wiki data/source_documents/wiki/aftersales.md
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import csv
from pathlib import Path
import re
import sys

from openpyxl import Workbook, load_workbook
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from qy_rag.parsing.markdown_parser import UNVERIFIED_WIKI_STATUS, is_verified_markdown

DEFAULT_DROP_COLUMNS = (
    "工单编号",
    "工单创建时间",
    "工单创建方式",
    "服务方式",
    "服务师傅",
)

MAINTENANCE_KEYWORDS = (
    "检修保养",
    "常规保养",
    "定期保养",
    "设备保养",
    "维护保养",
)

NON_FAULT_KEYWORDS = (
    "培训",
    "新机安装",
    "安装新机",
    "新设备安装",
    "新产品安装",
    "安装机器",
    "装机",
    "看场地",
    "测量场地",
    "更换垫板",
    "换垫板",
    "移机",
    "搬迁",
    "回访",
    "巡检",
    "更新软件",
    "软件升级",
    "测试新刀",
    "试刀",
    "打样",
    "演示",
)

FAULT_EXEMPTION_KEYWORDS = (
    "报警",
    "报错",
    "烧坏",
    "烧了",
    "断路",
    "短路",
    "卡响",
    "异响",
    "不复位",
    "不吸风",
    "错位",
    "打转",
    "卡死",
    "故障",
    "失灵",
    "不亮",
    "黑屏",
    "黑格",
    "死机",
    "漏气",
    "断刀",
    "切不断",
)

PLACEHOLDER_VALUES = frozenset({
    "", "无", "无。", "/", "-", "--", "暂无", "不详", "正常", "已完成", "已处理", "同上",
})

_DUP_WORD_RE = re.compile(r"([\u4e00-\u9fff]{2,4})\1+")
_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\s]+')
_MODEL_BRACKET_RE = re.compile(r"[（(].*$")


def _normalize_base_model(model: str) -> str:
    """归一化设备基础型号：去除括号备注与“机型”后缀、统一大写，空值归入“未标注机型”。"""
    cleaned = _MODEL_BRACKET_RE.sub("", model.strip()).strip()
    if cleaned.endswith("机型"):
        cleaned = cleaned[:-2].strip()
    cleaned = cleaned.strip("-_/")
    return cleaned.upper() if cleaned else "未标注机型"


def _safe_filename(name: str) -> str:
    cleaned = _UNSAFE_FILENAME_RE.sub("_", name.strip()).strip("._")
    return (cleaned or "unknown_model")[:60]


def _norm_cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _clean_text(text: str) -> str:
    compact = " ".join(text.split())
    return _DUP_WORD_RE.sub(r"\1", compact)


def _norm_header(name: str) -> str:
    return "".join(name.split())


def _is_empty_val(text: str) -> bool:
    return _norm_header(text) in PLACEHOLDER_VALUES


def _find_header_row(non_empty: list[list[str]], drop_set: set[str]) -> int:
    known = drop_set | {"客户描述及要求", "设备型号", "现场检查", "处理方式", "更换配件"}
    for idx, row in enumerate(non_empty[:10]):
        if any(_norm_header(cell) in known for cell in row):
            return idx
    return 0


def _read_rows(path: Path, drop_set: set[str]) -> tuple[list[str], list[list[str]], int]:
    suffix = path.suffix.lower()
    if suffix == ".xlsx":
        wb = load_workbook(str(path), data_only=True)
        try:
            ws = wb.active
            all_rows = [[_norm_cell(cell) for cell in row] for row in ws.iter_rows(values_only=True)]
        finally:
            wb.close()
    elif suffix == ".csv":
        raw_bytes = path.read_bytes()
        text = None
        for enc in ("utf-8-sig", "utf-8", "gb18030"):
            try:
                text = raw_bytes.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            raise ValueError(f"无法识别 CSV 编码：{path}")
        all_rows = [[_norm_cell(c) for c in row] for row in csv.reader(text.splitlines())]
    else:
        raise ValueError(f"仅支持 .xlsx 或 .csv 输入，当前为：{path.suffix}")

    non_empty = [r for r in all_rows if any(r)]
    if not non_empty:
        return [], [], 0
    header_idx = _find_header_row(non_empty, drop_set)
    return non_empty[header_idx], non_empty[header_idx + 1 :], header_idx + 1


def _write_rows(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    suffix = path.suffix.lower()
    if suffix == ".xlsx":
        wb = Workbook()
        ws = wb.active
        ws.append(headers)
        for row in rows:
            ws.append(row)
        wb.save(str(path))
    elif suffix == ".csv":
        with path.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(headers)
            writer.writerows(rows)
    else:
        raise ValueError(f"仅支持 .xlsx 或 .csv 输出，当前为：{path.suffix}")


def _classify_row(col_idx: dict[str, int], row: list[str]) -> tuple[str, str]:
    def _get(col: str) -> str:
        i = col_idx.get(col)
        return row[i] if i is not None and i < len(row) else ""

    desc = _get("客户描述及要求")
    check = _get("现场检查")
    action = _get("处理方式")
    combined = f"{desc} {check} {action}"

    if any(kw in combined for kw in MAINTENANCE_KEYWORDS):
        return "maintenance", ""

    has_fault_signal = any(fk in combined for fk in FAULT_EXEMPTION_KEYWORDS)
    if not has_fault_signal:
        for kw in NON_FAULT_KEYWORDS:
            if kw in combined:
                return "filtered", f"非故障类工单（命中：{kw}）"

    if _is_empty_val(action):
        return "filtered", "信息不全：缺少有效处理方式"

    if _is_empty_val(desc) and _is_empty_val(check):
        return "filtered", "信息不全：缺少故障现象描述"

    norm_check = _norm_header(check)
    norm_action = _norm_header(action)
    norm_desc = _norm_header(desc)
    if (
        norm_action.startswith("更换")
        and len(norm_action) <= 12
        and (not norm_check or norm_check == norm_action)
        and (not norm_desc or norm_desc == norm_action or norm_desc.startswith("更换"))
    ):
        return "filtered", "信息不全：仅记录更换配件，缺少故障现象与原因"

    return "fault", ""


_FAULT_TOPIC_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("驱动器与伺服报警", ("报警", "报错", "伺服", "驱动器")),
    ("开机不复位与回零异常", ("不复位", "复位异常", "回零", "回原点", "反走", "撞机", "限位")),
    ("开机卡响与运行异响", ("卡响", "异响", "卡死", "卡顿", "抖动")),
    ("机头打转与光耦异常", ("打转", "光耦")),
    ("切割错位、变形与尺寸不准", ("错位", "变形", "大小不一", "不对称", "不准", "乱割", "乱画", "跑位")),
    ("切不断、刀压异常与笔不下", ("切不断", "笔不下", "刀压", "刀深", "断刀", "漏切", "刀架", "切割头")),
    ("不吸风与吸力弱", ("不吸风", "吸风", "吸力", "真空", "气泵")),
    ("不接收数据与通信异常", ("接收数据", "连接不上", "通信", "通讯", "并口", "串口", "网线", "端口")),
    ("开机无显示、死机与按键失灵", ("无显示", "没有显示", "开不了机", "没有反应", "黑屏", "黑格", "死机", "按键", "触摸屏")),
    ("投影与相机识别异常", ("投影", "相机", "识别")),
)

_BUSINESS_NOISE_RE = re.compile(
    r"(保[内外](?:收费)?\s*\d+(?:\.\d+)?\s*元?|(?:总价|收费)为?\s*[¥￥]?\d+(?:\.\d+)?\s*元?)"
)


def _strip_business_noise(text: str) -> str:
    cleaned = _BUSINESS_NOISE_RE.sub("", text).strip(" ，,;；:：")
    return " ".join(cleaned.split())


def _classify_fault_topic(desc: str, check: str, action: str) -> str:
    text = f"{desc} {check} {action}"
    for topic, keywords in _FAULT_TOPIC_RULES:
        if any(kw in text for kw in keywords):
            return topic
    return "其他故障排查"


def _dedup_ordered(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in items:
        val = _strip_business_noise(raw)
        if not val or _is_empty_val(val):
            continue
        key = _norm_header(val)
        if key not in seen:
            seen.add(key)
            result.append(val)
    return result


def _export_wiki(
    output_md: Path,
    headers: list[str],
    fault_rows: list[list[str]],
    maintenance_rows: list[list[str]],
) -> None:
    if is_verified_markdown(output_md):
        raise FileExistsError(f"目标文件已审核，请指定其他 Wiki 输出路径：{output_md}")

    col_idx = {_norm_header(name): i for i, name in enumerate(headers)}
    model_idx = col_idx.get("设备型号")
    desc_idx = col_idx.get("客户描述及要求")
    check_idx = col_idx.get("现场检查")
    action_idx = col_idx.get("处理方式")
    part_idx = col_idx.get("更换配件")

    def _cell(row: list[str], idx: int | None) -> str:
        return row[idx] if idx is not None and idx < len(row) else ""

    all_models = sorted(
        {
            _normalize_base_model(_cell(r, model_idx))
            for r in (*fault_rows, *maintenance_rows)
        }
        - {"未标注机型"}
    )
    title_model = all_models[0] if len(all_models) == 1 else ("多机型" if all_models else "未标注机型")
    total = len(fault_rows) + len(maintenance_rows)

    topic_rows: dict[str, list[list[str]]] = defaultdict(list)
    for row in fault_rows:
        topic = _classify_fault_topic(_cell(row, desc_idx), _cell(row, check_idx), _cell(row, action_idx))
        topic_rows[topic].append(row)

    sorted_topics = sorted(topic_rows.items(), key=lambda kv: (-len(kv[1]), kv[0]))

    metadata = {
        "wiki_id": f"AFTERSALES-{output_md.stem.upper()}",
        "title": f"{title_model} 现场常见故障排查",
        "models": all_models or ["通用"],
        "category": "troubleshooting",
        "status": UNVERIFIED_WIKI_STATUS,
        "source_refs": [output_md.stem],
    }
    lines = [
        "---",
        yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False).rstrip(),
        "---",
        "",
        f"# {title_model} 常见故障与排查指南",
        "",
        f"> 本文件由售后工单自动脱敏、归一化合并与结构化归类生成（有效工单 {total} 条：故障排查 {len(fault_rows)} 条，检修保养 {len(maintenance_rows)} 条）。",
        "",
        "## 现场常见故障",
        "",
    ]

    for topic, rows in sorted_topics:
        phenomena = _dedup_ordered([_cell(r, desc_idx) or _cell(r, check_idx) for r in rows])
        causes = _dedup_ordered([_cell(r, check_idx) for r in rows])
        actions = _dedup_ordered([_cell(r, action_idx) for r in rows])
        parts = _dedup_ordered([_cell(r, part_idx) for r in rows])

        lines.append(f"### {topic}（{len(rows)} 条工单）")
        lines.append("")
        lines.append("**故障现象：**")
        lines.append("；".join(phenomena[:8]) + ("。" if phenomena else "见现场检查记录。"))
        lines.append("")
        lines.append("**可能原因：**")
        if causes:
            for idx_c, cause in enumerate(causes[:12], start=1):
                lines.append(f"{idx_c}. {cause}")
        else:
            lines.append("1. 需结合现场排查确认。")
        lines.append("")
        lines.append("**处理方法：**")
        for idx_a, act in enumerate(actions[:15], start=1):
            lines.append(f"{idx_a}. {act}")
        lines.append("")
        if parts:
            lines.append("**常见更换配件：**")
            lines.append("、".join(parts[:12]))
            lines.append("")

    if maintenance_rows:
        lines.append("## 常规检修保养参考")
        lines.append("")
        maint_actions = _dedup_ordered([_cell(r, action_idx) for r in maintenance_rows])
        for idx_m, act in enumerate(maint_actions, start=1):
            lines.append(f"{idx_m}. {act}")
        lines.append("")

    output_md.parent.mkdir(parents=True, exist_ok=True)
    output_md.write_text("\n".join(lines), encoding="utf-8")


def _export_split_by_model(
    output_dir: Path,
    headers: list[str],
    fault_rows: list[list[str]],
    maintenance_rows: list[list[str]],
    *,
    top_models: int | None = None,
) -> list[Path]:
    col_idx = {_norm_header(name): i for i, name in enumerate(headers)}
    model_idx = col_idx.get("设备型号")
    faults_by_model: dict[str, list[list[str]]] = defaultdict(list)
    maint_by_model: dict[str, list[list[str]]] = defaultdict(list)
    for r in fault_rows:
        raw_m = r[model_idx] if model_idx is not None and model_idx < len(r) else ""
        faults_by_model[_normalize_base_model(raw_m)].append(r)
    for r in maintenance_rows:
        raw_m = r[model_idx] if model_idx is not None and model_idx < len(r) else ""
        maint_by_model[_normalize_base_model(raw_m)].append(r)

    all_models = sorted(
        set(faults_by_model) | set(maint_by_model),
        key=lambda m: (-(len(faults_by_model[m]) + len(maint_by_model[m])), m),
    )
    if top_models is not None and top_models > 0:
        all_models = all_models[:top_models]

    output_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for model in all_models:
        md_path = output_dir / f"wiki_{_safe_filename(model)}.md"
        _export_wiki(md_path, headers, faults_by_model[model], maint_by_model[model])
        written.append(md_path)
    return written


def process_work_orders(
    input_path: str | Path,
    output_path: str | Path | None = None,
    *,
    drop_columns: tuple[str, ...] = DEFAULT_DROP_COLUMNS,
    wiki_path: str | Path | None = None,
    split_by_model_dir: str | Path | None = None,
    top_models: int | None = None,
    no_filter: bool = False,
) -> dict[str, object]:
    """删除指定列、按规则清洗过滤并写出结果表与过滤审计表，可选同步导出 Wiki。"""
    src = Path(input_path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"输入文件不存在：{src}")

    drop_set = {_norm_header(c) for c in drop_columns if c.strip()}
    headers, rows, header_row_no = _read_rows(src, drop_set)
    if not headers:
        raise ValueError(f"输入文件为空：{src}")

    keep_indices = [i for i, name in enumerate(headers) if _norm_header(name) not in drop_set]
    dropped_headers = [name for name in headers if _norm_header(name) in drop_set]
    kept_headers = [headers[i] for i in keep_indices]
    col_idx = {_norm_header(name): i for i, name in enumerate(kept_headers)}

    fault_dedup: dict[tuple[str, ...], tuple[list[str], int]] = {}
    maint_dedup: dict[tuple[str, ...], tuple[list[str], int]] = {}
    filtered_rows: list[list[str]] = []
    empty_rows = 0
    dedup_merged = 0

    def _dedup_key(row: list[str]) -> tuple[str, ...]:
        keys = ("设备型号", "客户描述及要求", "现场检查", "处理方式")
        return tuple(_norm_header(row[col_idx[k]]) for k in keys if k in col_idx)

    for row in rows:
        projected = [_clean_text(row[i] if i < len(row) else "") for i in keep_indices]
        if not any(projected):
            empty_rows += 1
            continue
        if no_filter:
            category, reason = "fault", ""
        else:
            category, reason = _classify_row(col_idx, projected)

        if category == "filtered":
            filtered_rows.append(projected + [reason])
            continue

        bucket = maint_dedup if category == "maintenance" else fault_dedup
        key = _dedup_key(projected)
        if key in bucket:
            prev_row, count = bucket[key]
            bucket[key] = (prev_row, count + 1)
            dedup_merged += 1
        else:
            bucket[key] = (projected, 1)

    out_headers = kept_headers + ["工单分类", "出现次数"]
    fault_out = [r + ["故障排查", str(cnt)] for r, cnt in fault_dedup.values()]
    maint_out = [r + ["检修保养", str(cnt)] for r, cnt in maint_dedup.values()]
    combined_out = fault_out + maint_out

    out = Path(output_path).expanduser().resolve() if output_path else src.with_name(f"{src.stem}_cleaned{src.suffix}")
    _write_rows(out, out_headers, combined_out)

    filtered_out = out.with_name(f"{src.stem}_filtered{out.suffix}")
    if filtered_rows:
        _write_rows(filtered_out, kept_headers + ["过滤原因"], filtered_rows)

    if wiki_path:
        _export_wiki(Path(wiki_path).expanduser().resolve(), out_headers, fault_out, maint_out)

    split_files: list[Path] = []
    if split_by_model_dir:
        split_files = _export_split_by_model(
            Path(split_by_model_dir).expanduser().resolve(),
            out_headers,
            fault_out,
            maint_out,
            top_models=top_models,
        )

    model_idx = col_idx.get("设备型号")
    model_counts: dict[str, int] = defaultdict(int)
    for r in combined_out:
        raw_m = r[model_idx] if model_idx is not None and model_idx < len(r) else ""
        model_counts[_normalize_base_model(raw_m)] += 1
    model_ranking = sorted(model_counts.items(), key=lambda kv: (-kv[1], kv[0]))

    return {
        "output_path": out,
        "filtered_path": filtered_out if filtered_rows else None,
        "header_row_no": header_row_no,
        "raw_data_rows": len(rows),
        "kept_headers": kept_headers,
        "dropped_headers": dropped_headers,
        "fault_count": len(fault_out),
        "maintenance_count": len(maint_out),
        "dedup_merged": dedup_merged,
        "filtered_count": len(filtered_rows),
        "empty_rows": empty_rows,
        "model_ranking": model_ranking,
        "split_files": split_files,
    }


def main(argv: list[str] | None = None) -> int:
    cli = argparse.ArgumentParser(description="售后工单本地脱敏、清洗过滤与 Wiki 生成工具（支持 .xlsx / .csv）")
    cli.add_argument("input", help="输入工单文件路径（.xlsx 或 .csv）")
    cli.add_argument("-o", "--output", default=None, help="输出文件路径（默认同目录 <原名>_cleaned.<后缀>）")
    cli.add_argument(
        "--drop-cols",
        nargs="*",
        default=list(DEFAULT_DROP_COLUMNS),
        help="要删除的列名列表（默认：工单编号 工单创建时间 工单创建方式 服务方式 服务师傅）",
    )
    cli.add_argument("--no-filter", action="store_true", help="仅删除指定列，不做非故障/信息不全过滤")
    cli.add_argument("--to-wiki", default=None, help="可选：导出单个 Markdown Wiki 的路径")
    cli.add_argument("--split-by-model-dir", default=None, help="可选：按设备型号拆分导出 Markdown Wiki 的目录")
    cli.add_argument("--top-models", type=int, default=None, help="配合 --split-by-model-dir 使用，仅导出工单量前 N 名的主力机型")
    args = cli.parse_args(argv)

    summary = process_work_orders(
        args.input,
        args.output,
        drop_columns=tuple(args.drop_cols),
        wiki_path=args.to_wiki,
        split_by_model_dir=args.split_by_model_dir,
        top_models=args.top_models,
        no_filter=args.no_filter,
    )
    print(f"表头行：第 {summary['header_row_no']} 行 | 原始数据行：{summary['raw_data_rows']} 行")
    print(f"已删除列（{len(summary['dropped_headers'])}）：{', '.join(summary['dropped_headers']) or '无'}")
    print(f"保留列（{len(summary['kept_headers'])}）：{', '.join(summary['kept_headers'])}")
    print(
        f"对账汇总：故障排查 {summary['fault_count']} 条 + "
        f"检修保养 {summary['maintenance_count']} 条 + "
        f"去重合并 {summary['dedup_merged']} 条 + "
        f"已过滤 {summary['filtered_count']} 条 + "
        f"空行 {summary['empty_rows']} 条 = "
        f"{summary['fault_count'] + summary['maintenance_count'] + summary['dedup_merged'] + summary['filtered_count'] + summary['empty_rows']} 行"
    )
    ranking = summary["model_ranking"]
    if ranking:
        print(f"机型工单量 Top {min(10, len(ranking))}（共 {len(ranking)} 个机型）：")
        for idx, (model, cnt) in enumerate(ranking[:10], 1):
            print(f"  {idx:>2}. {model}: {cnt} 条")
    print(f"输出文件：{summary['output_path']}")
    if summary["filtered_path"]:
        print(f"过滤审计表（供抽查）：{summary['filtered_path']}")
    if args.to_wiki:
        print(f"Wiki：{args.to_wiki}")
    if summary["split_files"]:
        print(f"已按机型拆分导出 {len(summary['split_files'])} 份 Wiki -> {args.split_by_model_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
