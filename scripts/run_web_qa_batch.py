"""调用已启动的 QY-RAG Web 问答服务批量回答 60 题并保存结果用于评分。"""
from __future__ import annotations
import argparse, json, re, sys
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any
from urllib import error as urlerror, request as urlrequest

QUESTION_LINE_RE = re.compile(r"^(Q\d+)\.\s*(.+?)\s*$")
FOLLOWUP_PREFIX_RE = re.compile(r"^\[接上一轮\s+(Q\d+)\]\s*(.+)$")


def parse_questions_file(path: Path) -> list[dict[str, str | None]]:
    """从仅问题版 Markdown 文件解析题目列表。"""
    if not path.is_file():
        raise FileNotFoundError(f"问题文件不存在: {path}")
    items: list[dict[str, str | None]] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        if not (match := QUESTION_LINE_RE.match(raw_line.strip())):
            continue
        qid, text = match.group(1), match.group(2)
        followup = FOLLOWUP_PREFIX_RE.match(text)
        items.append({"question_id": qid, "raw_question": text,
                      "question": followup.group(2).strip() if followup else text,
                      "followup_of": followup.group(1) if followup else None})
    if not items:
        raise ValueError(f"未在文件中解析到任何题目（期望格式 `Q01. ...`）: {path}")
    return items


def _http_json(url: str, *, method: str = "GET", payload: dict[str, Any] | None = None, timeout: float = 90.0) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json", **({"Content-Type": "application/json; charset=utf-8"} if data is not None else {})}
    with urlrequest.urlopen(urlrequest.Request(url, data=data, headers=headers, method=method), timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_answer_stream(url: str, *, payload: dict[str, Any], timeout: float = 90.0, log_prefix: str = "") -> tuple[dict[str, Any], dict[str, int]]:
    """调用与 Web 前端完全一致的 POST /answer/stream SSE 接口并返回最终结果与分阶段耗时。"""
    req = urlrequest.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), method="POST",
                             headers={"Accept": "text/event-stream", "Content-Type": "application/json; charset=utf-8"})
    req_started = last_ts = perf_counter()
    event_name, data_lines, final_result, error_payload = None, [], None, None
    t = {k: 0 for k in ("connect_ms", "rewrite_ms", "retrieval_ms", "ttft_ms", "decode_ms", "post_delta_ms", "generate_server_ms", "finalize_ms", "delta_count")}
    marks: dict[str, float] = {}

    def _log(label: str, detail: str = "") -> None:
        if log_prefix:
            print(f"  {log_prefix} [+{round((perf_counter() - req_started) * 1000):6d}ms] {label}{f' ({detail})' if detail else ''}", flush=True)

    def _dispatch(ev: str | None, raw_data: str) -> None:
        nonlocal final_result, error_payload, last_ts
        if not raw_data:
            return
        now, parsed = perf_counter(), json.loads(raw_data)
        if ev == "progress":
            step = parsed.get("step")
            if step in ("rewrite_start", "retrieve_start", "generate_start"):
                marks[step] = now
                _log(step, f"距上步 {round((now - last_ts) * 1000)}ms")
            elif step == "rewrite_done":
                t["rewrite_ms"] = int(parsed.get("elapsed_ms") or 0)
                _log("rewrite_done", f"server={t['rewrite_ms']}ms, client={round((now - marks['rewrite_start']) * 1000) if 'rewrite_start' in marks else 0}ms")
            elif step == "retrieve_done":
                t["retrieval_ms"] = int(parsed.get("elapsed_ms") or 0)
                _log("retrieve_done", f"server={t['retrieval_ms']}ms, client={round((now - marks['retrieve_start']) * 1000) if 'retrieve_start' in marks else 0}ms, hits={parsed.get('hit_count')}")
            elif step == "generate_done":
                t["generate_server_ms"] = int(parsed.get("elapsed_ms") or 0)
                if "first_delta" in marks:
                    end = marks.get("last_delta", now)
                    t["decode_ms"], t["post_delta_ms"] = round((end - marks["first_delta"]) * 1000), round((now - end) * 1000)
                elif "generate_start" in marks:
                    t["ttft_ms"] = round((now - marks["generate_start"]) * 1000)
                _log("generate_done", f"server={t['generate_server_ms']}ms, TTFT={t['ttft_ms']}ms, Decode={t['decode_ms']}ms, 收尾校验={t['post_delta_ms']}ms, deltas={t['delta_count']}")
            else:
                _log(f"progress:{step}", f"距上步 {round((now - last_ts) * 1000)}ms")
            last_ts = now
        elif ev == "delta":
            t["delta_count"] += 1
            if "first_delta" not in marks:
                marks["first_delta"] = now
                if "generate_start" in marks:
                    t["ttft_ms"] = round((now - marks["generate_start"]) * 1000)
                _log("first_delta", f"TTFT={t['ttft_ms']}ms")
            marks["last_delta"] = now
        elif ev == "result":
            t["finalize_ms"], final_result, last_ts = round((now - last_ts) * 1000), parsed, now
            _log("result", f"status={parsed.get('status')}, 距上步={t['finalize_ms']}ms")
        elif ev == "error":
            error_payload, last_ts = parsed, now
            _log("error", f"status={parsed.get('status')}, error={parsed.get('error')}")

    with urlrequest.urlopen(req, timeout=timeout) as resp:
        last_ts = perf_counter()
        t["connect_ms"] = round((last_ts - req_started) * 1000)
        _log("http_connected", f"connect={t['connect_ms']}ms")
        for raw_line in resp:
            line = raw_line.decode("utf-8").rstrip("\r\n")
            if not line:
                if event_name is not None or data_lines:
                    _dispatch(event_name, "\n".join(data_lines))
                event_name, data_lines = None, []
            elif line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if event_name is not None or data_lines:
            _dispatch(event_name, "\n".join(data_lines))

    if error_payload is not None:
        raise RuntimeError(f"SSE error ({error_payload.get('status')}): {error_payload.get('error')} - {error_payload.get('message')}")
    if final_result is None:
        raise RuntimeError("SSE stream ended without a result event")
    return final_result, t


