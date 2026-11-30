"""The memory cap of an attempt (v2): run.sh states each attempt's share of the job's memory in
the prompt and inspect-apptainer enforces it per sandbox (memory_limit_mb).  A scripted mock
model (no API) runs a Python command that holds 2 GB in a sandbox capped at 1 GB: the command
must be killed, the tool result must carry the note on memory, and the session goes on.  About
a minute.

usage: .venv/bin/python tests/memory_cap_run.py [SIF] [PID]   (default proofbench-sandbox.sif P006)"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from inspect_ai import eval as inspect_eval  # noqa: E402
from inspect_ai.log import read_eval_log  # noqa: E402
from inspect_ai.model import ModelOutput, get_model  # noqa: E402
from proofbench_eval.task import proofbench  # noqa: E402

sif = str(Path(sys.argv[1]).resolve()) if len(sys.argv) > 1 else str(ROOT / "proofbench-sandbox.sif")
pid = sys.argv[2] if len(sys.argv) > 2 else "P006"
M = "mockllm/model"
outputs = [
    ModelOutput.for_tool_call(model=M, tool_name="python", tool_arguments={
        "code": "import time\nx = bytearray(2 * 1024**3)\ntime.sleep(10)\nprint('survived')"}),
    ModelOutput.for_tool_call(model=M, tool_name="submit", tool_arguments={"answer": "done"}),
    ModelOutput.from_content(model=M, content="PROVED:\n- nothing (mock note)"),
]
with tempfile.TemporaryDirectory() as logdir:
    task = proofbench(ids=pid, sandbox="apptainer", sif=sif, network=False, sessions=1, session_working_time=900,
                      cores=1, memory_gb=1)
    log = read_eval_log(inspect_eval(task, model=get_model(M, custom_outputs=outputs), log_dir=logdir,
                                     display="none")[0].location, resolve_attachments=True)
s = log.samples[0]
tool = next((m.text for m in s.messages if m.role == "tool"), "")
rec = (s.store or {}).get("sessions", [{}])[0]
checks = {
    "run finished": log.status == "success",
    "the command holding 2 GB was killed": "survived" not in tool and "killed with signal 9" in tool,
    "the note names the attempt's memory": "about 1 GB" in tool,
    "the session went on to submit": rec.get("submitted") == "done",
}
for name, ok in checks.items():
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else f"  ({tool[:300]!r})"))
print(f"{sum(not ok for ok in checks.values())} failures")
sys.exit(0 if all(checks.values()) else 1)
