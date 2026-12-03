"""Sessions run by Claude Code, Anthropic's own agent harness (agent=claude_code).

The alternative to `sessions.handoff_sessions`: instead of Inspect's agent loop with the
harness's tools, the Claude Code CLI runs inside the same sandbox, with its own tools (Bash,
Read, Edit, Write, Grep, Glob, subagents, to-do lists), its own system prompt and its own
context management.  `inspect_swe.claude_code` installs the CLI in the sandbox and routes its
model calls back through Inspect, so the model, its reasoning effort, the token and time
limits, the cost accounting and the log are the same as for the Inspect agent, and so is the
grading: the scorer reads the files the agent leaves in `Submission/`.

A problem gets at most `sessions` sessions, each limited like a session of the Inspect agent
(output tokens, total tokens, working time).  Unlike there, a session does not start afresh
from a handoff note: every later session resumes the same Claude Code conversation
(`claude --resume`), with a message that reports the result of the check, so Claude Code
keeps its whole history and compacts it itself when its context fills.  The check after every
session, the objection channel for a problem without a negation file, the per-session records
in the store and the snapshot of an unsolved attempt are those of `handoff_sessions`.
"""

import asyncio
import base64
import io
import random
import re
import socket
import tarfile
import uuid
from pathlib import Path
from typing import Any
from unittest import mock

from inspect_ai.agent import AgentState, run
from inspect_ai.model import ChatMessage, ChatMessageAssistant, ChatMessageUser
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.tool import MCPServerConfigStdio
from inspect_ai.util import sandbox, token_limit, working_limit

from proofbench_eval.scorer import check_submission, collect_submission, pick, targets
from proofbench_eval.sessions import FILE, _lean_output, _sandbox_time, _snapshot, error_kind

# Appended to Claude Code's own system prompt.
SYSTEM = (
    "You are an expert in Lean 4 and Mathlib, working alone and unattended on one problem: nobody "
    "will answer questions or approve anything, so decide yourself and keep working.  Check goals "
    "and diagnostics after every edit, and compile before you finish."
)

# Sent with the task at the start of the first session.
FIRST = """
How a session ends: when {which} compiles with the complete proof, finish with the final
message "done".  If you are sure you cannot make further progress, finish with a short status
instead.  A session also ends after {budget:,} output tokens from you (reasoning included); if
it ends without a complete proof, the conversation continues in a later session, if there is
one, with the result of the check.

Work incrementally and keep the files compiling: state helper lemmas with `sorry` first, check
that the main theorem compiles from them, then replace the `sorry`s one at a time, compiling
after each change.  Only the final files must be free of `sorry`.
{objection}{files}"""

# Sent at the start of every later session, which resumes the conversation.
LATER = """
This is session {k}: the previous session ended ({ended}) without a complete proof.  The check
reported:
{errors}
{files}
Continue from where you were.  Finish as before: "done" when {which} compiles with the complete
proof, or a short status if you are sure you cannot make further progress.{objection_short}
"""

# rush=true: the "Open-problem Rush" prompt.  Its text is the sample's input (task.RUSH_INSTRUCTIONS,
# which replaces the default instructions and this module's FIRST), so the first message only adds
# the objection channel and the files; every later session repeats the Rush paragraph and the
# budget (task.RUSH_PARAGRAPH, task.RUSH_BUDGET, formatted in the sample's metadata) and asks the
# agent to continue.
FIRST_RUSH = """
{objection}{files}"""

LATER_RUSH = """
{rush_paragraph}
This is session {k}: the previous session ended ({ended}) without a complete proof.  The check
reported:
{errors}
{files}
{rush_budget}{rush_direction}
Continue the research from where you were; the attempt is not over.{objection_short}
"""

# For a problem without a negation file: the channel for reporting a statement that is false as
# formalized, as in sessions.OBJECTION.
OBJECTION = """
If you are convinced that the statement as formalized is false, finish instead with a final
message starting with "FALSE:" and a short explanation.  This ends your work on the problem; it
does not count as solved, but every such report is reviewed by hand.
"""
OBJECTION_SHORT = '  If you are convinced that the statement is false, finish with "FALSE:" and why.'

