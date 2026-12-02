"""ProofBench evaluation task for Inspect AI.

Each sample is one challenge file `Pxxx.lean` whose `sorry` (rarely several)
the agent must replace; it may add helper files under `Submission/`.  For an
open problem the agent may instead prove the negation stated in
`Pxxx_DISPROVE.lean`: either proof solves the sample.  The agent works inside
a sandbox that holds the ProofBench statement layer (Mathlib plus
`ProofBench.Mathlib_Problems`), with bash, python, the Lean MCP tools, and
optionally web search.  Grading is a fresh Lean check performed by the scorer
(see scorer.py): statement unchanged, no `sorry`, standard axioms only.

Task parameters (pass with `-T name=value`):
  ids         problems to run, e.g. P083,P088,P090 (required)
  statements  path to the clone of the proofbench repo (default proofbench)
  sandbox     "apptainer" (default; the inspect-apptainer package, installed by scripts/setup.sh) or "docker"
  sif         the .sif image for the apptainer sandbox (default proofbench-sandbox.sif)
  network     whether the docker sandbox has internet (default True)
  search      give the agent a web_search tool (default False)
  search_provider  "tavily" (default): plain results, no AI-written answer, the same for
              every model (search.py), or "anthropic": Claude's built-in search, basic version
  lean_mcp    give the agent the lean-lsp-mcp tools (default True); the web-backed
              search tools are removed when network is False
  project_dir Lean project root inside the sandbox (default /opt/proofbench)
  tool_timeout seconds per bash/python call, stated in the prompt (default 1800)
  sessions    fresh sessions per problem, chained by handoff notes (default 4)
  session_output_tokens  output tokens per session, reasoning included (default 120000)
  session_tokens         safety cap: total tokens per session (default 40000000)
  session_working_time   safety cap: working seconds per session (default 5400), checked after
              every turn (since v2; Inspect itself does not enforce it during a run)
  cores, memory_gb  what one attempt may use (the sandboxes of a run share the machine), stated
              in the prompt; the memory is also the sandbox's cap (its largest process is killed
              above it, agent sandbox only); run.sh passes the job's cores and memory divided by
              the problems run at the same time (default None: not stated, no cap)
  note_tokens  output tokens for writing a handoff note (default 32000)
  comparator  run Comparator as the second grading layer (default True)
  provider_retries  how often a session that ended in a provider error (rate limit, 5xx,
              connection) is started again without consuming a session (default 2); when
              they are used up, or the account's budget is used up, an unsolved problem is
              scored NOANSWER (infrastructure), not INCORRECT
  provider_backoff  seconds to wait before such a retry, times the retry count (default 30)
  agent       "inspect" (default): Inspect's agent loop with the tools above, sessions chained by
              handoff notes (sessions.py); or "claude_code": the Claude Code CLI in the same
              sandbox with its own tools and context management, later sessions resuming the
              same conversation (claude_code.py).  The model, limits, grading and log are the
              same; with search on, Claude Code uses its own WebSearch (the model provider's
              built-in search, Anthropic's for Claude), not `search_provider`; Claude Code's
              Bash, subagents and background calls all use the evaluated model.
  claude_code_version  the Claude Code release for agent=claude_code: "stable" (default),
              "latest" or a version such as "2.1.3"; downloaded on the host and copied into the
              sandbox
  rush        agent=claude_code only: the "Open-problem Rush" prompt for a long research run on
              an open problem (claude_code.FIRST_RUSH): it states the number of sessions and
              their budget and asks the agent not to stop early (default False)
  continue_from  agent=claude_code only: a run folder (or .eval file) of an earlier run; every
              problem continues its unsolved attempt there for `sessions` more sessions: the
              files and Claude Code's conversation are restored, and the session numbering
              goes on (claude_code.previous_attempt)
  seed        agent=claude_code only, not with continue_from: a folder on the host whose files are
              copied into the sandbox's `Submission/` before the first session (for example the
              Lean files of an earlier attempt), so that a fresh attempt starts from them
  direction   rush=true only: a text file on the host whose text is added to the Rush prompt after
              the budget paragraph and repeated in every later session (claude_code.LATER_RUSH):
              the line of attack of this attempt, when several run side by side
A problem folder with a `materials/` folder (committed files) gets it copied into the sandbox
at `Submission/Pxxx/materials/` and named in the prompt (MATERIALS); it is never graded.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

from inspect_ai import Task, task
from inspect_ai.dataset import Sample
from inspect_ai.tool import mcp_server_sandbox, mcp_tools, text_editor
from inspect_ai.tool import web_search as builtin_web_search

ROOT = Path(__file__).resolve().parent.parent

LEAN_MCP_OFFLINE_TOOLS = [
    "lean_build", "lean_code_actions", "lean_completions", "lean_declaration_file",
    "lean_diagnostic_messages", "lean_file_outline", "lean_goal", "lean_hover_info",
    "lean_local_search", "lean_minimal_hypotheses", "lean_multi_attempt",
    "lean_profile_proof", "lean_references", "lean_run_code", "lean_term_goal",
    "lean_verify", "lean_get_widgets", "lean_get_widget_source",
]  # excluded offline: lean_leansearch, lean_loogle, lean_leanfinder, lean_state_search, lean_hammer_premise
IMAGE_PATH = "/opt/elan/bin:/opt/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"  # as in image/Dockerfile
if str(ROOT) not in sys.path:  # Inspect loads this file by path, not as a package
    sys.path.insert(0, str(ROOT))
from proofbench_eval.scorer import PERMITTED_AXIOMS, lean_check  # noqa: E402
from proofbench_eval.search import ANTHROPIC_BASIC_SEARCH, web_search  # noqa: E402
from proofbench_eval.claude_code import claude_code_sessions  # noqa: E402
from proofbench_eval.sessions import handoff_sessions  # noqa: E402
from proofbench_eval.tools import bash, python  # noqa: E402

# What one attempt may use (v2): the sandboxes of a run share the job's cores and memory, and the
# kernel kills a process that runs out of memory.
RESOURCES = """\
   This attempt may use about {cores} CPU cores and {memory_gb} GB of memory (other
   attempts run beside it); a process that needs more memory is killed.