def check_health(base_url: str) -> dict[str, Any]:
    """检查 Web 后端健康状态并读取推荐客户端超时。"""
    return _http_json(f"{base_url.rstrip('/')}/health", method="GET", timeout=10.0)


def _clip_history_text(text: str, limit: int = 800) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + "…"


def _write_markdown_report(path: Path, meta: dict[str, Any], results: list[dict[str, Any]]) -> None:
    lines = [
        "# QY-RAG 自动问答结果（待评分版）", "", f"- **生成时间**：{meta['finished_at']}",
        f"- **服务地址**：`{meta['base_url']}`", f"- **问题来源**：`{meta['questions_file']}`",
        f"- **题量统计**：共 {meta['total']} 题（成功 {meta['succeeded']} 题，失败 {meta['failed']} 题）", "", "---", "",
    ]
    for row in results:
        status = row.get("status") or ("error" if row.get("error") else "unknown")
        lines.extend([f"### {row['question_id']}（状态：`{status}`｜耗时：{row.get('elapsed_ms', 0)} ms）", "", f"**问题**：{row['raw_question']}"])
        if row.get("rewritten_question"):
            lines.append(f"**改写后问题**：{row['rewritten_question']}")
        lines.append("")
        if row.get("error"):
            lines.append(f"**错误**：`{row['error']}`")
        else:
            lines.extend(["**RAG 回答**：", row.get("answer") or "（空回答）"])
            if cits := row.get("citations") or []:
                cit_strs = [f"《{c.get('source_pdf_name') or '未知文档'}》" + (f"第 {', '.join(str(p) for p in c['page_numbers'])} 页" if c.get("page_numbers") else "") for c in cits]
                lines.extend(["", f"**引用来源**：{'；'.join(cit_strs)}"])
            if imgs := [img.get("original_url") or "" for img in (row.get("images") or []) if img.get("original_url")]:
                lines.append(f"**返回图片**：{', '.join(imgs)}")
        lines.extend(["", "---", ""])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