# The web-backed tools of lean-lsp-mcp, useless without network (see task.LEAN_MCP_OFFLINE_TOOLS).
LEAN_MCP_WEB_TOOLS = ["lean_leansearch", "lean_loogle", "lean_leanfinder", "lean_state_search",
                      "lean_hammer_premise"]


async def _installed_version() -> str | None:
    """The Claude Code release installed in the sandbox: `version="stable"` resolves to
    whatever is current when the run starts, so the run records the one it used."""
    from inspect_swe._util.sandbox import SANDBOX_INSTALL_DIR

    try:
        r = await sandbox().exec(["bash", "-c", f"ls {SANDBOX_INSTALL_DIR}"])
    except Exception:
        return None
    found = re.findall(r"^claude-(\d+\.\d+\.\d+\S*?)-linux", r.stdout, flags=re.M)
    return found[0] if found else None


SESSION_TAR = "/tmp/.claude_code_session.tar.gz"


async def _session_record() -> dict[str, Any]:
    """Claude Code's own record of the conversation ($HOME/.claude/projects/: the session's
    .jsonl and its subagents') as a gzipped tar in base64, with the paths relative to $HOME:
    what a later run needs to resume the conversation (`claude --resume`).  Kept in the store
    of every attempt; scripts/extract_proofs.py unpacks it."""
    find = ('cd "$HOME" && find .claude/projects -type f 2>/dev/null > /tmp/.claude_code_files'
            f' && test -s /tmp/.claude_code_files && tar czf {SESSION_TAR} -T /tmp/.claude_code_files'
            ' && echo "$HOME" && cat /tmp/.claude_code_files')
    try:
        r = await sandbox().exec(["bash", "-c", find], timeout=600)
        if not r.success:
            return {"error": (r.stderr or "no session files")[:200]}
        home, *files = r.stdout.splitlines()
        data = await sandbox().read_file(SESSION_TAR, text=False)
        await sandbox().exec(["rm", "-f", SESSION_TAR, "/tmp/.claude_code_files"])
        return {"home": home, "files": files, "bytes": len(data),
                "tar_gz_base64": base64.b64encode(data).decode("ascii")}
    except Exception as ex:
        return {"error": f"{type(ex).__name__}: {str(ex)[:200]}"}


class _no_patch:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> None:
        return None


def previous_attempt(log: str, sample_id: Any) -> dict[str, Any]:
    """What `continue_from` needs of an earlier attempt: its session records, file snapshot,
    Claude Code's record of the conversation and Claude Code release, read from the run folder
    (or .eval file) `log`.  Only an unsolved attempt of agent=claude_code can be continued."""
    from inspect_ai.log import list_eval_logs, read_eval_log_sample

    path = Path(log)
    files = [path] if path.is_file() else [Path(i.name.removeprefix("file://")) for i in list_eval_logs(str(path))]
    for f in files:
        try:
            sample = read_eval_log_sample(str(f), id=sample_id)
        except Exception:
            continue
        store = sample.store or {}
        records = store.get("sessions", [])
        if not records or any(r.get("agent") != "claude_code" for r in records):
            raise ValueError(f"{f}: {sample_id} was not an attempt of agent=claude_code")
        if any(r.get("passed") for r in records):
            raise ValueError(f"{f}: {sample_id} is already solved")
        session = store.get("claude_code_session") or {}
        if not session.get("tar_gz_base64"):
            raise ValueError(f"{f}: {sample_id} has no record of Claude Code's conversation (harness before 12fb064)")
        main = [x for x in session["files"] if re.fullmatch(r"\.claude/projects/[^/]+/[0-9a-f-]{36}\.jsonl", x)]
        if len(main) != 1:
            raise ValueError(f"{f}: {sample_id}: expected one conversation, found {main}")
        return {"log": str(f), "records": records, "snapshot": store.get("snapshot") or {}, "session": session,
                "session_id": Path(main[0]).stem, "claude_code_version": store.get("claude_code_version")}
    raise ValueError(f"{log}: no attempt of {sample_id}")