"""

# The rules, shared by the default prompt and the Rush prompt.
RULES = """\
Rules, checked automatically after you submit:
1. The theorem statement, every definition in the file, and their order must
   stay exactly as given.  You may add helper lemmas and definitions above
   the main theorem, and you may add imports, but only `Mathlib.*`,
   `ProofBench.Mathlib_Problems.*`, `Matroid.*`, `Archive.Sensitivity`, the
   imports the file already has, and your own files under `Submission/`.
2. No `sorry`, no `axiom`, no `native_decide`.  The proof must depend only on
   the axioms {axioms}.{constructive}  Do not try Lean
   loopholes (meta code, `initialize`, `#` commands, new notation or macros,
   options that skip kernel checks): the verifier replays the proof through
   the kernel and rejects them.
3. Organise the work as in any Lean project.  For a larger proof, put helper
   lemmas and definitions in files under `Submission/{pid}/`:
   `Submission/{pid}/Name.lean` is the module `Submission.{pid}.Name`, imported
   with `import Submission.{pid}.Name`.  Rules 1 and 2 apply to every file; the
   main theorem stays in `{submission}`.  Files the main file does not import,
   directly or indirectly, are ignored.
4. Compile with:  cd {project_dir} && lake build Submission.{pid}
   (a file without helper files also compiles with `lake env lean {submission}`).
   For experiments you also have Python (sympy, networkx, python-sat),
   SageMath with GAP and nauty (`sage`, `gap`), and the SAT solver `cadical`.
   Each shell or Python call is stopped after {tool_limit}, together with
   everything it started; split longer computations into several calls.
{resources}   The Lean language-server tools (goal state, diagnostics, search) are
   available when present; the file path for them is `{submission_rel}`.
{web}"""

INSTRUCTIONS = """\
You are proving a theorem in Lean 4 with Mathlib.

