"""continue_from: a later run adds sessions to an unsolved attempt of agent=claude_code, and
Claude Code picks up where it stopped.  Two runs with a scripted mock model (no API):

Run 1, one session: Claude Code writes a helper file and a scratch file, prints a marker, and
finishes.  Run 2 continues it (continue_from = run 1's log folder) for one more session.  Checks:
run 2's first model call holds run 1's conversation (its tool result with the marker), the
restored files are in run 2's sandbox, the session records go on with session 2, run 2's
snapshot keeps the restored files, and its conversation record is kept for a further run.
About two minutes.

usage: [STATEMENTS=DIR] .venv/bin/python tests/claude_code_continue_run.py [SIF] [PID]
       (default proofbench-sandbox.sif P005)"""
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
STATEMENTS = os.environ.get("STATEMENTS", "proofbench")
M = "mockllm/model"
HELPER = f"/opt/proofbench/Submission/{pid}/Notes.lean"
phase = {"run": 1}
seen: dict[str, list] = {"run2_first_input": [], "run2_output": []}


def mock(input, tools, tool_choice, config) -> ModelOutput:
    if "Bash" not in {t.name for t in tools}:  # a side call of Claude Code
        return ModelOutput.from_content(model=M, content="ok")
    last = input[-1] if input else None
    if isinstance(last, ChatMessageTool):
        if phase["run"] == 2:
            seen["run2_output"].append(last.text)
        return ModelOutput.from_content(model=M, content="done")
    if phase["run"] == 1:
        command = (f"mkdir -p /opt/proofbench/Submission/{pid} && echo 'theorem notes_marker : True := trivial'"
                   f" > {HELPER} && echo scratch-from-run-1 > /tmp/run1.txt && echo run1-was-here")
    else:
        seen["run2_first_input"] = list(input)
        command = f"cat {HELPER} /tmp/run1.txt"
    return ModelOutput.for_tool_call(model=M, tool_name="Bash", tool_arguments={
        "command": command, "description": "work on the problem"})


def run(logdir: str, **kw):
    task = proofbench(ids=pid, sandbox="apptainer", sif=sif, network=False, sessions=1,
                      session_working_time=900, agent="claude_code", statements=STATEMENTS, **kw)
    log = inspect_eval(task, model=get_model(M, custom_outputs=mock), log_dir=logdir, display="none")[0]
    return read_eval_log(log.location)


with tempfile.TemporaryDirectory() as root:
    log1 = run(f"{root}/run1")
    phase["run"] = 2
    log2 = run(f"{root}/run2", continue_from=f"{root}/run1")

failures = []


def check(what: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + what + (f"  ({detail})" if detail and not ok else ""))
    if not ok:
        failures.append(what)


check("run 1 finished", log1.status == "success", f"{log1.status}: {log1.error}")
check("run 2 finished", log2.status == "success", f"{log2.status}: {log2.error}")
s2 = log2.samples[0]
store = s2.store or {}
first = seen["run2_first_input"]
check("run 2's first call holds run 1's conversation (its tool result)",
      any(isinstance(m, ChatMessageTool) and "run1-was-here" in m.text for m in first), f"{len(first)} messages")
check("run 2 starts with session 2", any(isinstance(m, ChatMessageUser) and "This is session 2" in m.text for m in first))
out = "".join(seen["run2_output"])
check("run 1's files are back in run 2's sandbox", "notes_marker" in out and "scratch-from-run-1" in out, out[:300])
records = store.get("sessions", [])
check("session records go on: 1 from run 1, 2 from run 2", [r.get("session") for r in records] == [1, 2], str(records)[:400])
check("run 2 records where it continued from", (store.get("continued_from") or {}).get("sessions") == 1,
      str(store.get("continued_from")))
snapshot = store.get("snapshot") or {}
check("run 2's snapshot keeps the restored files", any(p.endswith(f"Submission/{pid}/Notes.lean") for p, _ in snapshot.get("files", [])),
      str(snapshot.get("files"))[:300])
check("run 2 keeps the conversation for a further run", bool((store.get("claude_code_session") or {}).get("tar_gz_base64")))
sys.exit(1 if failures else 0)