async def _restore(prev: dict[str, Any]) -> dict[str, Any]:
    """Put the files of the earlier attempt back (paths relative to /, touched so that the next
    snapshot keeps them) and Claude Code's record of the conversation into $HOME."""
    report: dict[str, Any] = {"log": prev["log"], "sessions": len(prev["records"])}
    for name, tarball, target in [("files", prev["snapshot"].get("tar_gz_base64"), "/"),
                                  ("conversation", prev["session"]["tar_gz_base64"], '"$HOME"')]:
        if not tarball:
            report[name] = "none"
            continue
        await sandbox().write_file("/tmp/.restore.tar.gz", base64.b64decode(tarball))
        r = await sandbox().exec(["bash", "-c", f"tar -xzmf /tmp/.restore.tar.gz -C {target} 2>&1 | tail -3;"
                                                " tar -tzf /tmp/.restore.tar.gz | wc -l; rm -f /tmp/.restore.tar.gz"])
        report[name] = r.stdout.strip()[-300:]
    skipped = prev["snapshot"].get("skipped") or []
    if skipped:
        report["files_not_kept"] = len(skipped)  # over the snapshot's size budget in the earlier run
    return report


# Claude Code gets each session's message as ONE command-line argument (inspect_swe: `claude ... --
# <prompt>`), and Linux allows at most 128 KiB per argument: with a 65 KB P063.lean (mostly multi-byte
# symbols) the message no longer fit and four sessions of TUBAF job 20334 ended at once with
# OSError(7, 'Argument list too long') (2026-12-03).  A long file is therefore shown by its start and
# end only (the agent reads it on disk); the Lean output is already shortened (sessions._lean_output).
FILE_SHOWN_BYTES = 36_000


def _shown(text: str, path: str, limit: int = FILE_SHOWN_BYTES) -> str:
    """`text`, or its first and last lines when it is longer than `limit` bytes (UTF-8)."""
    if len(text.encode()) <= limit:
        return text
    lines = text.splitlines()
    head: list[str] = []
    tail: list[str] = []
    used = 0
    for line in lines:  # about half the budget for the start
        b = len(line.encode()) + 1
        if used + b > limit // 2:
            break
        head.append(line)
        used += b
    for line in reversed(lines[len(head):]):  # the rest for the end
        b = len(line.encode()) + 1
        if used + b > limit:
            break
        tail.append(line)
        used += b
    tail.reverse()
    skipped = len(lines) - len(head) - len(tail)
    return "\n".join(head + [f"... ({skipped} lines not shown: the file has {len(lines)} lines, too long for"
                              f" this message; read the whole file at {path}) ..."] + tail)


def _free_port(low: int = 20000, high: int = 30000) -> int:
    """A port of 127.0.0.1 that is free now, drawn at random from [low, high)."""
    for _ in range(500):
        port = random.randrange(low, high)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
        return port
    raise RuntimeError(f"no free port in [{low}, {high})")


async def _seed(folder: str, project_dir: str) -> dict[str, Any]:
    """Copy the files of a host folder into the sandbox's `Submission/` (touched, so that the
    attempt's snapshot keeps them)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.add(folder, arcname=".")
    await sandbox().write_file("/tmp/.seed.tar.gz", buf.getvalue())
    r = await sandbox().exec(["bash", "-c", f"tar -xzmf /tmp/.seed.tar.gz -C {project_dir}/Submission 2>&1 | tail -3;"
                                            " tar -tzf /tmp/.seed.tar.gz | grep -vc '/$'; rm -f /tmp/.seed.tar.gz"])
    return {"folder": folder, "files": r.stdout.strip()[-300:]}


def _final_text(agent_state: AgentState) -> str:
    """The text of the agent's final message."""
    text = agent_state.output.completion if agent_state.output else ""
    if not text:
        last = next((m for m in reversed(agent_state.messages) if isinstance(m, ChatMessageAssistant)), None)
        text = last.text if last else ""
    return text.strip()


