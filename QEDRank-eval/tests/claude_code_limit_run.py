"""agent=claude_code when a session ends by its output-token budget, as most sessions of a long
run do: Claude Code is stopped in the middle of its work, and the next session must still
resume its conversation.  A scripted mock model (no API) reports 1,000 output tokens per step
against a budget of 2,500 per session, so session 1 is ended by the budget; session 2 starts
with the result of the check and finishes with "done".  Checks: how session 1 ended, that
session 2's first model call holds session 1's tool calls and results, and the verdict.  About
a minute.

usage: [STATEMENTS=DIR] .venv/bin/python tests/claude_code_limit_run.py [SIF] [PID]
       (default proofbench-sandbox.sif P005)"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from inspect_ai import eval as inspect_eval  # noqa: E402
from inspect_ai.log import read_eval_log  # noqa: E402
from inspect_ai.model import ChatMessageTool, ChatMessageUser, ModelOutput, ModelUsage, get_model  # noqa: E402
from proofbench_eval.task import proofbench  # noqa: E402

sif = str(Path(sys.argv[1]).resolve()) if len(sys.argv) > 1 else str(ROOT / "proofbench-sandbox.sif")
pid = sys.argv[2] if len(sys.argv) > 2 else "P005"
STATEMENTS = os.environ.get("STATEMENTS", "proofbench")
M = "mockllm/model"
seen: dict[str, list] = {"session2_input": [], "steps": []}


def mock(input, tools, tool_choice, config) -> ModelOutput:
    if "Bash" not in {t.name for t in tools}:  # a side call of Claude Code
        return ModelOutput.from_content(model=M, content="ok")
    last = input[-1] if input else None
    if isinstance(last, ChatMessageUser) and "This is session 2" in last.text:
        seen["session2_input"] = list(input)
        return ModelOutput.from_content(model=M, content="done")
    if seen["session2_input"]:  # later steps of session 2
        return ModelOutput.from_content(model=M, content="done")
    seen["steps"].append(len(input))
    out = ModelOutput.for_tool_call(model=M, tool_name="Bash", tool_arguments={
        "command": f"echo step >> /tmp/steps && wc -l < /tmp/steps", "description": "count a step"})
    out.usage = ModelUsage(input_tokens=100, output_tokens=1000, total_tokens=1100)
    return out


with tempfile.TemporaryDirectory() as logdir:
    task = proofbench(ids=pid, sandbox="apptainer", sif=sif, network=False, sessions=2,
                      session_output_tokens=2500, session_working_time=900, agent="claude_code",
                      statements=STATEMENTS)
    log = inspect_eval(task, model=get_model(M, custom_outputs=mock), log_dir=logdir, display="none")[0]
    log = read_eval_log(log.location)

failures = []


def check(what: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + what + (f"  ({detail})" if detail and not ok else ""))
    if not ok:
        failures.append(what)


check("eval finished", log.status == "success", f"{log.status}: {log.error}")
sample = log.samples[0]
records = (sample.store or {}).get("sessions", [])
check("two sessions recorded", len(records) == 2, str(records))
if len(records) == 2:
    check("session 1 ended by its output-token budget", records[0].get("ended_by") == "token", str(records[0]))
    check("session 1 used about its budget", 2500 <= records[0].get("output_tokens", 0) <= 4000, str(records[0]))
    check("session 2 finished", records[1].get("ended_by") == "finished", str(records[1]))
resumed = seen["session2_input"]
tool_results = [m for m in resumed if isinstance(m, ChatMessageTool)]
check("session 2 resumed after the stop (its first call holds session 1's tool results)",
      len(tool_results) >= 2, f"{len(resumed)} messages, {len(tool_results)} tool results")
score = next(iter(sample.scores.values())) if sample.scores else None
check("scored unsolved", score is not None and score.value == "I", str(score))
print(f"session 1 steps: {len(seen['steps'])}")
sys.exit(1 if failures else 0)
