"""售后工单本地脱敏、清洗过滤与 Wiki 生成脚本（支持 .xlsx / .csv，纯本地运行不联网）。"""
from __future__ import annotations
import argparse, csv, re, sys
from collections import defaultdict
from pathlib import Path
from openpyxl import Workbook, load_workbook
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from qy_rag.parsing.markdown_parser import UNVERIFIED_WIKI_STATUS, is_verified_markdown

DEFAULT_DROP_COLUMNS = ("工单编号", "工单创建时间", "工单创建方式", "服务方式", "服务师傅")
MAINTENANCE_KEYWORDS = ("检修保养", "常规保养", "定期保养", "设备保养", "维护保养")
NON_FAULT_KEYWORDS = (
    "培训", "新机安装", "安装新机", "新设备安装", "新产品安装", "安装机器", "装机", "看场地", "测量场地",
    "更换垫板", "换垫板", "移机", "搬迁", "回访", "巡检", "更新软件", "软件升级", "测试新刀", "试刀", "打样", "演示",
)
FAULT_EXEMPTION_KEYWORDS = (
    "报警", "报错", "烧坏", "烧了", "断路", "短路", "卡响", "异响", "不复位", "不吸风", "错位",
    "打转", "卡死", "故障", "失灵", "不亮", "黑屏", "黑格", "死机", "漏气", "断刀", "切不断",
)
PLACEHOLDER_VALUES = frozenset({"", "无", "无。", "/", "-", "--", "暂无", "不详", "正常", "已完成", "已处理", "同上"})
_MODEL_BRACKET_RE = re.compile(r"[（(].*$")
_BUSINESS_NOISE_RE = re.compile(r"(保[内外](?:收费)?\s*\d+(?:\.\d+)?\s*元?|(?:总价|收费)为?\s*[¥￥]?\d+(?:\.\d+)?\s*元?)")
_FAULT_TOPIC_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("servo", "驱动器与伺服报警", ("报警", "报错", "伺服", "驱动器")),
    ("homing", "开机不复位与回零异常", ("不复位", "复位异常", "回零", "回原点", "原点", "反走", "撞机", "限位")),
    ("noise", "开机卡响与运行异响", ("卡响", "异响", "卡死", "卡顿", "抖动")),
    ("rotation", "机头打转与光耦异常", ("打转", "光耦")),
    ("alignment", "切割错位、变形与尺寸不准", ("错位", "变形", "大小不一", "不对称", "不准", "乱割", "乱画", "跑位")),
    ("cutting", "切不断、刀压异常与笔不下", ("切不断", "割不断", "笔不下", "刀压", "刀深", "断刀", "漏切", "刀架", "切割头")),
    ("suction", "不吸风与吸力弱", ("不吸风", "吸风", "吸力", "真空", "气泵", "风机")),
    ("communication", "不接收数据与通信异常", ("接收数据", "连接不上", "通信", "通讯", "并口", "串口", "网线", "端口")),
    ("display", "开机无显示、死机与按键失灵", ("无显示", "没有显示", "开不了机", "没有反应", "黑屏", "黑格", "死机", "按键", "触摸屏")),
    ("vision", "投影与相机识别异常", ("投影", "相机", "识别")),
    ("feed", "送料与料架问题", ("送料", "料架", "拉料", "收料", "输送带")),
    ("air", "气路与气动元件问题", ("漏气", "气管", "气压", "气缸", "电磁阀")),
    ("software", "软件与电脑问题", ("电脑", "软件", "排版", "系统升级", "驱动程序", "加密狗")),
    ("tool", "刀具与机头问题", ("动刀", "圆刀", "机头", "刀片", "刀座", "铣刀", "冲孔", "刀头")),
    ("motion", "横梁与传动机构问题", ("横梁", "导轨", "皮带", "滑块", "轴承", "齿轮", "齿条", "电机")),
    ("power", "电源与控制板问题", ("主板", "电源", "开关", "短路", "断路", "烧坏", "控制板", "启动不了")),
    ("surface", "垫板与台面问题", ("垫板", "台面", "毛毡")),
    ("quality", "切割效果与工艺调试", ("切割效果", "切割问题", "切割不", "切割时", "试切", "切割过程", "割出来")),
    ("service", "安装调试与现场服务", ("搬机", "安装", "加装", "调试", "跟进", "升级", "试机", "培训")),
)