@solver
def claude_code_sessions(
    sessions: int = 4,
    output_tokens: int = 120_000,
    total_tokens: int | None = 40_000_000,
    working_seconds: float | None = 5400,
    tool_timeout: int = 1800,
    network: bool = False,
    search: bool = False,
    lean_mcp: bool = True,
    lean_mcp_env: dict[str, str] | None = None,
    project_dir: str = "/opt/proofbench",
    version: str = "stable",
    rush: bool = False,
    continue_from: str | None = None,
    seed: str | None = None,
    provider_retries: int = 2,
    provider_backoff: float = 30.0,
) -> Solver:
    from inspect_swe import claude_code  # optional dependency, imported only for this agent

    disallowed: list[str] = []
    if not search:
        disallowed.append("WebSearch")
    if not network:
        disallowed.append("WebFetch")  # it fetches from inside the sandbox
    mcp_servers = []
    if lean_mcp:
        mcp_servers.append(MCPServerConfigStdio(
            name="lean", command="lean-lsp-mcp", cwd=project_dir, env=lean_mcp_env or {},
        ))
        if not network:
            disallowed += [f"mcp__lean__{t}" for t in LEAN_MCP_WEB_TOOLS]
    # Claude Code's own shell timeout, set to the limit the prompt states for a shell call.
    env = {"BASH_DEFAULT_TIMEOUT_MS": str(tool_timeout * 1000), "BASH_MAX_TIMEOUT_MS": str(tool_timeout * 1000)}

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        md = state.metadata
        both = len(targets(md)) > 1
        which = "either file" if both else "the file"
        records: list[dict[str, Any]] = []
        messages: list[ChatMessage] = []
        worked = False  # whether Claude Code has a conversation to resume
        k, failures = 1, 0
        last: dict[str, Any] = {}
        since = await _sandbox_time()
        # continue_from: `sessions` more sessions of an earlier, unsolved attempt.  Its files and
        # Claude Code's record of the conversation are put back, the session records carry on, and
        # the agent gets the earlier session id, so that its first call is `claude --resume`.
        prev = await asyncio.to_thread(previous_attempt, continue_from, state.sample_id) if continue_from else None
        cc_version = version
        if prev:
            state.store.set("continued_from", await _restore(prev))
            records = list(prev["records"])
            last = next(r for r in reversed(records) if r.get("counted", True))
            k = 1 + sum(1 for r in records if r.get("counted", True))
            worked = True
            messages = [ChatMessageUser(content="(the conversation of the earlier run)"),
                        ChatMessageAssistant(content="(session ended)")]
            if version == "stable" and prev.get("claude_code_version"):
                cc_version = prev["claude_code_version"]  # the release that wrote the record
        # seed: a fresh attempt starts from the files of a host folder, copied into Submission/
        # after `since`, so that the attempt's snapshot keeps them
        if seed and not prev:
            state.store.set("seeded", await _seed(seed, md["project_dir"]))
        first_k = k
        # The session's working-time cap (v2): Inspect checks a scoped working_limit only when a
        # sample is restored, so it is checked before every model call Claude Code makes through
        # the bridge.  The bridge records the error, answers the call with an error and raises the
        # limit once Claude Code has stopped, so the session ends as with the token limits.
        current: dict[str, Any] = {"work": None}

        async def working_cap(model, messages, tools, tool_choice, config):  # noqa: ANN001
            exceeded = current["work"].check() if current["work"] is not None else None
            if exceeded is not None:
                raise exceeded
            return None  # the call goes ahead unchanged

        # One agent per problem: its session id is fixed, so that later sessions resume the
        # conversation of the earlier ones.  inspect_swe draws the id with uuid4 when the agent is
        # built and has no option for it, so a continuation sets the earlier id that way.
        with mock.patch("uuid.uuid4", return_value=uuid.UUID(prev["session_id"])) if prev else _no_patch():
            agent = claude_code(
                system_prompt=SYSTEM,
                mcp_servers=mcp_servers or None,
                disallowed_tools=disallowed or None,
                cwd=md["project_dir"],
                env=env,
                version=cc_version,
                filter=working_cap,
            )
        while k < first_k + sessions:
            blocks = []
            for t in targets(md):
                files = await collect_submission(sandbox(), t)
                blocks.append(FILE.format(
                    submission=t["submission"],
                    file=_shown(files.get(t["submission"], "(file missing)"), t["submission"]),
                    others="",
                    lean=await _lean_output(t, files),
                ))
            if not worked:
                if rush:
                    text = state.input_text + FIRST_RUSH.format(objection="" if both else OBJECTION, files="".join(blocks))
                else:
                    text = state.input_text + FIRST.format(
                        which=which, budget=output_tokens, objection="" if both else OBJECTION, files="".join(blocks))
                messages = [ChatMessageUser(content=text)]
            else:
                errors = "\n".join(f"- {e}" for e in last.get("errors", [])) or "- the file is not a complete proof"
                text = (LATER_RUSH if rush else LATER).format(
                    k=k, ended=last.get("ended_by", "?"), errors=errors, files="".join(blocks),
                    which=which, objection_short="" if both else OBJECTION_SHORT,
                    rush_paragraph=md.get("rush_paragraph", ""), rush_budget=md.get("rush_budget", ""),
                    rush_direction=md.get("rush_direction", ""))
                # `claude --resume` replays Claude Code's own record of the conversation; the
                # agent only needs to see that an assistant turn came before the new message.
                messages = messages + [ChatMessageUser(content=text)]
            out_limit = token_limit(output_tokens, type="output")
            all_limit = token_limit(total_tokens)
            work_limit = working_limit(working_seconds)
            current["work"] = work_limit
            # inspect_swe gives each session's model proxy the port after the stored one (3001, 3002,
            # ...), bound in the host's network namespace (apptainer network "host"), so runs on the
            # same node collided (TUBAF 2026-12-02: Errno 98, every failed start cost a session); a
            # free port drawn at random instead
            state.store.set("claude_code_model_port", await asyncio.to_thread(_free_port) - 1)
            kind, submitted, ended_by = None, None, "finished"
            try:
                agent_state, exceeded = await run(
                    agent, AgentState(messages=messages), limits=[out_limit, all_limit, work_limit],
                    name=f"session {k}",
                )
                if exceeded:
                    ended_by = exceeded.type
                else:
                    submitted = _final_text(agent_state)[:2000]
                messages = agent_state.messages
            except Exception as ex:
                kind = error_kind(ex)
                ended_by = f"{'error' if kind == 'other' else kind + '_error'}: {type(ex).__name__}: {str(ex)[:200]}"
            if not state.store.get("claude_code_version"):
                state.store.set("claude_code_version", await _installed_version())
            if int(out_limit.usage) > 0:
                worked = True
                if not any(isinstance(m, ChatMessageAssistant) for m in messages):
                    messages = messages + [ChatMessageAssistant(content="(session ended)")]
            if kind in ("provider", "quota"):
                failures += 1
                records.append({
                    "session": k, "agent": "claude_code", "ended_by": ended_by, "error_kind": kind, "counted": False,
                    "retry": failures, "output_tokens": int(out_limit.usage), "total_tokens": int(all_limit.usage),
                    "working_seconds": round(work_limit.usage), "passed": False, "errors": [],
                })
                state.store.set("sessions", records)
                if kind == "provider" and failures <= provider_retries:
                    await asyncio.sleep(provider_backoff * failures)
                    continue  # the same session again: a provider failure consumes no session
                state.store.set("provider_abort", kind)
                break
            graded = []  # layer 1 only, to decide whether to stop
            for t in targets(md):
                try:
                    report = await check_submission(sandbox(), t)
                except Exception as ex:
                    report = {"ok": False, "errors": [f"check failed: {type(ex).__name__}: {str(ex)[:200]}"]}
                graded.append({"target": t, "layer1": report, "ok": bool(report.get("ok"))})
                if graded[-1]["ok"]:
                    break
            main = pick(graded)
            last = {
                "session": k,
                "agent": "claude_code",
                "ended_by": ended_by,
                "error_kind": kind,
                "counted": True,
                "output_tokens": int(out_limit.usage),
                "total_tokens": int(all_limit.usage),
                "working_seconds": round(work_limit.usage),
                "passed": main["ok"],
                "polarity": main["target"]["polarity"],
                "errors": main["layer1"].get("errors", [])[:3],
                "submitted": submitted,
                "objection": not both and submitted is not None and submitted.upper().startswith("FALSE"),
            }
            records.append(last)
            state.store.set("sessions", records)
            if last["passed"] or last["objection"]:
                break
            k += 1
        if not any(r.get("passed") for r in records):
            state.store.set("snapshot", await _snapshot(since, md["project_dir"]))
        state.store.set("claude_code_session", await _session_record())
        state.messages = messages
        return state

    return solve
