#!/usr/bin/env python3
"""Summarise Inspect logs as a CSV: one row per sample attempt.

usage: scripts/analyze.py LOG_DIR [more LOG_DIRs]   -> writes LOG_DIR/results.csv and prints it
Columns: run, model, search, problem, epoch, correct, status, polarity, sessions_used,
provider_failures, session_ends, errors, tokens_in, tokens_cached, tokens_out, tokens_total, cost_usd, total_time_s,
working_time_s, tool_calls, tool_errors, model_calls, max_tokens_stops, refusals,
max_context, lines, proof_lines, compile_s, axioms, limit, objection, submitted, searches, urls,
lean_urls, agent.
agent is the agent of the run (task.py): inspect, or claude_code for the Claude Code CLI.
Claude Code runs its tools itself, so its log has no tool events: its tool calls are taken
from the model's replies (subagents included), its tool errors from the main conversation.
tokens_in counts every input token, cached or not (Inspect's input_tokens leaves out
the cache reads and writes that providers such as Anthropic report separately), so it
means the same for every model; tokens_cached is the part read from the prompt cache.
cost_usd is the cost Inspect computed per call at the list prices of
data/model_prices.yml (run.sh passes the file); empty when a model has no price
there (e.g. the free GWDG models) and for logs from before 2026-10-26.
status is C (correct), I (incorrect) or N (no answer: the provider or the sandbox ended an
unsolved attempt, see provider_retries in task.py); correct is 1 or 0, and empty for N, so the
rates of stats.py leave such attempts out (rerun those problems).
polarity is `prove`, or `disprove` when the grade is for the negation of an open
problem (Pxxx_DISPROVE.lean): the one that passed, else the one the agent edited.
sessions_used counts the sessions the model worked in; provider_failures the sessions
that ended in a provider error and were started again without counting.
session_ends lists how each session ended (submit, token, working, error,
provider_error, quota_error; agent=claude_code: finished instead of submit).
max_tokens_stops counts replies cut off by the per-reply cap (MAX_TOKENS in
run.sh; thinking counts against it), refusals the replies a safety classifier
declined.  max_context is the largest prompt of a single model call (input
tokens, cached or not): the context window a model needs for the attempt.
objection is 1 when the agent submitted a text starting with "FALSE:", the channel
for reporting a statement it believes false as formalized (problems without a
negation file; it ends the attempt, unsolved); submitted lists every submitted
text other than "done", so that informal remarks show up as well.  Review both
by hand.
searches counts the agent's web_search calls, urls the distinct web addresses in its
shell and Python commands (pages fetched with curl, repositories cloned), and code_urls
those among them that end in .lean or point into a GitHub repository: a solve with
code_urls > 0 may rest on a published formalization, which the analysis of runs with
search flags.
"""

import csv
import json
import re
import sys
from pathlib import Path

from inspect_ai.event import ModelEvent, ToolEvent
from inspect_ai.log import list_eval_logs, read_eval_log
from inspect_ai.model import ChatMessageTool

COLS = ["run", "model", "search", "problem", "epoch", "correct", "status", "polarity", "sessions_used", "provider_failures",
        "session_ends", "errors", "tokens_in",
        "tokens_cached", "tokens_out", "tokens_total", "cost_usd", "total_time_s", "working_time_s", "tool_calls", "tool_errors",
        "model_calls", "max_tokens_stops", "refusals", "max_context", "lines", "proof_lines", "compile_s", "axioms", "limit",
        "objection", "submitted", "searches", "urls", "code_urls", "agent"]
URL = re.compile(r"https?://[^\s'\"\\)>`]+")


def tool_calls(sample) -> list[tuple[str, dict]]:
    """(name, arguments) of every tool call: Inspect's tool events, or, for agent=claude_code,
    whose log has none, the tool calls in the model's replies."""
    calls = [(e.function, e.arguments) for e in sample.events if isinstance(e, ToolEvent)]
    if calls:
        return calls
    return [(c.function, c.arguments) for e in sample.events if isinstance(e, ModelEvent) and e.output
            for c in (e.output.message.tool_calls or [])]


def tool_errors(sample) -> int:
    errors = sum(isinstance(e, ToolEvent) and e.error is not None for e in sample.events)
    if errors or any(isinstance(e, ToolEvent) for e in sample.events):
        return errors
    return sum(isinstance(m, ChatMessageTool) and m.error is not None for m in sample.messages)


def web_use(sample) -> tuple[int, int, int]:
    """Web searches, distinct URLs in shell and Python commands (and pages fetched by Claude
    Code's WebFetch), and among them the .lean files and GitHub repository addresses (code the
    agent may have copied).  Tool names of both agents: web_search, bash, python (Inspect);
    WebSearch, Bash, WebFetch (agent=claude_code)."""
    searches, urls = 0, set()
    for function, arguments in tool_calls(sample):
        if function in ("web_search", "WebSearch"):
            searches += 1
        elif function in ("bash", "python", "Bash", "WebFetch"):
            urls.update(URL.findall(json.dumps(arguments)))
    code = sum(u.split("?")[0].endswith(".lean") or re.match(r"https?://([a-z.]*\.)?github(usercontent)?\.com/", u) is not None for u in urls)
    return searches, len(urls), code


