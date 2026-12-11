"""调用已启动的 QY-RAG Web 问答服务批量回答 60 题并保存结果用于评分。

严格只读取仅问题版文件（默认 data/evaluation/answer_quality/rag_questions_60.md），
不读取任何评审参考答案文件。支持自动处理 `[接上一轮 Qxx]` 多轮上下文追问、断点续跑与
JSON / Markdown 双格式输出。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any
from urllib import error as urlerror
from urllib import request as urlrequest

QUESTION_LINE_RE = re.compile(r"^(Q\d+)\.\s*(.+?)\s*$")
FOLLOWUP_PREFIX_RE = re.compile(r"^\[接上一轮\s+(Q\d+)\]\s*(.+)$")


def parse_questions_file(path: Path) -> list[dict[str, str | None]]:
    """从仅问题版 Markdown 文件解析题目列表。"""
    if not path.is_file():
        raise FileNotFoundError(f"问题文件不存在: {path}")
    items: list[dict[str, str | None]] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        match = QUESTION_LINE_RE.match(raw_line.strip())
        if not match:
            continue
        qid, text = match.group(1), match.group(2)
        parent_qid: str | None = None
        clean_question = text
        followup = FOLLOWUP_PREFIX_RE.match(text)
        if followup:
            parent_qid = followup.group(1)
            clean_question = followup.group(2).strip()
        items.append({
            "question_id": qid,
            "raw_question": text,
            "question": clean_question,
            "followup_of": parent_qid,
        })
    if not items:
        raise ValueError(f"未在文件中解析到任何题目（期望格式 `Q01. ...`）: {path}")
    return items


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 90.0,
) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urlrequest.Request(url, data=data, headers=headers, method=method)
    with urlrequest.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8")
    return json.loads(body)


def _http_answer_stream(
    url: str,
    *,
    payload: dict[str, Any],
    timeout: float = 90.0,
) -> tuple[dict[str, Any], dict[str, int]]:
    """调用与 Web 前端完全一致的 POST /answer/stream SSE 接口并返回最终结果与分阶段耗时。"""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Accept": "text/event-stream",
        "Content-Type": "application/json; charset=utf-8",
    }
    req = urlrequest.Request(url, data=data, headers=headers, method="POST")
    event_name: str | None = None
    data_lines: list[str] = []
    final_result: dict[str, Any] | None = None
    error_payload: dict[str, Any] | None = None
    retrieval_ms = 0
    gen_started: float | None = None
    first_delta_at: float | None = None
    ttft_ms = 0
    decode_ms = 0

    def _dispatch(ev: str | None, raw_data: str) -> None:
        nonlocal final_result, error_payload, retrieval_ms, gen_started, first_delta_at, ttft_ms, decode_ms
        if not raw_data:
            return
        parsed = json.loads(raw_data)
        if ev == "progress":
            step = parsed.get("step")
            if step == "retrieve_done":
                retrieval_ms = int(parsed.get("elapsed_ms") or 0)
            elif step == "generate_start":
                gen_started = perf_counter()
            elif step == "generate_done":
                now = perf_counter()
                if first_delta_at is not None:
                    decode_ms = round((now - first_delta_at) * 1000)
                elif gen_started is not None:
                    ttft_ms = round((now - gen_started) * 1000)
        elif ev == "delta":
            if first_delta_at is None and gen_started is not None:
                first_delta_at = perf_counter()
                ttft_ms = round((first_delta_at - gen_started) * 1000)
        elif ev == "result":
            final_result = parsed
        elif ev == "error":
            error_payload = parsed

    with urlrequest.urlopen(req, timeout=timeout) as resp:
        for raw_line in resp:
            line = raw_line.decode("utf-8").rstrip("\r\n")
            if not line:
                if event_name is not None or data_lines:
                    _dispatch(event_name, "\n".join(data_lines))
                event_name = None
                data_lines = []
            elif line.startswith("event:"):
                event_name = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:"):].strip())
        if event_name is not None or data_lines:
            _dispatch(event_name, "\n".join(data_lines))

    if error_payload is not None:
        raise RuntimeError(f"SSE error ({error_payload.get('status')}): {error_payload.get('error')} - {error_payload.get('message')}")
    if final_result is None:
        raise RuntimeError("SSE stream ended without a result event")
    timings = {
        "retrieval_ms": retrieval_ms,
        "ttft_ms": ttft_ms,
        "decode_ms": decode_ms,
    }
    return final_result, timings


def check_health(base_url: str) -> dict[str, Any]:
    """检查 Web 后端健康状态并读取推荐客户端超时。"""
    health_url = f"{base_url.rstrip('/')}/health"
    return _http_json(health_url, method="GET", timeout=10.0)


def _clip_history_text(text: str, limit: int = 800) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + "…"


def _write_markdown_report(path: Path, meta: dict[str, Any], results: list[dict[str, Any]]) -> None:
    lines = [
        "# QY-RAG 自动问答结果（待评分版）",
        "",
        f"- **生成时间**：{meta['finished_at']}",
        f"- **服务地址**：`{meta['base_url']}`",
        f"- **问题来源**：`{meta['questions_file']}`",
        f"- **题量统计**：共 {meta['total']} 题（成功 {meta['succeeded']} 题，失败 {meta['failed']} 题）",
        "",
        "---",
        "",
    ]
    for row in results:
        qid = row["question_id"]
        status = row.get("status") or ("error" if row.get("error") else "unknown")
        elapsed = row.get("elapsed_ms", 0)
        lines.append(f"### {qid}（状态：`{status}`｜耗时：{elapsed} ms）")
        lines.append("")
        lines.append(f"**问题**：{row['raw_question']}")
        if row.get("rewritten_question"):
            lines.append(f"**改写后问题**：{row['rewritten_question']}")
        lines.append("")
        if row.get("error"):
            lines.append(f"**错误**：`{row['error']}`")
        else:
            lines.append("**RAG 回答**：")
            lines.append(row.get("answer") or "（空回答）")
            cits = row.get("citations") or []
            if cits:
                cit_strs = []
                for c in cits:
                    title = c.get("source_pdf_name") or c.get("doc_id") or "未知文档"
                    pages = c.get("page_numbers") or []
                    page_text = f"第 {', '.join(str(p) for p in pages)} 页" if pages else ""
                    cit_strs.append(f"《{title}》{page_text}")
                lines.append("")
                lines.append(f"**引用来源**：{'；'.join(cit_strs)}")
            imgs = row.get("images") or []
            if imgs:
                img_strs = [img.get("asset_ref") or img.get("original_url") or "" for img in imgs]
                lines.append(f"**返回图片**：{', '.join(s for s in img_strs if s)}")
        lines.append("")
        lines.append("---")
        lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


def _save_outputs(
    out_json: Path,
    out_md: Path,
    meta: dict[str, Any],
    results: list[dict[str, Any]],
) -> None:
    out_json.parent.mkdir(parents=True, exist_ok=True)
    payload = {"meta": meta, "results": results}
    out_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_markdown_report(out_md, meta, results)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:8000",
        help="已启动的 QY-RAG Web 服务地址（默认 http://127.0.0.1:8000）",
    )
    parser.add_argument(
        "--questions",
        default="data/evaluation/answer_quality/rag_questions_60.md",
        help="仅问题版 Markdown 文件路径（严禁传入含答案文件）",
    )
    parser.add_argument(
        "--out-json",
        default="data/evaluation/answer_quality/runs/web_qa_60_answers.json",
        help="保存机器可读 JSON 结果的路径",
    )
    parser.add_argument(
        "--out-md",
        default="data/evaluation/answer_quality/runs/web_qa_60_answers.md",
        help="保存人工评审 Markdown 结果的路径",
    )
    parser.add_argument("--top-k", type=int, default=8, help="传递给 /answer 的 top_k（默认 8）")
    parser.add_argument("--timeout", type=float, default=None, help="单题请求超时秒数（默认跟随 /health）")
    parser.add_argument("--ids", default="", help="仅运行指定题号，逗号分隔，如 Q01,Q02,Q03")
    parser.add_argument("--limit", type=int, default=0, help="仅运行前 N 题（0 表示全部）")
    parser.add_argument("--resume", action="store_true", help="断点续跑：跳过 --out-json 中已成功的题目")
    parser.add_argument("--with-contexts", action="store_true", help="额外调用 /search 落盘 retrieved_contexts 供忠实度评审")
    parser.add_argument("--dry-run", action="store_true", help="仅解析题目并检查配置，不发送 HTTP 请求")
    args = parser.parse_args(argv)

    questions_path = Path(args.questions)
    if "reviewer" in questions_path.name.lower():
        print("错误：检测到文件名包含 reviewer，禁止将含参考答案的文件喂给 RAG 系统。", file=sys.stderr)
        return 2

    items = parse_questions_file(questions_path)
    if args.ids.strip():
        wanted = {x.strip() for x in args.ids.split(",") if x.strip()}
        items = [it for it in items if it["question_id"] in wanted]
    if args.limit and args.limit > 0:
        items = items[: args.limit]

    if args.dry_run:
        print(f"[DRY-RUN] 成功解析 {len(items)} 道题（来源：{questions_path}）")
        for it in items[:5]:
            tag = f" [多轮接 {it['followup_of']}]" if it["followup_of"] else ""
            print(f"  {it['question_id']}{tag}: {it['question']}")
        return 0

    try:
        health = check_health(args.base_url)
    except Exception as exc:
        print(
            f"无法连接到 QY-RAG Web 服务 ({args.base_url}/health): {exc}\n"
            "请先启动 Web 服务：\n"
            "  python -m dotenv -f .env run --override -- python -m uvicorn qy_rag.api.main:app --host 127.0.0.1 --port 8000",
            file=sys.stderr,
        )
        return 1

    timeout_sec = args.timeout or float(health.get("client_timeout_seconds") or 90.0)
    print(f"已连接 {args.base_url}（单题超时：{timeout_sec:.0f}s），准备执行 {len(items)} 道题...")

    out_json = Path(args.out_json)
    out_md = Path(args.out_md)
    existing_by_id: dict[str, dict[str, Any]] = {}
    if args.resume and out_json.is_file():
        prev = json.loads(out_json.read_text(encoding="utf-8"))
        for row in prev.get("results", []):
            if row.get("question_id") and not row.get("error"):
                existing_by_id[row["question_id"]] = row
        print(f"断点续跑：已加载 {len(existing_by_id)} 道历史成功结果。")

    results: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = dict(existing_by_id)
    started_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

    for idx, it in enumerate(items, 1):
        qid = str(it["question_id"])
        if qid in existing_by_id:
            print(f"[{idx:02d}/{len(items):02d}] {qid} 已存在，跳过")
            results.append(existing_by_id[qid])
            continue

        history: list[dict[str, str]] = []
        parent_qid = it["followup_of"]
        if parent_qid and parent_qid in by_id and not by_id[parent_qid].get("error"):
            parent_row = by_id[parent_qid]
            parent_q = _clip_history_text(str(parent_row["question"]))
            parent_a = _clip_history_text(str(parent_row.get("answer") or ""))
            if parent_q and parent_a:
                history = [
                    {"role": "user", "content": parent_q},
                    {"role": "assistant", "content": parent_a},
                ]

        payload: dict[str, Any] = {
            "question": it["question"],
        }
        if args.top_k != 8:
            payload["top_k"] = args.top_k
        if history:
            payload["history"] = history

        t0 = perf_counter()
        row: dict[str, Any] = {
            "question_id": qid,
            "raw_question": it["raw_question"],
            "question": it["question"],
            "followup_of": parent_qid,
            "history_turns": len(history),
        }
        try:
            resp, timings = _http_answer_stream(
                f"{args.base_url.rstrip('/')}/answer/stream",
                payload=payload,
                timeout=timeout_sec,
            )
            elapsed_ms = round((perf_counter() - t0) * 1000)
            row.update({
                "status": resp.get("status"),
                "answer": resp.get("answer"),
                "citations": resp.get("citations", []),
                "images": resp.get("images", []),
                "rewritten_question": resp.get("rewritten_question"),
                "token_usage": resp.get("token_usage"),
                "retrieval_ms": timings["retrieval_ms"],
                "ttft_ms": timings["ttft_ms"],
                "decode_ms": timings["decode_ms"],
                "elapsed_ms": elapsed_ms,
                "error": None,
            })
            if args.with_contexts:
                search_payload: dict[str, Any] = {"question": resp.get("rewritten_question") or it["question"]}
                if args.top_k != 8:
                    search_payload["top_k"] = args.top_k
                search_resp = _http_json(
                    f"{args.base_url.rstrip('/')}/search",
                    method="POST",
                    payload=search_payload,
                    timeout=timeout_sec,
                )
                row["retrieved_contexts"] = [
                    str(win.get("content") or "")
                    for win in search_resp.get("evidence_windows", [])
                    if str(win.get("content") or "").strip()
                ]
            print(
                f"[{idx:02d}/{len(items):02d}] {qid} 完成 ({row['status']}, "
                f"检索={timings['retrieval_ms']}ms, TTFT={timings['ttft_ms']}ms, "
                f"Decode={timings['decode_ms']}ms, 总计={elapsed_ms}ms)"
            )
        except urlerror.HTTPError as exc:
            elapsed_ms = round((perf_counter() - t0) * 1000)
            detail = exc.read().decode("utf-8", errors="replace")
            row.update({"status": "http_error", "elapsed_ms": elapsed_ms, "error": f"HTTP {exc.code}: {detail}"})
            print(f"[{idx:02d}/{len(items):02d}] {qid} 失败 (HTTP {exc.code}, {elapsed_ms} ms)")
        except Exception as exc:
            elapsed_ms = round((perf_counter() - t0) * 1000)
            row.update({"status": "error", "elapsed_ms": elapsed_ms, "error": f"{type(exc).__name__}: {exc}"})
            print(f"[{idx:02d}/{len(items):02d}] {qid} 失败 ({type(exc).__name__}, {elapsed_ms} ms)")

        results.append(row)
        by_id[qid] = row

        # 每题落盘一次，防止中途中断丢失进度
        meta = {
            "started_at": started_iso,
            "finished_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            "base_url": args.base_url,
            "questions_file": questions_path.as_posix(),
            "top_k": args.top_k,
            "total": len(results),
            "succeeded": sum(1 for r in results if not r.get("error")),
            "failed": sum(1 for r in results if r.get("error")),
        }
        _save_outputs(out_json, out_md, meta, results)

    print(f"\n全部完成！结果已保存：\n  JSON: {out_json}\n  Markdown: {out_md}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
