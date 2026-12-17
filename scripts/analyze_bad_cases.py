"""Bad Case 归因分析、人工标注与评测集导出/回归同步 CLI。"""
from __future__ import annotations
import argparse, json, sys
from collections import Counter
from pathlib import Path
from typing import Any
from dotenv import load_dotenv

load_dotenv()
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from evaluation.schemas.judge_evaluation import GoldCase, PredictionRecord
from qy_rag.schemas.feedback import BAD_CASE_CATEGORY_LABELS
from qy_rag.storage.feedback_store import count_qa_records, list_feedback_with_records, update_bad_case_triage

VALID_CATEGORIES = tuple(BAD_CASE_CATEGORY_LABELS.keys())
VALID_STATUSES = ("open", "fixed", "verified", "reopened")


def bad_case_id_for(feedback_id: str) -> str:
    return f"BC-{feedback_id[:8]}"


def suggest_category(item: dict[str, Any]) -> str:
    if item.get("category") in BAD_CASE_CATEGORY_LABELS:
        return str(item["category"])
    comment = str(item.get("comment") or "")
    for cat, tokens in (("citation_mismatch", ("页码", "引用", "出处", "图不对", "图纸错")),
                        ("intent_error", ("答非所问", "理解错", "意图", "不是问")),
                        ("parse_error", ("表格", "乱码", "解析", "漏行", "错列"))):
        if any(t in comment for t in tokens):
            return cat
    max_score = item.get("rerank_max_score")
    if item.get("status") == "insufficient_evidence":
        return "knowledge_gap" if max_score is None or float(max_score) < 0.25 else "retrieval_failure"
    if not item.get("citations"):
        return "citation_mismatch"
    return "retrieval_failure" if max_score is not None and float(max_score) < 0.35 else "hallucination"


def build_report(db_path: Path | None = None) -> dict[str, Any]:
    total_qa, items = count_qa_records(db_path=db_path), list_feedback_with_records(db_path=db_path)
    bad_cases = [it for it in items if it["rating"] == "down"]
    down_count, denom = len(bad_cases), total_qa if total_qa > 0 else len(items)
    fixed_or_verified = sum(1 for it in bad_cases if it.get("bad_case_status") in {"fixed", "verified"})
    reopened = sum(1 for it in bad_cases if it.get("bad_case_status") == "reopened")
    remediated = fixed_or_verified + reopened
    category_counts, enriched_cases = Counter(), []
    for it in bad_cases:
        cat = suggest_category(it)
        category_counts[cat] += 1
        enriched_cases.append({
            "case_id": bad_case_id_for(it["feedback_id"]), "feedback_id": it["feedback_id"],
            "record_id": it.get("record_id"), "question": it["question"], "status": it["status"],
            "comment": it.get("comment"), "category": it.get("category"), "suggested_category": cat,
            "category_label": BAD_CASE_CATEGORY_LABELS[cat], "bad_case_status": it.get("bad_case_status", "open"),
            "rerank_max_score": it.get("rerank_max_score"), "created_at": it["created_at"],
        })
    return {
        "metrics": {
            "total_qa_records": total_qa, "total_feedback": len(items),
            "up_feedback": sum(1 for it in items if it["rating"] == "up"), "down_feedback": down_count,
            "negative_feedback_rate": round(down_count / denom, 4) if denom else 0.0,
            "bad_case_fix_rate": round(fixed_or_verified / down_count, 4) if down_count else 0.0,
            "recurrence_rate": round(reopened / remediated, 4) if remediated else 0.0,
        },
        "category_distribution": {k: {"label": BAD_CASE_CATEGORY_LABELS[k], "count": category_counts.get(k, 0)} for k in VALID_CATEGORIES},
        "bad_cases": enriched_cases,
    }


def format_report_markdown(report: dict[str, Any]) -> str:
    m = report["metrics"]
    lines = [
        "# Bad Case 分析报告", "", "## 核心指标", "", f"- 总问答记录数：{m['total_qa_records']}",
        f"- 收到反馈总数：{m['total_feedback']}（赞 {m['up_feedback']} / 踩 {m['down_feedback']}）",
        f"- 用户负反馈率：{m['negative_feedback_rate']:.2%}", f"- Bad Case 修复率：{m['bad_case_fix_rate']:.2%}",
        f"- 问题复发率：{m['recurrence_rate']:.2%}", "", "## 根因分布", "", "| 根因类别 | 中文说明 | 数量 |", "| --- | --- | ---: |",
        *(f"| `{k}` | {v['label']} | {v['count']} |" for k, v in report["category_distribution"].items()),
        "", "## Bad Case 明细", "",
    ]
    if not report["bad_cases"]:
        lines.append("暂无点踩 Bad Case。")
    else:
        lines.extend(["| 用例 ID | 状态 | 归因 | 问题 | 用户意见 |", "| --- | --- | --- | --- | --- |"])
        for c in report["bad_cases"]:
            q, cmt = str(c["question"]).replace("|", "\\|")[:60], str(c.get("comment") or "-").replace("|", "\\|")[:60]
            lines.append(f"| `{c['case_id']}` | `{c['bad_case_status']}` | {c['category_label']} | {q} | {cmt} |")
    return "\n".join(lines) + "\n"