def _save_outputs(out_json: Path, out_md: Path, meta: dict[str, Any], results: list[dict[str, Any]]) -> None:
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps({"meta": meta, "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_markdown_report(out_md, meta, results)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="已启动的 QY-RAG Web 服务地址（默认 http://127.0.0.1:8000）")
    parser.add_argument("--questions", default="data/evaluation/answer_quality/rag_questions_60.md", help="仅问题版 Markdown 文件路径（严禁传入含答案文件）")
    parser.add_argument("--out-json", default="data/evaluation/answer_quality/runs/web_qa_60_answers.json", help="保存机器可读 JSON 结果的路径")
    parser.add_argument("--out-md", default="data/evaluation/answer_quality/runs/web_qa_60_answers.md", help="保存人工评审 Markdown 结果的路径")
    parser.add_argument("--top-k", type=int, default=8, help="传递给 /answer 的 top_k（默认 8）")
    parser.add_argument("--timeout", type=float, default=None, help="单题请求超时秒数（默认跟随 /health）")
    parser.add_argument("--ids", default="", help="仅运行指定题号，逗号分隔，如 Q01,Q02,Q03")
    parser.add_argument("--limit", type=int, default=0, help="仅运行前 N 题（0 表示全部）")
    parser.add_argument("--resume", action="store_true", help="断点续跑：跳过 --out-json 中已成功的题目")
    parser.add_argument("--no-contexts", action="store_true", help="不请求服务端导出证据快照 retrieved_contexts（默认同请求采集供 F/A 评审）")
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
        print(f"无法连接到 QY-RAG Web 服务 ({args.base_url}/health): {exc}\n请先启动 Web 服务：\n  python -m dotenv -f .env run --override -- python -m uvicorn qy_rag.api.main:app --host 127.0.0.1 --port 8000", file=sys.stderr)
        return 1

    timeout_sec = args.timeout or float(health.get("client_timeout_seconds") or 90.0)
    print(f"已连接 {args.base_url}（单题超时：{timeout_sec:.0f}s），准备执行 {len(items)} 道题...")
    out_json, out_md, existing_by_id = Path(args.out_json), Path(args.out_md), {}
    if args.resume and out_json.is_file():
        prev = json.loads(out_json.read_text(encoding="utf-8"))
        existing_by_id = {r["question_id"]: r for r in prev.get("results", []) if r.get("question_id") and not r.get("error")}
        print(f"断点续跑：已加载 {len(existing_by_id)} 道历史成功结果。")

    results, by_id = [], dict(existing_by_id)
    started_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    for idx, it in enumerate(items, 1):
        qid = str(it["question_id"])
        if qid in existing_by_id:
            print(f"[{idx:02d}/{len(items):02d}] {qid} 已存在，跳过")
            results.append(existing_by_id[qid])
            continue
        history, parent_qid = [], it["followup_of"]
        if parent_qid and parent_qid in by_id and not by_id[parent_qid].get("error"):
            pq, pa = _clip_history_text(str(by_id[parent_qid]["question"])), _clip_history_text(str(by_id[parent_qid].get("answer") or ""))
            if pq and pa:
                history = [{"role": "user", "content": pq}, {"role": "assistant", "content": pa}]
        payload: dict[str, Any] = {"question": it["question"]}
        if args.top_k != 8:
            payload["top_k"] = args.top_k
        if history:
            payload["history"] = history
        if not args.no_contexts:
            payload["include_evidence_snapshot"] = True

        t0 = perf_counter()
        print(f"[{idx:02d}/{len(items):02d}] {qid} 开始: {it['raw_question']}", flush=True)
        row: dict[str, Any] = {"question_id": qid, "raw_question": it["raw_question"], "question": it["question"],
                               "followup_of": parent_qid, "history_turns": len(history)}
        try:
            resp, timings = _http_answer_stream(f"{args.base_url.rstrip('/')}/answer/stream", payload=payload, timeout=timeout_sec, log_prefix=qid)
            elapsed_ms = round((perf_counter() - t0) * 1000)
            row.update({"status": resp.get("status"), "answer": resp.get("answer"), "citations": resp.get("citations", []),
                        "images": resp.get("images", []), "rewritten_question": resp.get("rewritten_question"),
                        "token_usage": resp.get("token_usage"), **timings, "elapsed_ms": elapsed_ms, "error": None})
            if not args.no_contexts:
                row["retrieved_contexts"] = list(resp.get("retrieved_contexts") or [])
            print(f"[{idx:02d}/{len(items):02d}] {qid} 完成 ({row['status']}, 连接={timings['connect_ms']}ms, 改写={timings['rewrite_ms']}ms, "
                  f"检索={timings['retrieval_ms']}ms, TTFT={timings['ttft_ms']}ms, Decode={timings['decode_ms']}ms, "
                  f"生成服务端={timings['generate_server_ms']}ms, 收尾校验={timings['post_delta_ms']}ms, deltas={timings['delta_count']}, 总计={elapsed_ms}ms)", flush=True)
        except urlerror.HTTPError as exc:
            elapsed_ms = round((perf_counter() - t0) * 1000)
            row.update({"status": "http_error", "elapsed_ms": elapsed_ms, "error": f"HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')}"})
            print(f"[{idx:02d}/{len(items):02d}] {qid} 失败 (HTTP {exc.code}, {elapsed_ms} ms)")
        except Exception as exc:
            elapsed_ms = round((perf_counter() - t0) * 1000)
            row.update({"status": "error", "elapsed_ms": elapsed_ms, "error": f"{type(exc).__name__}: {exc}"})
            print(f"[{idx:02d}/{len(items):02d}] {qid} 失败 ({type(exc).__name__}, {elapsed_ms} ms)")
        results.append(row)
        by_id[qid] = row
        meta = {"started_at": started_iso, "finished_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
                "base_url": args.base_url, "questions_file": questions_path.as_posix(), "top_k": args.top_k,
                "total": len(results), "succeeded": sum(1 for r in results if not r.get("error")), "failed": sum(1 for r in results if r.get("error"))}
        _save_outputs(out_json, out_md, meta, results)

    print(f"\n全部完成！结果已保存：\n  JSON: {out_json}\n  Markdown: {out_md}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
