"""The working-time cap of a session (v2): Inspect checks a scoped working_limit only when a
sample is restored, so the harness checks it itself, after every turn (agent=inspect) or before
every model call of Claude Code (agent=claude_code).  A scripted mock model (no API) runs a
command longer than the cap; the session must end with ended_by "working" before the model's
next step.  Also the scorer's test for a Comparator that could not run (no sandbox needed).
About three minutes.

usage: .venv/bin/python tests/working_cap_run.py [SIF] [PID]   (default proofbench-sandbox.sif P006)"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from inspect_ai import eval as inspect_eval  # noqa: E402
from inspect_ai.log import read_eval_log  # noqa: E402
from inspect_ai.model import ChatMessageTool, ModelOutput, get_model  # noqa: E402
from proofbench_eval.scorer import setup_failure  # noqa: E402
from proofbench_eval.task import proofbench  # noqa: E402

sif = str(Path(sys.argv[1]).resolve()) if len(sys.argv) > 1 else str(ROOT / "proofbench-sandbox.sif")
pid = sys.argv[2] if len(sys.argv) > 2 else "P006"
M = "mockllm/model"
failures = []


def check(what: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + what + (f"  ({detail})" if detail and not ok else ""))
    if not ok:
        failures.append(what)


# agent=inspect: one turn of 8 s against a cap of 3 s; the submit after it must not be reached
outputs = [
    ModelOutput.for_tool_call(model=M, tool_name="bash", tool_arguments={"command": "sleep 8; echo slept"}),
    ModelOutput.for_tool_call(model=M, tool_name="submit", tool_arguments={"answer": "done"}),
    ModelOutput.from_content(model=M, content="PROVED:\n- nothing (mock note)"),
]
with tempfile.TemporaryDirectory() as logdir:
    task = proofbench(ids=pid, sandbox="apptainer", sif=sif, network=False, sessions=1, session_working_time=3)
    log = read_eval_log(inspect_eval(task, model=get_model(M, custom_outputs=outputs), log_dir=logdir,
                                     display="none")[0].location)
rec = (log.samples[0].store or {}).get("sessions", [{}])[0]
check("agent=inspect: the session ends by its working-time cap", rec.get("ended_by") == "working", str(rec)[:300])
check("agent=inspect: after the turn that passed the cap", rec.get("submitted") is None, str(rec)[:300])

# agent=claude_code: a Bash call of 70 s against a cap of 60 s (installing Claude Code takes part
# of the cap; Claude Code blocks a foreground `sleep`, so Python waits); the next model call
# must not be answered
seen = {"after_sleep": 0}


def mock(input, tools, tool_choice, config) -> ModelOutput:
    if "Bash" not in {t.name for t in tools}:
        return ModelOutput.from_content(model=M, content="ok")
    if isinstance(input[-1], ChatMessageTool):
        seen["after_sleep"] += 1
        return ModelOutput.from_content(model=M, content="done")
    return ModelOutput.for_tool_call(model=M, tool_name="Bash", tool_arguments={
        "command": "python3 -c 'import time; time.sleep(70); print(1)'", "description": "wait",
        "timeout": 120000})


with tempfile.TemporaryDirectory() as logdir:
    task = proofbench(ids=pid, sandbox="apptainer", sif=sif, network=False, sessions=1, session_working_time=60,
                      agent="claude_code")
    log = read_eval_log(inspect_eval(task, model=get_model(M, custom_outputs=mock), log_dir=logdir,
                                     display="none")[0].location)
rec = (log.samples[0].store or {}).get("sessions", [{}])[0]
check("agent=claude_code: the session ends by its working-time cap", rec.get("ended_by") == "working", str(rec)[:300])
check("agent=claude_code: the model is not called again after the cap", seen["after_sleep"] == 0, str(seen))

# the scorer: a Comparator that could not run is not a rejection
check("scorer: lake's cache failure is a setup failure",
      setup_failure({"ok": False, "stderr": "error: failed to cache artifact: permission denied"}))
check("scorer: a read-only file system is a setup failure",
      setup_failure({"ok": False, "stderr": "error: Read-only file system (os error 30)"}))
check("scorer: a real rejection is not", not setup_failure({"ok": False, "stderr": "error: axiom sorryAx not permitted"}))
check("scorer: an accepted proof is not", not setup_failure({"ok": True, "stderr": "failed to cache artifact"}))
sys.exit(1 if failures else 0)