def export_bad_cases_to_eval(*, db_path: Path | None, gold_out: Path, predictions_out: Path | None = None, only_triaged: bool = False) -> tuple[int, int]:
    items = [it for it in list_feedback_with_records(db_path=db_path) if it["rating"] == "down" and (not only_triaged or it.get("category"))]
    gold_cases, predictions = [], []
    for it in items:
        cid, cat, expected = bad_case_id_for(it["feedback_id"]), suggest_category(it), it.get("expected_answer")
        answerability = "unanswerable" if cat == "knowledge_gap" else ("answerable" if expected else "insufficient_gold")
        gold_cases.append(GoldCase(
            case_id=cid, question=it["question"], answerability=answerability, gold_answer=expected,
            require_citations=answerability == "answerable",
            review_reason=None if expected or answerability == "unanswerable" else f"待补充参考答案（归因：{BAD_CASE_CATEGORY_LABELS[cat]}）",
        ).model_dump())
        predictions.append(PredictionRecord(
            case_id=cid, answer=it["answer"], status=it["status"],
            retrieved_contexts=it.get("retrieved_contexts") or [], citations=it.get("citations") or [],
        ).model_dump())
    gold_out.parent.mkdir(parents=True, exist_ok=True)
    gold_out.write_text(json.dumps(gold_cases, ensure_ascii=False, indent=2), encoding="utf-8")
    if predictions_out is not None:
        predictions_out.parent.mkdir(parents=True, exist_ok=True)
        predictions_out.write_text(json.dumps(predictions, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(gold_cases), len(predictions)


def sync_eval_results(*, eval_results_path: Path, db_path: Path | None = None) -> dict[str, int]:
    raw = json.loads(eval_results_path.read_text(encoding="utf-8"))
    results = raw if isinstance(raw, list) else raw.get("results", [])
    by_case_id = {bad_case_id_for(it["feedback_id"]): it for it in list_feedback_with_records(db_path=db_path) if it["rating"] == "down"}
    stats = {"verified": 0, "reopened": 0, "unchanged": 0}
    for entry in results:
        if not (it := by_case_id.get(entry.get("case_id"))):
            continue
        passed, cur = entry.get("passed"), it.get("bad_case_status", "open")
        if passed is True:
            update_bad_case_triage(it["feedback_id"], bad_case_status="verified", db_path=db_path)
            stats["verified"] += 1
        elif passed is False and cur in {"fixed", "verified"}:
            update_bad_case_triage(it["feedback_id"], bad_case_status="reopened", db_path=db_path)
            stats["reopened"] += 1
        else:
            stats["unchanged"] += 1
    return stats


def main(argv: list[str] | None = None) -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--db-path", type=Path, default=None, help="反馈 SQLite 路径（默认读取 DATA_DIR）")
    sub = cli.add_subparsers(dest="command", required=True)
    sub.add_parser("report", help="生成 Bad Case 统计与归因报告").add_argument("--output-dir", type=Path, default=Path("data/evaluation/bad_cases"), help="报告输出目录（固定输出 report.json 与 report.md）")
    tc = sub.add_parser("triage", help="录入人工归因、修复状态与参考答案")
    tc.add_argument("--feedback-id", required=True)
    tc.add_argument("--category", choices=VALID_CATEGORIES, default=None)
    tc.add_argument("--status", choices=VALID_STATUSES, default=None)
    tc.add_argument("--expected-answer", default=None)
    ec = sub.add_parser("export-gold", help="导出 Bad Case 到现有 GoldCase 评测集格式")
    ec.add_argument("--gold-out", type=Path, default=Path("data/evaluation/bad_cases_gold.json"))
    ec.add_argument("--predictions-out", type=Path, default=None)
    ec.add_argument("--only-triaged", action="store_true", help="仅导出已人工归因的记录")
    sub.add_parser("sync-eval", help="根据 evaluate_rag.py 的 results.json 回写状态").add_argument("--eval-results", type=Path, required=True)

    args = cli.parse_args(argv)
    if args.command == "report":
        report = build_report(db_path=args.db_path)
        args.output_dir.mkdir(parents=True, exist_ok=True)
        (args.output_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        (args.output_dir / "report.md").write_text(format_report_markdown(report), encoding="utf-8")
        m = report["metrics"]
        print(f"报告已生成：{args.output_dir} | 负反馈率={m['negative_feedback_rate']:.2%} 修复率={m['bad_case_fix_rate']:.2%} 复发率={m['recurrence_rate']:.2%}")
        return 0
    if args.command == "triage":
        if not update_bad_case_triage(args.feedback_id, category=args.category, bad_case_status=args.status, expected_answer=args.expected_answer, db_path=args.db_path):
            print(f"ERROR: 未找到 feedback_id={args.feedback_id} 或未指定更新字段", file=sys.stderr)
            return 1
        print(f"已更新 feedback_id={args.feedback_id}")
        return 0
    if args.command == "export-gold":
        gc, pc = export_bad_cases_to_eval(db_path=args.db_path, gold_out=args.gold_out, predictions_out=args.predictions_out, only_triaged=args.only_triaged)
        print(f"导出完成：gold={gc} ({args.gold_out}), predictions={pc}")
        return 0
    if args.command == "sync-eval":
        s = sync_eval_results(eval_results_path=args.eval_results, db_path=args.db_path)
        print(f"状态同步完成：verified={s['verified']} reopened={s['reopened']} unchanged={s['unchanged']}")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