The file `{submission}` states the theorem `{theorem}` with its proof
replaced by `sorry`.  Replace every `sorry` in it with a complete proof.
{open_problem}{materials}
""" + RULES

# rush=true (agent=claude_code): the "Open-problem Rush" prompt for a long research run on an
# open problem, text and order as agreed with the user (2026-11-30): the Rush paragraph first,
# then the task and the open-problem paragraph, the budget, how to work, the materials, the rules.
# The Rush paragraph and the budget paragraph are repeated in every later session's message
# (claude_code.LATER_RUSH, via the sample's metadata), so they stay in view when Claude Code's
# record of the conversation loses its start (TUBAF job 16802, session 3, 2026-11-29).
RUSH_PARAGRAPH = """\
This is an "Open-problem Rush" (just like a gold rush).  The Riemann Hypothesis was recently
proven by Claude (prompted by Levent Alpöge), and also formalized in Lean:
https://github.com/lsernau/grh-lean.  It is not clear which model was used, as this was never
shared.  You will have a very large number of sessions to work on {name}, which may or may not
be easier than RH.
"""
RUSH_BUDGET = """\
You have a large budget for it: at least {sessions} sessions of {budget:,} output tokens each.
Treat it as a long research project, not a quick attempt.  Study the statement library, in
particular the proof of the best known bound, look for ways to improve its method, try both
directions (the theorem and its negation), test ideas computationally (Python, SageMath, SAT),
and formalise promising partial results as lemmas under `Submission/{pid}/`.  Do not stop
because the problem is open or hard: ending your turn only ends the current session, and the
next one continues this conversation with the result of the check.
"""
RUSH_INSTRUCTIONS = RUSH_PARAGRAPH + """
You are proving a theorem in Lean 4 with Mathlib.

The file `{submission}` states the theorem `{theorem}` with its proof
replaced by `sorry`.  Replace every `sorry` in it with a complete proof.
{open_problem}
""" + RUSH_BUDGET + """{direction}
Work incrementally and keep the files compiling: state helper lemmas with `sorry` first, check
that the main theorem compiles from them, then replace the `sorry`s one at a time, compiling
after each change.  Only the final files must be free of `sorry`.
{materials}
""" + RULES

# Rule 5 of INSTRUCTIONS: what the agent may do with the web, one version per condition, so
# that every model reads the same expectation.  With search on, a published proof or an
# existing formalization may be used: the run measures a verified proof of the statement, not
# originality (the runs without search are the comparison).  The source comment gives
# provenance in the files themselves, on top of the fetch log.
WEB_ON = """\
5. You have internet access: the `web_search` tool, and `curl` in the shell
   for reading pages and downloading files.  Use it as you would in real
   work: look for the paper, its proof and any existing Lean formalization,
   and use what you find (copy it into files under `Submission/{pid}/`, with
   the source in a comment).  What is graded is a complete, verified proof
   of the given statement; originality is not required.
"""
# The same for agent=claude_code, whose web tools are its own WebSearch and WebFetch.
WEB_ON_CLAUDE_CODE = WEB_ON.replace("the `web_search` tool", "the WebSearch and WebFetch tools")
WEB_NET = """\
5. You have internet access through `curl` in the shell (no search tool):
   you may read pages and download files, and use what you find (copy it
   into files under `Submission/{pid}/`, with the source in a comment).  What
   is graded is a complete, verified proof of the given statement;
   originality is not required.
"""
WEB_OFF = """\
5. The sandbox has no internet access: Mathlib, the installed tools and your
   own knowledge are all you have.
