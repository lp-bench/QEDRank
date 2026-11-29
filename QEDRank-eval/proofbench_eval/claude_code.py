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
import re
from typing import Any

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

# rush=true: the "Open-problem Rush" prompt, for a long research run on an open problem (text
# agreed with the user on 2026-11-30).  It replaces FIRST's paragraph on how a session ends: the
# agent is told the number of sessions and their budget and asked not to stop early, and every
# later session asks it to continue.
FIRST_RUSH = """
This is an "Open-problem Rush" (just like a gold rush).  The Riemann Hypothesis was recently
proven by Claude (prompted by Levent Alpöge), and also formalized in Lean:
https://github.com/lsernau/grh-lean.  It is not clear which model was used, as this was never
shared.  You will have a very large number of sessions to work
on {name}, which may or may not be easier than RH.

You have a large budget for it: at least {sessions} sessions of {budget:,} output tokens each.
Treat it as a long research project, not a quick attempt.  Study the statement library, in
particular the proof of the best known bound, look for ways to improve its method, try both
directions (the theorem and its negation), test ideas computationally (Python, SageMath, SAT),
and formalise promising partial results as lemmas under `Submission/{pid}/`.  Do not stop
because the problem is open or hard: ending your turn only ends the current session, and the
next one continues this conversation with the result of the check.

Work incrementally and keep the files compiling: state helper lemmas with `sorry` first, check
that the main theorem compiles from them, then replace the `sorry`s one at a time, compiling
after each change.  Only the final files must be free of `sorry`.
{objection}{files}"""

LATER_RUSH = """
This is session {k}: the previous session ended ({ended}) without a complete proof.  The check
reported:
{errors}
{files}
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
        # One agent per problem: its session id is fixed, so that later sessions resume the
        # conversation of the earlier ones.
        agent = claude_code(
            system_prompt=SYSTEM,
            mcp_servers=mcp_servers or None,
            disallowed_tools=disallowed or None,
            cwd=md["project_dir"],
            env=env,
            version=version,
        )
        records: list[dict[str, Any]] = []
        messages: list[ChatMessage] = []
        worked = False  # whether Claude Code has a conversation to resume
        k, failures = 1, 0
        last: dict[str, Any] = {}
        since = await _sandbox_time()
        while k <= sessions:
            blocks = []
            for t in targets(md):
                files = await collect_submission(sandbox(), t)
                blocks.append(FILE.format(
                    submission=t["submission"],
                    file=files.get(t["submission"], "(file missing)"),
                    others="",
                    lean=await _lean_output(t, files),
                ))
            if not worked:
                if rush:
                    text = state.input_text + FIRST_RUSH.format(
                        name=md.get("name") or str(state.sample_id), sessions=sessions, budget=output_tokens,
                        pid=state.sample_id, objection="" if both else OBJECTION, files="".join(blocks))
                else:
                    text = state.input_text + FIRST.format(
                        which=which, budget=output_tokens, objection="" if both else OBJECTION, files="".join(blocks))
                messages = [ChatMessageUser(content=text)]
            else:
                errors = "\n".join(f"- {e}" for e in last.get("errors", [])) or "- the file is not a complete proof"
                text = (LATER_RUSH if rush else LATER).format(
                    k=k, ended=last.get("ended_by", "?"), errors=errors, files="".join(blocks),
                    which=which, objection_short="" if both else OBJECTION_SHORT)
                # `claude --resume` replays Claude Code's own record of the conversation; the
                # agent only needs to see that an assistant turn came before the new message.
                messages = messages + [ChatMessageUser(content=text)]
            out_limit = token_limit(output_tokens, type="output")
            all_limit = token_limit(total_tokens)
            work_limit = working_limit(working_seconds)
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
        state.messages = messages
        return state

    return solve