def all_input(u) -> int:
    """Input tokens of a usage record, cached or not."""
    return (u.input_tokens or 0) + (u.input_tokens_cache_read or 0) + (u.input_tokens_cache_write or 0)


def max_context(sample) -> int:
    """Largest prompt of a single model call in the sample, in tokens."""
    largest = 0
    for e in sample.events:
        if isinstance(e, ModelEvent) and e.output and e.output.usage:
            largest = max(largest, all_input(e.output.usage))
    return largest


def cost(usage: dict) -> float | str:
    """Cost of all model calls at the prices Inspect was given; empty if a model had none."""
    costs = [u.total_cost for u in usage.values()]
    return round(sum(costs), 4) if costs and None not in costs else ""


def stop_reasons(sample) -> list[str]:
    return [e.output.stop_reason for e in sample.events if isinstance(e, ModelEvent) and e.output]


def rows_for(log_dir: Path):
    for info in list_eval_logs(str(log_dir)):
        log = read_eval_log(info, resolve_attachments=True)  # long tool arguments are stored apart
        for s in log.samples or []:
            sc = (s.scores or {}).get("lean_check")
            md = sc.metadata if sc and sc.metadata else {}
            usage = s.model_usage or {}
            sessions = (s.store or {}).get("sessions", [])
            searches, urls, code_urls = web_use(s)
            yield {
                "run": log_dir.name,
                "model": log.eval.model,
                "search": str(bool((log.eval.task_args or {}).get("search", False))).lower(),
                "problem": s.id,
                "epoch": s.epoch,
                "correct": int(sc.value == "C") if sc and sc.value != "N" else "",
                "status": sc.value if sc else "",
                "polarity": md.get("polarity", "prove" if md else ""),  # logs before disprove grading: prove
                "sessions_used": sum(1 for r in sessions if r.get("counted", True)),
                "provider_failures": sum(1 for r in sessions if not r.get("counted", True)),
                "session_ends": " ".join(str(r.get("ended_by", "")).split(":")[0] for r in sessions),
                "errors": " | ".join(md.get("errors", []))[:200] if md else (sc.explanation if sc else ""),
                "tokens_in": sum(all_input(u) for u in usage.values()),
                "tokens_cached": sum(u.input_tokens_cache_read or 0 for u in usage.values()),
                "tokens_out": sum(u.output_tokens for u in usage.values()),
                "tokens_total": sum(u.total_tokens for u in usage.values()),
                "cost_usd": cost(usage),
                "total_time_s": round(s.total_time or 0),
                "working_time_s": round(s.working_time or 0),
                "tool_calls": len(tool_calls(s)),
                "tool_errors": tool_errors(s),
                "model_calls": sum(isinstance(e, ModelEvent) for e in s.events),
                "max_tokens_stops": stop_reasons(s).count("max_tokens"),
                "refusals": stop_reasons(s).count("content_filter"),
                "max_context": max_context(s),
                "lines": md.get("lines", ""),
                "proof_lines": md.get("proof_lines", ""),
                "compile_s": md.get("compile_seconds", ""),
                "axioms": " ".join(md.get("axioms", [])),
                "limit": s.limit.type if s.limit else "",
                "objection": int(any(r.get("objection") for r in sessions)),
                "submitted": " | ".join(t for r in sessions if (t := r.get("submitted")) and t.lower() != "done")[:500],
                "searches": searches,
                "urls": urls,
                "code_urls": code_urls,
                "agent": (log.eval.task_args or {}).get("agent", "inspect"),
            }


def main() -> None:
    dirs = [Path(d) for d in sys.argv[1:]] or [Path("logs")]
    rows = [r for d in dirs if d.exists() for r in rows_for(d)]
    if not rows:
        print("no samples found in", ", ".join(map(str, dirs))); return
    out = dirs[0] / "results.csv"
    with out.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLS); w.writeheader(); w.writerows(rows)
    print(f"{len(rows)} attempts -> {out}")
    for r in rows:
        print(f"{r['model']:28} {r['problem']:6} ok={r['correct']} {r['polarity']:8} sessions={r['sessions_used']} "
              f"[{r['session_ends']}] tok={r['tokens_total']:>8} out={r['tokens_out']:>7} t={r['total_time_s']:>5}s "
              f"tools={r['tool_calls']:>3} tool_errors={r['tool_errors']:>2} lines={r['lines']}"
              + (" OBJECTION (statement false?)" if r["objection"] else ""))


if __name__ == "__main__":
    main()
