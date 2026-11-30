"""The agent's shell and Python tools (agent=inspect), as Inspect's `bash` and `python` tools
plus one sentence when a command was killed with signal 9 (v2).

The sandboxes of a run share the job's memory, and the kernel ends a process that runs out of
it with SIGKILL.  Inspect's tools then show only the output so far, or bash's bare "Killed",
and a model may retry the same command many times (P053 in the Opus run: 18 times).  These
tools run the command exactly as Inspect's do (same command line, timeout and description) and
add a note when the exit status says the process was killed.
"""

from inspect_ai.tool import Tool, ToolDef
from inspect_ai.tool import bash as inspect_bash
from inspect_ai.tool import python as inspect_python
from inspect_ai.util import sandbox

KILLED_STATUS = (137, -9)  # 128 + SIGKILL from a shell, or the signal itself
KILL_NOTE = (
    "\n[The command was killed with signal 9 (SIGKILL). Unless you killed it yourself, the "
    "most likely cause is that it ran out of memory{memory}: retrying it unchanged will fail "
    "again; reduce its memory use instead (smaller instances, streaming, fewer parallel "
    "processes).]"
)


def _with_kill_note(output: str, returncode: int, memory_gb: int | None) -> str:
    if returncode not in KILLED_STATUS:
        return output
    memory = f" (this attempt may use about {memory_gb} GB)" if memory_gb else ""
    return output + KILL_NOTE.format(memory=memory)


def bash(timeout: int | None = None, memory_gb: int | None = None) -> Tool:
    """Inspect's bash tool, with the note on killed commands."""
    original = ToolDef(inspect_bash(timeout=timeout))

    async def execute(command: str) -> str:
        result = await sandbox().exec(cmd=["bash", "--login", "-c", command], timeout=timeout)
        output = f"{result.stderr}\n" if result.stderr else ""
        return _with_kill_note(f"{output}{result.stdout}", result.returncode, memory_gb)

    return ToolDef(execute, name=original.name, description=original.description,
                   parameters=original.parameters, parallel=original.parallel,
                   viewer=original.viewer).as_tool()


def python(timeout: int | None = None, memory_gb: int | None = None) -> Tool:
    """Inspect's python tool, with the note on killed commands."""
    original = ToolDef(inspect_python(timeout=timeout))

    async def execute(code: str) -> str:
        result = await sandbox().exec(cmd=["bash", "--login", "-c", "python3 -"], input=code, timeout=timeout)
        output = f"{result.stderr}\n" if result.stderr else ""
        return _with_kill_note(f"{output}{result.stdout}", result.returncode, memory_gb)

    return ToolDef(execute, name=original.name, description=original.description,
                   parameters=original.parameters, parallel=original.parallel,
                   viewer=original.viewer).as_tool()
