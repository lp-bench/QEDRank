#!/usr/bin/env python3
"""Progress of a running evaluation, read from Inspect's live sample buffer (the finished
samples only reach the .eval log at the end of the run).  Per sample: time since its first
event, the session records so far, model calls, tokens and cost so far, tool use, the latest
tool calls and the files the agent wrote.  Read-only; safe while the run goes on.

usage: scripts/progress.py LOG_DIR [--tail N]      (on the machine that runs the evaluation,
       or one that shares its home directory, e.g. a cluster's login node)"""
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import yaml
from inspect_ai.log._recorders.buffer import SampleBufferDatabase

ROOT = Path(__file__).resolve().parent.parent


def short(value: object, n: int = 160) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 3] + "..."


def call_summary(function: str, args: dict) -> str:
    for key in ("command", "file_path", "query", "url", "pattern", "description", "prompt"):
        if key in args:
            return f"{function}: {short(args[key])}"
    return f"{function}: {short(args)}"


def main() -> None:
    log_dir = Path(sys.argv[1]).resolve()
    tail = int(sys.argv[sys.argv.index("--tail") + 1]) if "--tail" in sys.argv else 8
    prices_file = ROOT / "data" / "model_prices.yml"
    prices = yaml.safe_load(prices_file.read_text()) if prices_file.exists() else {}
    evals = sorted(log_dir.glob("*.eval"))
    if not evals:
        sys.exit(f"{log_dir}: no .eval log yet")
    for ev in evals:
        try:
            sb = SampleBufferDatabase(str(ev), create=False, read_only=True)
            samples = sb.get_samples()
        except Exception as ex:
            print(f"{ev.name}: no live buffer ({type(ex).__name__}): the run has ended or not started")
            continue
        if not samples or samples == "NotModified" or not samples.samples:
            print(f"{ev.name}: no sample has started")
            continue
        for s in samples.samples:
            data = sb.get_sample_data(s.id, s.epoch)
            store = sb.get_sample_store(s.id, s.epoch) or {}
            if data is None:
                print(f"{s.id}: finished (no longer in the buffer)")
                continue
            att = {a.hash: a.content for a in data.attachments}

            def resolve(v: object) -> object:
                if isinstance(v, str) and v.startswith("attachment://"):
                    return att.get(v.removeprefix("attachment://"), v)
                return v

            # an event is logged again when it changes (a model call when it starts and when it
            # ends): keep the last version of each
            latest: dict[str, dict] = {}
            for e in data.events:
                latest[e.event_id] = e.event
            events = list(latest.values())
            stamps = [e["timestamp"] for e in events if e.get("timestamp")]
            models = [e for e in events if e.get("event") == "model" and e.get("output")]
            usage: Counter = Counter()
            cost = 0.0
            calls: list[tuple[str, dict]] = []
            last_text = ""
            for e in models:
                u = (e["output"] or {}).get("usage") or {}
                for k in ("input_tokens", "output_tokens", "input_tokens_cache_write", "input_tokens_cache_read"):
                    usage[k] += u.get(k) or 0
                p = prices.get(e.get("model", "")) or prices.get(f"anthropic/{e.get('model', '')}") or {}
                cost += sum((u.get(k) or 0) * p.get(pk, 0) for k, pk in (
                    ("input_tokens", "input"), ("output_tokens", "output"),
                    ("input_tokens_cache_write", "input_cache_write"), ("input_tokens_cache_read", "input_cache_read"))) / 1e6
                for choice in (e["output"].get("choices") or [])[:1]:
                    msg = choice.get("message") or {}
                    for c in msg.get("tool_calls") or []:
                        args = c.get("arguments") or {}
                        calls.append((c.get("function", "?"), {k: resolve(v) for k, v in args.items()}))
                    content = msg.get("content")
                    text = resolve(content) if isinstance(content, str) else " ".join(
                        str(resolve(x.get("text", ""))) for x in content or [] if isinstance(x, dict) and x.get("type") == "text")
                    if text and str(text).strip():
                        last_text = str(text)
            # the live buffer does not carry the store's session records, so the sessions come
            # from the solver's "session N" spans; model calls belong to the latest span begun
            # before them
            spans = sorted((e["timestamp"], str(e.get("name"))) for e in events
                           if e.get("event") == "span_begin" and str(e.get("name", "")).startswith("session "))
            per: dict[str, list[int]] = {name: [0, 0] for _, name in spans}
            for e in models:
                before = [name for t, name in spans if t <= e.get("timestamp", "")]
                if before:
                    per[before[-1]][0] += 1
                    per[before[-1]][1] += ((e["output"] or {}).get("usage") or {}).get("output_tokens") or 0
            records = {f"session {r.get('session')}": r for r in store.get("sessions", [])}
            start = datetime.fromisoformat(stamps[0]) if stamps else None
            now = datetime.now(timezone.utc)
            hours = (now - start).total_seconds() / 3600 if start else None
            elapsed = "?" if hours is None else f"{hours * 60:.0f} min" if hours < 2 else f"{hours:.1f} h"
            last_event = f"{(now - datetime.fromisoformat(stamps[-1])).total_seconds() / 60:.0f} min ago" if stamps else "?"
            current = spans[-1][1] if spans else "?"
            print(f"== {s.id} (epoch {s.epoch}): running {elapsed}, last event {last_event}; {current} in progress")
            for t, name in spans:
                calls_n, out = per[name]
                line = f"   {name} (from {t[11:16]} UTC): {calls_n} model calls, {out:,} output tokens"
                r = records.get(name)
                if r:
                    line += f", ended by {r.get('ended_by')}, passed={r.get('passed')}, {short('; '.join(r.get('errors') or []), 80)}"
                print(line)
            print(f"   model calls {len(models)}, output tokens {usage['output_tokens']:,}, cache reads "
                  f"{usage['input_tokens_cache_read']:,}, cache writes {usage['input_tokens_cache_write']:,}; cost so far ${cost:,.2f}")
            print(f"   tool calls {len(calls)}: " + ", ".join(f"{f} {n}" for f, n in Counter(f for f, _ in calls).most_common()))
            written = sorted({str(a.get("file_path")) for f, a in calls if f in ("Write", "Edit") and a.get("file_path")})
            if written:
                print(f"   files written ({len(written)}): " + ", ".join(written[-12:]))
            print(f"   latest tool calls:")
            for f, a in calls[-tail:]:
                print(f"     {call_summary(f, a)}")
            if last_text:
                print(f"   latest text: {short(last_text, 600)}")


if __name__ == "__main__":
    main()