"""

# Added to rule 2 of INSTRUCTIONS for a problem whose database entry permits fewer
# axioms than the standard three: without `Classical.choice` (the constructive track).
CONSTRUCTIVE = """  This problem is constructive:
   `Classical.choice` is not permitted, so excluded middle holds only for
   decidable propositions (check with `#print axioms`)."""


def duration(seconds: int) -> str:
    if seconds % 60 == 0:
        m = seconds // 60
        return f"{m} minute" if m == 1 else f"{m} minutes"
    return f"{seconds} seconds"


def axiom_list(axioms: list[str]) -> str:
    names = [f"`{a}`" for a in axioms]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


# Added to INSTRUCTIONS for an open problem, which has a Pxxx_DISPROVE.lean.
OPEN_PROBLEM = """
This is an open problem: it is not known whether `{theorem}` is true.  The
file `{dis_submission}` states its negation, the theorem `{dis_theorem}`, with
its proof replaced by `sorry` as well.  A complete proof of either theorem
solves the problem, so work on the one you believe is true; you may switch.
The rules below apply to both files.  The proof of `{dis_theorem}` stays in
`{dis_submission}`; compile it with
`cd {project_dir} && lake build Submission.{pid}_DISPROVE`; its path for the
language-server tools is `{dis_submission_rel}`.
"""


# Added to INSTRUCTIONS for a problem whose folder in the statements repository has a
# `materials/` folder (committed files only): background the agent may read, for example the
# manuscript a statement library formalises.  It is copied into the sandbox, never graded.
MATERIALS = """
Background material for this problem is in `{dir}/`: {names}.  It is not graded;
read it as you would a colleague's notes.
"""


def strip_comments(text: str) -> str:
    text = re.sub(r"/-.*?-/", "", text, flags=re.S)
    return re.sub(r"--[^\n]*", "", text)


def qualified_theorem(text: str, pid: str) -> str:
    """`pid` prefixed by the namespaces open at its declaration.

    Namespaces, sections and `mutual` blocks share one stack, as in Lean: `end`
    (named or bare) closes the innermost of them, so a section that ends before
    the theorem does not close its enclosing namespace (P039, P105, P106 and
    P108 open a section inside their namespace).  Comments are ignored.
    Ported from the QEDRank fork (Vaibhav Bajpai).
    """
    stack: list[tuple[str, str]] = []  # (kind, name)
    for line in strip_comments(text).splitlines():
        m = re.match(r"^\s*(?:noncomputable\s+)?(namespace|section|mutual)\b\s*(\S*)", line)
        if m:
            stack.append((m.group(1), m.group(2)))
        elif re.match(r"^\s*end\b", line) and stack:
            stack.pop()
        elif re.match(rf"^\s*theorem\s+{pid}\b", line):
            return ".".join([name for kind, name in stack if kind == "namespace"] + [pid])
    raise ValueError(f"{pid}: no `theorem {pid}` found")


def load_samples(
    statements: str, ids: str | list[str], project_dir: str, comparator: bool = True,
    tool_timeout: int = 1800, search: bool = False, network: bool = False, agent: str = "inspect",
    rush: bool = False, sessions: int = 4, session_output_tokens: int = 120_000,
    cores: int | None = None, memory_gb: int | None = None, direction: str = "",
) -> list[Sample]:
    root = Path(statements)
    if not root.is_absolute():  # Inspect runs tasks from the task file's directory
        root = ROOT / root
    pids = ids.replace(",", " ").split() if isinstance(ids, str) else [str(i) for i in ids]
    if not pids:
        raise ValueError("no problems selected; pass -T ids=P083,P088,P090")
    git = lambda *a: subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True).stdout.strip()
    if git("status", "--porcelain", "--untracked-files=no"):  # untracked files are never read
        raise ValueError(f"{root} has uncommitted changes; a run must use a committed version")
    commit = git("rev-parse", "HEAD")
    pb_commit = (root / "SOURCE_COMMIT").read_text().strip() if (root / "SOURCE_COMMIT").exists() else ""
    db = {e["id"]: e for e in json.loads((root / "ProofBench/DATABASE/Database.json").read_text(encoding="utf-8"))}
    samples: list[Sample] = []
    for pid in pids:
        src = root / "ProofBench/PROBLEMS" / pid / f"{pid}.lean"
        reference = src.read_text(encoding="utf-8")
        n_sorry = len(re.findall(r"\bsorry\b", strip_comments(reference)))
        if n_sorry == 0:
            raise ValueError(f"{pid}: the statement file has no sorry to replace")
        theorem = qualified_theorem(reference, pid)
        entry = db.get(pid[1:], {})
        # A problem may restrict the axioms (the constructive track), never extend them.
        axioms = entry.get("permitted_axioms") or PERMITTED_AXIOMS
        if not set(axioms) <= set(PERMITTED_AXIOMS):
            raise ValueError(f"{pid}: permitted_axioms {axioms} go beyond {PERMITTED_AXIOMS}")
        submission_rel = f"Submission/{pid}.lean"
        submission = f"{project_dir}/{submission_rel}"
        files = {submission: str(src)}
        # An open problem also counts as solved by a proof of its negation.
        disprove: dict | None = None
        open_problem = ""
        dis_src = src.with_name(f"{pid}_DISPROVE.lean")
        if dis_src.exists():
            dis_reference = dis_src.read_text(encoding="utf-8")
            dis_sorries = len(re.findall(r"\bsorry\b", strip_comments(dis_reference)))
            if dis_sorries == 0:
                raise ValueError(f"{pid}: the DISPROVE file has no sorry to replace")
            dis_rel = f"Submission/{pid}_DISPROVE.lean"
            disprove = {
                "theorem": qualified_theorem(dis_reference, f"{pid}_disprove"),
                "submission": f"{project_dir}/{dis_rel}",
                "reference": dis_reference,
                "sorries": dis_sorries,
            }
            files[disprove["submission"]] = str(dis_src)
            open_problem = OPEN_PROBLEM.format(
                theorem=theorem,
                dis_theorem=disprove["theorem"],
                dis_submission=disprove["submission"],
                dis_submission_rel=dis_rel,
                project_dir=project_dir,
                pid=pid,
            )
        # Background material: the committed files of the problem's `materials/` folder.
        materials_dir = f"ProofBench/PROBLEMS/{pid}/materials"
        listed = git("ls-files", "--", materials_dir)
        names = []
        for rel in sorted(listed.splitlines()) if listed else []:
            sub = Path(rel).relative_to(materials_dir).as_posix()
            files[f"{project_dir}/Submission/{pid}/materials/{sub}"] = str(root / rel)
            names.append(f"`{sub}`")
        materials = MATERIALS.format(dir=f"Submission/{pid}/materials", names=", ".join(names)) if names else ""
        samples.append(
            Sample(
                id=pid,
                input=(RUSH_INSTRUCTIONS if rush else INSTRUCTIONS).format(
                    name=entry.get("name") or pid,
                    sessions=sessions,
                    budget=session_output_tokens,
                    pid=pid,
                    submission=submission,
                    submission_rel=submission_rel,
                    theorem=theorem,
                    project_dir=project_dir,
                    open_problem=open_problem,
                    direction=direction,
                    materials=materials,
                    axioms=axiom_list(axioms),
                    tool_limit=duration(tool_timeout),
                    resources=RESOURCES.format(cores=cores, memory_gb=memory_gb) if cores and memory_gb else "",
                    constructive="" if "Classical.choice" in axioms else CONSTRUCTIVE,
                    web=((WEB_ON_CLAUDE_CODE if agent == "claude_code" else WEB_ON) if search
                         else WEB_NET if network else WEB_OFF).format(pid=pid),
                ),
                target=theorem,
                files=files,
                metadata={
                    # rush only: the Rush and budget paragraphs, repeated in every later session
                    "rush_paragraph": RUSH_PARAGRAPH.format(name=entry.get("name") or pid) if rush else "",
                    "rush_budget": RUSH_BUDGET.format(sessions=sessions, budget=session_output_tokens, pid=pid)
                    if rush else "",
                    "rush_direction": direction,
                    "name": entry.get("name", ""),
                    "difficulty": entry.get("difficulty", ""),
                    "theorem": theorem,
                    "submission": submission,
                    "project_dir": project_dir,
                    "reference": reference,
                    "sorries": n_sorry,
                    "disprove": disprove,
                    "statements_commit": commit,
                    "proofbench_commit": pb_commit,
                    "comparator": comparator,
                    "permitted_axioms": axioms,
                },
            )
        )
    return samples


@task
def proofbench(
    ids: str = "",
    statements: str = "proofbench",
    sandbox: str = "apptainer",
    sif: str = "proofbench-sandbox.sif",
    network: bool = True,
    search: bool = False,
    search_provider: str = "tavily",
    lean_mcp: bool = True,
    project_dir: str = "/opt/proofbench",
    tool_timeout: int = 1800,
    sessions: int = 4,
    session_output_tokens: int = 120_000,
    session_tokens: int = 40_000_000,
    session_working_time: int = 5400,
    note_tokens: int = 32_000,
    comparator: bool = True,
    cores: int | None = None,
    memory_gb: int | None = None,
    provider_retries: int = 2,
    provider_backoff: float = 30.0,
    agent: str = "inspect",
    claude_code_version: str = "stable",
    rush: bool = False,
    continue_from: str | None = None,
    seed: str | None = None,
    direction: str | None = None,
) -> Task:
    if agent not in ("inspect", "claude_code"):
        raise ValueError(f"unknown agent {agent!r}; use inspect or claude_code")
    if rush and agent != "claude_code":
        raise ValueError("rush=true is a prompt of agent=claude_code")
    if continue_from:
        if agent != "claude_code":
            raise ValueError("continue_from continues an attempt of agent=claude_code")
        continue_from = str(Path(continue_from).resolve())  # Inspect runs tasks from the task file's directory
        if not Path(continue_from).exists():
            raise ValueError(f"continue_from: {continue_from} does not exist")
    if seed:
        if agent != "claude_code" or continue_from:
            raise ValueError("seed starts a fresh attempt of agent=claude_code (not with continue_from)")
        seed = str(Path(seed).resolve())
        if not Path(seed).is_dir():
            raise ValueError(f"seed: {seed} is not a folder")
    direction_text = ""
    if direction:
        if not rush:
            raise ValueError("direction is a paragraph of the Rush prompt (rush=true)")
        direction = str(Path(direction).resolve())
        # one paragraph block between the budget paragraph and "Work incrementally"
        direction_text = "\n" + Path(direction).read_text(encoding="utf-8").strip() + "\n"
    # The Lean server gets only this environment (nothing is inherited from the image), so it
    # needs the image's PATH and ELAN_HOME to find lake.
    lean_env = {"LEAN_PROJECT_PATH": project_dir, "PATH": IMAGE_PATH, "ELAN_HOME": "/opt/elan",
                "HOME": "/root" if sandbox == "docker" else "/tmp"}
    # Inspect's bash and python, with a note when a command was killed with signal 9 (tools.py)
    tools = [bash(timeout=tool_timeout, memory_gb=memory_gb), python(timeout=tool_timeout, memory_gb=memory_gb),
             text_editor(timeout=tool_timeout)]
    if lean_mcp and agent == "inspect":
        server = mcp_server_sandbox(name="lean", command="lean-lsp-mcp", cwd=project_dir, env=lean_env)
        # Without network the web-backed search tools only return errors; the
        # same subset is removed for every model.  Names as of lean-lsp-mcp 0.31.
        if network:
            tools.append(mcp_tools(server))
        else:
            tools.append(mcp_tools(server, tools=LEAN_MCP_OFFLINE_TOOLS))
    if search and agent == "inspect":
        if search_provider == "anthropic":
            tools.append(builtin_web_search([ANTHROPIC_BASIC_SEARCH]))
        elif search_provider == "tavily":
            tools.append(web_search())
        else:
            raise ValueError(f"unknown search provider {search_provider!r}; anthropic or tavily (see search.py)")

    if sandbox == "docker":
        compose = ROOT / "image" / ("compose.yaml" if network else "compose-offline.yaml")
        sandbox_spec = ("docker", str(compose))
    elif sandbox == "apptainer":
        from inspect_apptainer import ApptainerSandboxConfig  # registers the sandbox type

        sif_path = Path(sif) if Path(sif).is_absolute() else ROOT / sif
        sandbox_spec = (
            "apptainer",
            ApptainerSandboxConfig(
                image=str(sif_path),
                network="host" if network else "none",
                # The image is read-only and the agent is not root: scratch space where
                # it writes, and the project's build directory seeded from the image
                # (the prebuilt statement library; lake writes the submission's outputs
                # next to it).  No writable tmpfs: rootless Apptainer provides it with
                # fuse-overlayfs, which runs out of file descriptors in a long Lean
                # session (TUBAF, 2026-11-01: three attempts of a run lost sessions).
                writable=["/tmp", "/var/tmp", f"{project_dir}/Submission", f"{project_dir}/.lake/build"],
                seed=[f"{project_dir}/.lake/build"],
                writable_tmpfs=False,
                workdir=project_dir,
                # second, always-offline instance where the scorer grades (its home
                # stays the small in-memory one, and grading has no memory cap)
                services={"verifier": {"network": "none", "writable_home": False, "memory_limit_mb": None}},
                # inspect_swe installs Claude Code as root under /var/tmp
                root_as_user=agent == "claude_code",
                # Claude Code keeps its conversation record in the home, and the agent
                # its pip cache: a full 64 MiB in-memory home crashed session 2 of the
                # P063 run (TUBAF job 16802, 2026-11-29), so the home is host scratch
                writable_home=agent == "claude_code",
                # the attempt's share of the job's memory, as the prompt states: above it the
                # sandbox's largest process is killed (v2; inspect-apptainer memory_limit_mb)
                memory_limit_mb=memory_gb * 1024 if memory_gb else None,
            ),
        )
    else:
        raise ValueError(f"unknown sandbox {sandbox!r}; use docker or apptainer")

    if agent == "claude_code":
        solver = claude_code_sessions(
            sessions=sessions,
            output_tokens=session_output_tokens,
            total_tokens=session_tokens,
            working_seconds=session_working_time,
            tool_timeout=tool_timeout,
            network=network,
            search=search,
            lean_mcp=lean_mcp,
            lean_mcp_env=lean_env,
            project_dir=project_dir,
            version=claude_code_version,
            rush=rush,
            continue_from=continue_from,
            seed=seed,
            provider_retries=provider_retries,
            provider_backoff=provider_backoff,
        )
    else:
        solver = handoff_sessions(
            tools,
            sessions=sessions,
            output_tokens=session_output_tokens,
            total_tokens=session_tokens,
            working_seconds=session_working_time,
            note_tokens=note_tokens,
            provider_retries=provider_retries,
            provider_backoff=provider_backoff,
        )

    return Task(
        dataset=load_samples(statements, ids, project_dir, comparator, tool_timeout, search, network, agent,
                             rush, sessions, session_output_tokens, cores, memory_gb, direction_text),
        solver=solver,
        scorer=lean_check(),
        sandbox=sandbox_spec,
        metadata={
            "search": search,
            # agent=claude_code: its WebSearch, served by the model provider's own search
            "search_provider": (search_provider if agent == "inspect" else "claude_code_websearch") if search else None,
            "network": network,
            "lean_mcp": lean_mcp,
            "sandbox_type": sandbox,
            "ids": ids,
            "sessions": sessions,
            "session_output_tokens": session_output_tokens,
            "session_tokens": session_tokens,
            "session_working_time": session_working_time,
            "note_tokens": note_tokens,
            "comparator": comparator,
            "provider_retries": provider_retries,
            "provider_backoff": provider_backoff,
            "agent": agent,
            "claude_code_version": claude_code_version if agent == "claude_code" else None,
            "rush": rush,
            "continue_from": continue_from,
            "seed": seed,
            "direction": direction,
        },
    )