_norm_header = lambda name: "".join(name.split())
_is_empty_val = lambda text: _norm_header(text) in PLACEHOLDER_VALUES
_cell = lambda row, idx: row[idx] if idx is not None and idx < len(row) else ""


def _normalize_base_model(model: str) -> str:
    cleaned = _MODEL_BRACKET_RE.sub("", model.strip()).strip()
    if cleaned.endswith("机型"):
        cleaned = cleaned[:-2].strip()
    cleaned = cleaned.strip("-_/")
    if cleaned.strip("，,：: ") == "序列号":
        return "未标注机型"
    return cleaned.upper() if cleaned else "未标注机型"


def _norm_cell(value: object) -> str:
    if value is None:
        return ""
    return str(int(value)) if isinstance(value, float) and value.is_integer() else str(value).strip()


def _read_rows(path: Path, drop_set: set[str]) -> tuple[list[str], list[list[str]], int]:
    suffix = path.suffix.lower()
    if suffix == ".xlsx":
        wb = load_workbook(str(path), data_only=True)
        try:
            all_rows = [[_norm_cell(c) for c in row] for row in wb.active.iter_rows(values_only=True)]
        finally:
            wb.close()
    elif suffix == ".csv":
        raw_bytes, text = path.read_bytes(), None
        for enc in ("utf-8-sig", "utf-8", "gb18030"):
            try:
                text = raw_bytes.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            raise ValueError(f"无法识别 CSV 编码：{path}")
        all_rows = [[_norm_cell(c) for c in row] for row in csv.reader(text.splitlines(keepends=True))]
    else:
        raise ValueError(f"仅支持 .xlsx 或 .csv 输入，当前为：{path.suffix}")
    if not any(any(row) for row in all_rows):
        return [], [], 0
    known = drop_set | {"客户描述及要求", "设备型号", "现场检查", "处理方式", "更换配件"}
    header_idx = next((i for i, r in enumerate(all_rows[:10]) if any(_norm_header(c) in known for c in r)), 0)
    return all_rows[header_idx], all_rows[header_idx + 1 :], header_idx + 1


