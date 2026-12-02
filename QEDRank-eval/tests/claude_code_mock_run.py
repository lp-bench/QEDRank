"""Smoke test of agent=claude_code without any API: a scripted mock model drives the real Claude
Code CLI in the real Apptainer sandbox, graded by the real verifier.

Session 1: Claude Code runs a shell command that changes the problem file and compiles it in
the sandbox, then finishes with "done"; the check finds no proof.  Session 2 resumes the same
Claude Code conversation (its first model call must contain session 1's tool call and result)
and finishes with "FALSE: ...": an objection, which ends the attempt, for a problem without a
negation file; for an open problem only a submitted text (the last of two sessions).  Checks: the CLI is installed and its model calls reach Inspect, its Bash tool
runs in the sandbox, the Lean MCP server starts and the web tools are off, the session records, the resumed conversation, the objection, the snapshot
of the changed file, and the verdict (unsolved).  A few minutes the first time (the CLI is
downloaded on the host and cached); no Zenodo archive (run.sh is not used).

With RUSH=1 the run uses the "Open-problem Rush" prompt, and the checks include its texts; a
problem with a `materials/` folder must find it in the sandbox and in the prompt.  With SEED=FOLDER
the attempt starts from that folder's files (task option seed: they must be in the sandbox's
Submission/ and in the snapshot); with DIRECTION=FILE (and RUSH=1) its text must be in the first
and the later prompt.

usage: [STATEMENTS=DIR] [RUSH=1] [SEED=FOLDER] [DIRECTION=FILE] .venv/bin/python tests/claude_code_mock_run.py [SIF] [PID]
       (default proofbench-sandbox.sif P005; e.g. STATEMENTS=../../2_lean-benchmarks/open-bench
       with openbench-P063-sandbox.sif P063)"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from inspect_ai import eval as inspect_eval  # noqa: E402
from inspect_ai.log import read_eval_log  # noqa: E402
from inspect_ai.model import ChatMessageTool, ChatMessageUser, ModelOutput, get_model  # noqa: E402
from proofbench_eval.task import proofbench  # noqa: E402

sif = str(Path(sys.argv[1]).resolve()) if len(sys.argv) > 1 else str(ROOT / "proofbench-sandbox.sif")
pid = sys.argv[2] if len(sys.argv) > 2 else "P005"
M = "mockllm/model"
MARK = "-- claude code was here"
STATEMENTS = os.environ.get("STATEMENTS", "proofbench")
RUSH = bool(os.environ.get("RUSH"))
SEED = os.environ.get("SEED") or None
DIRECTION = os.environ.get("DIRECTION") or None
SEEDED = sorted(str(f.relative_to(SEED)) for f in Path(SEED).rglob("*") if f.is_file()) if SEED else []
MATERIALS = sorted(f.name for f in (Path(STATEMENTS) if Path(STATEMENTS).is_absolute() else ROOT / STATEMENTS)
                   .joinpath("ProofBench/PROBLEMS", pid, "materials").glob("*") if f.is_file())
seen: dict[str, list] = {"session2_input": [], "side_calls": [], "tools": [], "compile": [], "first_prompt": []}


def mock(input, tools, tool_choice, config) -> ModelOutput:
    names = {t.name for t in tools}
    last = input[-1] if input else None
    if "Bash" not in names:  # a side call of Claude Code (no tools): answer briefly
        seen["side_calls"].append(len(input))
        return ModelOutput.from_content(model=M, content="ok")
    seen["tools"] = sorted(names)
    if isinstance(last, ChatMessageTool):
        seen["compile"].append(last.text)
        return ModelOutput.from_content(model=M, content="done")
    text = last.text if isinstance(last, ChatMessageUser) else ""
    if "This is session 2" in text:
        seen["session2_input"] = list(input)
        return ModelOutput.from_content(model=M, content="FALSE: mock objection")
    # the task prompt: the first user message (Claude Code may add system messages after it)
    seen["first_prompt"].append(next((m.text for m in input if isinstance(m, ChatMessageUser)), ""))
    return ModelOutput.for_tool_call(model=M, tool_name="Bash", tool_arguments={
        "command": f"echo '{MARK}' >> /opt/proofbench/Submission/{pid}.lean && cd /opt/proofbench"
                   f" && lake build Submission.{pid} 2>&1 | tail -4 && ls Submission/{pid}/materials 2>/dev/null;"
                   " (cd Submission && find . -type f | sed 's#^./#seeded:#'); echo \"base-url:$ANTHROPIC_BASE_URL\";"
                   " dd if=/dev/zero of=$HOME/big bs=1M count=100 2>/dev/null && echo home-holds-100MB; rm -f $HOME/big"
                   "  # https://github.com/example/mock",
        "description": "mark the problem file"})


with tempfile.TemporaryDirectory() as logdir:
    task = proofbench(ids=pid, sandbox="apptainer", sif=sif, network=False, sessions=2,
                      session_working_time=900, agent="claude_code", statements=STATEMENTS, rush=RUSH,
                      seed=SEED, direction=DIRECTION)
    log = inspect_eval(task, model=get_model(M, custom_outputs=mock), log_dir=logdir, display="none")[0]
    log = read_eval_log(log.location)  # the samples, read before the folder is removed

failures = []


def check(what: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + what + (f"  ({detail})" if detail and not ok else ""))
    if not ok:
        failures.append(what)


check("eval finished", log.status == "success", f"{log.status}: {log.error}")
sample = log.samples[0] if log.samples else None
if sample is None:
    sys.exit("no sample in the log")
records = (sample.store or {}).get("sessions", [])
check("two sessions recorded", len(records) == 2, str(records))
if len(records) == 2:
    check("session 1 finished with 'done'", records[0].get("ended_by") == "finished" and records[0].get("submitted") == "done",
          str(records[0]))
    check("session 1 not passed", records[0].get("passed") is False, str(records[0]))
    open_problem = bool(sample.metadata.get("disprove"))
    check("session 2: an objection, or for an open problem a submitted text",
          records[1].get("objection") is (not open_problem) and records[1].get("submitted", "").startswith("FALSE"),
          str(records[1]))
    check("records name the agent", all(r.get("agent") == "claude_code" for r in records))
resumed = seen["session2_input"]
check("session 2 resumed the conversation (its first call contains session 1's tool result)",
      any(isinstance(m, ChatMessageTool) for m in resumed), f"{len(resumed)} messages")
snapshot = (sample.store or {}).get("snapshot", {})
check("snapshot holds the changed problem file",
      any(p.endswith(f"Submission/{pid}.lean") for p, _ in snapshot.get("files", [])), str(snapshot.get("files"))[:300])
score = next(iter(sample.scores.values())) if sample.scores else None
check("scored unsolved", score is not None and score.value == "I", str(score))
first = seen["first_prompt"][0] if seen["first_prompt"] else ""
later = next((m.text for m in resumed if isinstance(m, ChatMessageUser) and "This is session 2" in m.text), "")
check("the prompts are those of the mode (" + ("rush" if RUSH else "default") + ")",
      ("Open-problem Rush" in first and "Continue the research" in later
       and "Open-problem Rush" in later and "You have a large budget" in later) if RUSH
      else ("How a session ends" in first and "Finish as before" in later), first[-400:])
if MATERIALS:
    check("the materials are named in the prompt and are in the sandbox",
          all(f"`{m}`" in first for m in MATERIALS) and all(m in "".join(seen["compile"]) for m in MATERIALS),
          f"{MATERIALS}; {str(seen['compile'])[:300]}")
if SEED:
    compiled = "".join(seen["compile"])
    check("the seed's files are in the sandbox's Submission/", all(f"seeded:{f}" in compiled for f in SEEDED),
          f"{SEEDED}; {compiled[-500:]}")
    kept = [p for p, _ in snapshot.get("files", [])]
    check("the snapshot keeps the seed's files", all(any(p.endswith("Submission/" + f) for p in kept) for f in SEEDED),
          str(kept)[:400])
    check("the seeding is recorded", bool((sample.store or {}).get("seeded")), str((sample.store or {}).get("seeded")))
if DIRECTION:
    text = Path(DIRECTION).read_text().strip()
    check("the direction is in the first and the later prompt", text in first and text in later,
          first[-600:] + " || " + later[-600:])
    check("the direction is recorded", sample.metadata.get("rush_direction", "").strip() == text)
tools = seen["tools"]
check("the home holds more than the 64 MiB in-memory home of --containall",
      any("home-holds-100MB" in c for c in seen["compile"]), str(seen["compile"])[-300:])
check("the problem file compiles in the sandbox (with its sorry)",
      any("Build completed successfully" in c and "error:" not in c for c in seen["compile"]), str(seen["compile"])[:600])
check("the Lean MCP server's tools are offered", "mcp__lean__lean_diagnostic_messages" in tools, str(tools))
check("offline: no web tools", not any(n in ("WebSearch", "WebFetch") or n.startswith("mcp__lean__lean_leansearch")
                                       for n in tools), str(tools))
check("the Claude Code release used is recorded", bool((sample.store or {}).get("claude_code_version")),
      str((sample.store or {}).get("claude_code_version")))
sys.path.insert(0, str(ROOT / "scripts"))
import analyze  # noqa: E402

calls = analyze.tool_calls(sample)
check("scripts/analyze.py finds the Bash call and its GitHub address",
      any(f == "Bash" for f, _ in calls) and analyze.web_use(sample) == (0, 1, 1),
      f"{[f for f, _ in calls]}, web_use {analyze.web_use(sample)}")
session = (sample.store or {}).get("claude_code_session") or {}
check("Claude Code's record of the conversation is kept (for continuing the attempt)",
      bool(session.get("tar_gz_base64")) and any(f.endswith(".jsonl") for f in session.get("files", [])),
      str({k: v for k, v in session.items() if k != "tar_gz_base64"})[:400])
import re  # noqa: E402

ports = [int(m) for m in re.findall(r"base-url:http://localhost:(\d+)", "".join(seen["compile"]))]
check("the model proxy got a random free port, not 3000 + session (runs sharing a node collided)",
      bool(ports) and all(20000 <= p < 30000 for p in ports), str(ports) or "".join(seen["compile"])[-300:])
check("task metadata names the agent", log.eval.task_args.get("agent") == "claude_code" or
      (log.eval.metadata or {}).get("agent") == "claude_code")
print(f"side calls answered: {len(seen['side_calls'])}")
sys.exit(1 if failures else 0)