def _write_rows(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    suffix = path.suffix.lower()
    if suffix == ".xlsx":
        wb = Workbook()
        wb.active.append(headers)
        for row in rows:
            wb.active.append(row)
        wb.save(str(path))
    elif suffix == ".csv":
        with path.open("w", encoding="utf-8-sig", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(headers)
            w.writerows(rows)
    else:
        raise ValueError(f"仅支持 .xlsx 或 .csv 输出，当前为：{path.suffix}")


def _classify_row(col_idx: dict[str, int], row: list[str]) -> tuple[str, str]:
    desc, check, action = _cell(row, col_idx.get("客户描述及要求")), _cell(row, col_idx.get("现场检查")), _cell(row, col_idx.get("处理方式"))
    combined = f"{desc} {check} {action}"
    if any(kw in combined for kw in MAINTENANCE_KEYWORDS):
        return "maintenance", ""
    if not any(fk in combined for fk in FAULT_EXEMPTION_KEYWORDS):
        for kw in NON_FAULT_KEYWORDS:
            if kw in combined:
                return "filtered", f"非故障类工单（命中：{kw}）"
    if _is_empty_val(action):
        return "filtered", "信息不全：缺少有效处理方式"
    if _is_empty_val(desc) and _is_empty_val(check):
        return "filtered", "信息不全：缺少故障现象描述"
    nc, na, nd = _norm_header(check), _norm_header(action), _norm_header(desc)
    if na.startswith("更换") and len(na) <= 12 and (not nc or nc == na) and (not nd or nd == na or nd.startswith("更换")):
        return "filtered", "信息不全：仅记录更换配件，缺少故障现象与原因"
    return "fault", ""


def _case_value(value: str) -> str:
    value = re.sub(r"(联系人|联络人|负责人|姓名)\s*[:：]?\s*[\u4e00-\u9fff]{2,4}", r"\1【已脱敏】", value)
    value = re.sub(r"[^，,。；;：:]*有限公司(?:[^，,。；;]*(?:路|街|号)[^，,。；;]*)?", "【已脱敏】", value)
    value = re.sub(r"[\u4e00-\u9fff]{1,3}(?:先生|女士)", "【已脱敏】", value)
    value = re.sub(r"(密码|口令)[^，。；,;]*", r"\1【已脱敏】", value)
    text = _BUSINESS_NOISE_RE.sub("", value).strip(" ，,;；:：")
    text = re.sub(r"(?<!\d)1[3-9]\d{9}(?!\d)|[\w.+-]+@[\w.-]+\.\w+", "【已脱敏】", text)
    return re.sub(r"([\\<>\[\]*_\x60~])", r"\\\1", text) or "未记录"


def _group_cases(headers, faults, maintenance):
    columns = {_norm_header(name): i for i, name in enumerate(headers)}
    groups = defaultdict(list)
    for row in faults:
        texts = [row[columns[k]] for k in ("客户描述及要求", "现场检查", "处理方式")]
        topic = next(((key, title) for text in texts for key, title, words in _FAULT_TOPIC_RULES
                      if any(word in text for word in words)), ("other", "其他故障排查"))
        groups[topic].append(row)
    if maintenance:
        groups[("maintenance", "常规检修保养")] = maintenance
    return columns, groups


def _case_model(row, columns):
    return _case_value(_normalize_base_model(row[columns["设备型号"]]))


def _export_wiki(output_md: Path, columns: dict[str, int], groups: dict) -> None:
    if is_verified_markdown(output_md):
        raise FileExistsError(f"目标文件已审核，请指定其他 Wiki 输出路径：{output_md}")
    models = sorted({_case_model(row, columns) for rows in groups.values() for row in rows})
    title = next(iter(groups))[1] if len(groups) == 1 else "售后维修案例"
    metadata = {
        "wiki_id": f"AFTERSALES-{output_md.stem.upper()}", "title": title,
        "models": models, "category": "troubleshooting", "status": UNVERIFIED_WIKI_STATUS,
        "source_refs": [output_md.stem], "case_catalog": True,
    }
    lines = ["---", yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False).rstrip(), "---", "", f"# {title}", ""]
    for (_, topic), rows in groups.items():
        if len(groups) > 1:
            lines.extend([f"## {topic}", ""])
        for row in rows:
            case_id = row[-1].split(",")[0]
            desc, check, action, parts = (
                _case_value(_cell(row, columns.get(k))) for k in ("客户描述及要求", "现场检查", "处理方式", "更换配件")
            )
            lines.extend([
                f"### 案例 {case_id}", "",
                f"案例编号：{case_id}；机型：{_case_model(row, columns)}；主题：{topic}；故障现象：{desc}；"
                f"现场检查：{check}；处理方式：{action}；更换配件：{parts}；出现次数：{row[-2]}", "",
            ])
    output_md.parent.mkdir(parents=True, exist_ok=True)
    output_md.write_text("\n".join(lines), encoding="utf-8")


def process_work_orders(
    input_path: str | Path, output_path: str | Path | None = None, *,
    drop_columns: tuple[str, ...] = DEFAULT_DROP_COLUMNS, wiki_path: str | Path | None = None,
    split_by_topic_dir: str | Path | None = None, no_filter: bool = False,
) -> dict[str, object]:
    """删除指定列、按规则清洗过滤并写出结果表与过滤审计表，可选同步导出 Wiki。"""
    src = Path(input_path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"输入文件不存在：{src}")
    drop_set = {_norm_header(c) for c in drop_columns if c.strip()}
    headers, rows, header_row_no = _read_rows(src, drop_set)
    if not headers:
        raise ValueError(f"输入文件为空：{src}")
    keep_indices = [i for i, n in enumerate(headers) if _norm_header(n) not in drop_set]
    dropped_headers = [n for n in headers if _norm_header(n) in drop_set]
    kept_headers = [headers[i] for i in keep_indices]
    col_idx = {_norm_header(n): i for i, n in enumerate(kept_headers)}
    required = {"设备型号", "客户描述及要求", "现场检查", "处理方式"}
    if missing := required.difference(col_idx):
        raise ValueError(f"缺少必要字段：{sorted(missing)}")
    fault_dedup, maint_dedup, filtered_rows = {}, {}, []
    empty_rows = dedup_merged = 0
    for row_no, row in enumerate(rows, header_row_no + 1):
        projected = [" ".join(_cell(row, i).split()) for i in keep_indices]
        if not any(projected):
            empty_rows += 1
            continue
        category, reason = ("fault", "") if no_filter else _classify_row(col_idx, projected)
        if category == "filtered":
            filtered_rows.append(projected + [reason, str(row_no)])
            continue
        bucket = maint_dedup if category == "maintenance" else fault_dedup
        key = tuple(projected)
        if key in bucket:
            dedup_merged += 1
        bucket.setdefault(key, []).append(str(row_no))
    out_headers = kept_headers + ["工单分类", "出现次数", "来源行号"]
    fault_out = [list(r) + ["故障排查", str(len(ids)), ",".join(ids)] for r, ids in fault_dedup.items()]
    maint_out = [list(r) + ["检修保养", str(len(ids)), ",".join(ids)] for r, ids in maint_dedup.items()]
    combined_out = fault_out + maint_out
    out = Path(output_path).expanduser().resolve() if output_path else src.with_name(f"{src.stem}_cleaned{src.suffix}")
    _write_rows(out, out_headers, combined_out)
    filtered_out = out.with_name(f"{out.stem}_filtered{out.suffix}")
    if filtered_rows:
        _write_rows(filtered_out, kept_headers + ["过滤原因", "来源行号"], filtered_rows)
    columns, groups = _group_cases(out_headers, fault_out, maint_out)
    if wiki_path:
        _export_wiki(Path(wiki_path).expanduser().resolve(), columns, groups)
    split_files = []
    if split_by_topic_dir:
        for topic, cases in groups.items():
            path = Path(split_by_topic_dir).expanduser().resolve() / f"wiki_{topic[0]}.md"
            _export_wiki(path, columns, {topic: cases})
            split_files.append(path)
    return {
        "output_path": out, "filtered_path": filtered_out if filtered_rows else None,
        "header_row_no": header_row_no, "raw_data_rows": len(rows), "kept_headers": kept_headers, "dropped_headers": dropped_headers,
        "fault_count": len(fault_out), "maintenance_count": len(maint_out), "dedup_merged": dedup_merged,
        "filtered_count": len(filtered_rows), "empty_rows": empty_rows,
        "split_files": split_files,
    }


def main(argv: list[str] | None = None) -> int:
    cli = argparse.ArgumentParser(description="售后工单本地脱敏、清洗过滤与 Wiki 生成工具（支持 .xlsx / .csv）")
    cli.add_argument("input", help="输入工单文件路径（.xlsx 或 .csv）")
    cli.add_argument("-o", "--output", default=None, help="输出文件路径（默认同目录 <原名>_cleaned.<后缀>）")
    cli.add_argument("--drop-cols", nargs="*", default=list(DEFAULT_DROP_COLUMNS), help="要删除的列名列表（默认：工单编号 工单创建时间 工单创建方式 服务方式 服务师傅）")
    cli.add_argument("--no-filter", action="store_true", help="仅删除指定列，不做非故障/信息不全过滤")
    cli.add_argument("--to-wiki", default=None, help="可选：导出单个 Markdown Wiki 的路径")
    cli.add_argument("--split-by-topic-dir", default=None, help="可选：按故障主题拆分导出 Markdown Wiki 的目录")
    args = cli.parse_args(argv)
    s = process_work_orders(args.input, args.output, drop_columns=tuple(args.drop_cols), wiki_path=args.to_wiki,
                            split_by_topic_dir=args.split_by_topic_dir, no_filter=args.no_filter)
    total_checked = s["fault_count"] + s["maintenance_count"] + s["dedup_merged"] + s["filtered_count"] + s["empty_rows"]
    print(f"表头行：第 {s['header_row_no']} 行 | 原始数据行：{s['raw_data_rows']} 行")
    print(f"已删除列（{len(s['dropped_headers'])}）：{', '.join(s['dropped_headers']) or '无'}")
    print(f"保留列（{len(s['kept_headers'])}）：{', '.join(s['kept_headers'])}")
    print(f"对账汇总：故障排查 {s['fault_count']} 条 + 检修保养 {s['maintenance_count']} 条 + 去重合并 {s['dedup_merged']} 条 + 已过滤 {s['filtered_count']} 条 + 空行 {s['empty_rows']} 条 = {total_checked} 行")
    print(f"输出文件：{s['output_path']}")
    if s["filtered_path"]:
        print(f"过滤审计表（供抽查）：{s['filtered_path']}")
    if args.to_wiki:
        print(f"Wiki：{args.to_wiki}")
    if s["split_files"]:
        print(f"已按主题拆分导出 {len(s['split_files'])} 份 Wiki -> {args.split_by_topic_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
