# LPBench evaluation harness

[Website](https://lp-bench.github.io) ·
[Problems](https://github.com/lp-bench/lp-bench) ·
**Evaluation harness** (this repository) ·
[Apptainer sandbox](../inspectAI-apptainer)

This harness runs AI agents on [LPBench](https://github.com/lp-bench/lp-bench),
a benchmark of 118 research-level problems stated in Lean 4, and grades their
proofs with Lean alone. Every model gets the same agent loop, the same tools,
the same budget and the same sandbox, so differences in the results come from
the models and not from their tooling. It is built on
[Inspect AI](https://inspect.aisi.org.uk/) and runs its sandbox with Apptainer (the
default), on a Linux PC or an HPC cluster without root, or with Docker.

## How an evaluation works

1. **Sandbox.** Each problem gets its own container with Lean, Mathlib and the
   definitions that problem needs, and nothing else: no network (unless web
   search is on), no API keys, no other problems and no grading material.
2. **Agent.** A ReAct agent (a loop of reasoning steps and tool calls) works on
   the problem with a shell, Python, a file editor and the Lean language server
   (lean-lsp-mcp: goal states, diagnostics, Mathlib search). An optional web
   search tool gives every model the same plain Tavily results (title, URL,
   extract of the page), not an answer written by the search engine's own
   language model, which is all that Inspect's Tavily provider would pass on;
   the agent reads pages with curl. `SEARCH_PROVIDER=anthropic` gives Claude
   models Anthropic's built-in search instead (basic version, without
   server-side code). SageMath (with GAP
   and nauty), sympy, networkx, python-sat and the SAT solver CaDiCaL are
   installed. A proof may be split over several files.
3. **Sessions with handoff.** An attempt consists of up to 4 fresh sessions,
   each with an output-token budget (120,000 by default). At the end of a
   session the agent writes a handoff note in a fixed format (proved lemmas,
   open goals, failed approaches, unsaved drafts) that starts the next one.
   Fresh sessions keep models with short and long context windows comparable.
   An agent that is stuck may end a session early by submitting a short
   status; after a reply without a tool call it is told how much of the
   session's output budget is left. The prompts never say how many sessions
   there are, and the last session writes a note too: an unsolved attempt
   can thus be continued by a later run with more sessions, from the same
   state. For this, an attempt that ends unsolved keeps a snapshot of every
   file the agent created or changed in its sandbox (Lean build outputs and
   caches left out, at most 10 MB) in the log.
4. **Grading.** After every session, the source text of the submission is
   checked in a fresh container that the agent never touched, in two layers:
   - [`image/check_proof.py`](image/check_proof.py): the statement and its
     definitions are unchanged, imports are allowed, there is no `sorry`, new
     axiom, `native_decide` or meta-level trick, the files compile, and the
     theorem uses only the permitted axioms;
   - [Comparator](https://github.com/leanprover/comparator), the Lean FRO's
     adversarial proof checker, which rebuilds statement and proof in a
     Landlock sandbox and replays the proof through the Lean kernel, also
     against the permitted axioms.

   The permitted axioms are Lean's standard three (`propext`,
   `Classical.choice`, `Quot.sound`), unless a problem's database entry
   restricts them (`permitted_axioms`): a constructive problem omits
   `Classical.choice`, and the prompt then says so.

   The first session that passes ends the attempt. For an open problem, a
   proof of its negation (the theorem `Pxxx_disprove` in
   `Pxxx_DISPROVE.lean`) counts as well: the agent sees both files, either
   one solves the problem, and each is graded against its own statement.
   For every other problem, an agent convinced that the statement is false as
   formalized can submit a text starting with `FALSE:` and an explanation: this
   ends the attempt, unsolved, and is recorded for review by hand.
5. **Records.** Each run freezes its configuration in `manifest.json` (harness
   commit, a hash of the evaluation code the model faces, image, Lean and Mathlib
   versions, problem commit, model, reasoning effort, search, budgets), and [`scripts/analyze.py`](scripts/analyze.py)
   writes one row per attempt to `results.csv`: verdict, polarity (prove or
   disprove), sessions used, input tokens (cached or not) and output tokens,
   cost at the list prices in [`data/model_prices.yml`](data/model_prices.yml)
   (Anthropic models; the free GWDG models have none), total and working time, tool and model calls, replies cut off at the token
   cap and refused replies, the largest context a single call needed, proof
   length and axioms, and whether the agent objected to the statement
   (`FALSE:`), with every submitted text other than "done".
   When a run ends, `run.sh` writes the SHA-256 checksums of these files to
   `SHA256SUMS` in the same folder and archives the run, the zipped folder and
   its checksums, as a new version of the project's Zenodo record
   ([`scripts/zenodo_publish.py`](scripts/zenodo_publish.py)); the receipt
   goes to `ZENODO.json`. The record's files stay restricted until
   publication. Only a complete run is archived: one that got to the end with
   a verdict (C or I) for every problem. A run that stopped early or has a
   problem without a verdict (a provider failure, status `N`, or a sample
   error) is skipped with the reason; `ZENODO=force` archives it anyway, and
   the message gives the command to archive it later. If the upload fails,
   the run is unaffected and the message says how to retry.

   One-time setup: a published Zenodo record with restricted files (any
   file, for example a short README, is needed to publish it), and a
   personal access token with the scopes `deposit:write` and
   `deposit:actions`. Add to `.env`: `ZENODO_TOKEN=<token>` and
   `ZENODO_CONCEPT=<concept record ID>` (the number in the record's "Cite all
   versions" DOI). Without them the step is skipped. A record holds 100 files,
   about 50 runs. For a test, use https://sandbox.zenodo.org with its own
   token and `ZENODO_API=https://sandbox.zenodo.org/api`. A test run that
   should not be archived takes `ZENODO=off`.
6. **Statistics.** [`scripts/stats.py`](scripts/stats.py) turns one or more
   runs into the tables of a results section, one row per configuration
   (model, search on or off; a configuration run in parts is pooled, with a
   warning when parts differ in their settings): solve rates with 95% bootstrap
   intervals (overall and per category), paired McNemar tests between models
   with Holm correction, a contamination split (proof public before or after
   the model's training cutoff), solve rate by release date, and per problem
   the earliest and the smallest model that solved it. Problem dates and model
   facts are in [`data/`](data/).

## Quick start

```bash
git clone https://github.com/lp-bench/QEDRank
cd QEDRank/QEDRank-eval
git clone https://github.com/lp-bench/lp-bench proofbench   # the problems
scripts/setup.sh && . .venv/bin/activate     # Python environment with the harness

export IDS="P088 P089 P090"            # problems of this run (three calibration problems)
scripts/build_image.sh --apptainer    # sandbox image proofbench-sandbox.sif, about 40 min (--sif: via Docker)
echo "ANTHROPIC_API_KEY=..." >> .env   # keys stay on the host; the agents never see them
MODEL=anthropic/claude-opus-5-5 scripts/run.sh
inspect view --log-dir logs            # browse the transcripts
```

## On an HPC cluster with Apptainer

Clusters rarely offer Docker. The same image runs under Apptainer through
[inspect-apptainer](../inspectAI-apptainer), which is part of this repository and
installed by `scripts/setup.sh`, and it can be built there without root:

```bash
scripts/setup.sh && . .venv/bin/activate
IDS="..." scripts/build_image.sh --apptainer          # from image/proofbench.def, about 40 min
IDS="..." scripts/build_image.sh --update old.sif     # after problems change: rebuild on top of an image
scripts/hpc_preflight.sh proofbench-sandbox.sif       # network namespace, binds, Landlock, tmpfs
IDS="..." MODEL=... sbatch scripts/slurm_eval.sbatch  # one run as a Slurm job
```

Where Docker is available, `scripts/build_image.sh --sif` builds the Docker
image and converts it. `scripts/hpc_preflight.sh` prints PASS, WARN or FAIL for
everything the harness needs from the cluster; run it once on a compute node.

**Lake's artifact cache (required for the Comparator).** A Lean package in the
image may enable Lake's artifact cache (`enableArtifactCache = true`; the Matroid
package does). Lake then wants to write `$HOME/.cache/lake` whenever it replays
such a module, and the Comparator runs `lake build` in a Landlock sandbox where it
cannot, so every proof importing the package would be rejected with "build failed".
A pre-filled cache is mounted read-only into every sandbox:

```bash
scripts/make_lakecache.sh proofbench-sandbox.sif lakecache   # once per image, about a minute
scripts/hpc_preflight.sh proofbench-sandbox.sif lakecache/lake   # checks the cache with the real Comparator
IDS="..." MODEL=... scripts/run.sh   # mounts lakecache/lake itself (LAKECACHE=<dir> for another), also under sbatch
```

With the artifacts present Lake writes nothing. `scripts/run.sh` (and so the
Slurm wrapper, which calls it) refuses to start an Apptainer run without the
cache (`LAKECACHE=none` overrides, for an image whose packages do not enable the
cache), and the run's manifest records the cache's checksum (`lake_cache_sha256`).
The Docker sandbox mounts no cache: where the kernel enforces Landlock inside the
container, a proof importing Matroid then ends as N ("Comparator could not run"). An attempt graded without the mount can be
re-graded with `scripts/comparator_offline.py RUN_DIR Pxxx`, which re-runs the
same Comparator on the archived files; the paper scripts pick the record up
(see `notes/grading_environment_2026-11-02.md`).

## On Windows

Linux is the reference platform, but the harness also runs on Windows with the
Docker sandbox (Apptainer is Linux-only): start Docker Desktop and use Git Bash,
which comes with Git for Windows. Set two variables in every Git Bash window
before the quick start's commands:

```bash
export PYTHONUTF8=1        # Python reads and writes UTF-8 (the Lean files are full of Unicode)
export MSYS_NO_PATHCONV=1  # Git Bash leaves Linux paths such as /opt/proofbench alone
export SANDBOX=docker      # Windows has no Apptainer: build the image with scripts/build_image.sh
scripts/setup.sh python && . .venv/Scripts/activate   # Windows keeps the environment in .venv/Scripts
```

## Models

- Commercial models through Inspect's providers: `anthropic/...`, `openai/...`,
  `google/...`, `grok/...`, with the provider's API key in `.env`. Chat
  subscriptions do not work; access is through the providers' APIs.
- Any OpenAI-compatible endpoint as `openai-api/<name>/<model>`, with
  `<NAME>_API_KEY` and `<NAME>_BASE_URL` in `.env`. For example a hosted
  open-weight model (`QWEN_BASE_URL=https://chat-ai.academiccloud.de/v1`, the
  GWDG Chat AI service), or a model you serve yourself with vLLM on a GPU node
  (`KIMI_BASE_URL=http://<gpu-node>:8000/v1`).

## Options

`scripts/run.sh` reads its settings from environment variables:

| Variable                | Default       | Meaning                                         |
|-------------------------|---------------|-------------------------------------------------|
| `IDS`                   | required      | problems to run, e.g. `"P088 P089 P090"`        |
| `MODEL`                 | required      | model, as above                                 |
| `EFFORT`                | `xhigh`       | reasoning effort (`low` ... `max`); empty = none |
| `SEARCH`                | `false`       | web search: plain Tavily results, every model   |
| `NETWORK`               | = `SEARCH`    | internet access in the sandbox                  |
| `SANDBOX`               | `apptainer`   | `apptainer` or `docker`                         |
| `AGENT`                 | `inspect`     | `inspect` or `claude_code` (see below)          |
| `STATEMENTS`            | `proofbench`  | statements repository; another one needs its own image (`build_image.sh ... PATH`) |
| `ZENODO`                | `on`          | archive the run; `off` by default for other `STATEMENTS` |
| `CLAUDE_CODE_VERSION`   | `stable`      | Claude Code release: `stable`, `latest`, `2.1.326` ... |
| `RUSH`                  | `off`         | `on`: the "Open-problem Rush" prompt for a long research run (Claude Code only) |
| `CONTINUE_FROM`         | empty         | run folder of an earlier run: its unsolved attempts get `SESSIONS` more sessions (Claude Code only) |
| `COMPARATOR`            | `on`          | second grading layer                            |
| `LAKECACHE`             | `lakecache/lake` | Lake's artifact cache for the Comparator (Apptainer); `none` = no mount |
| `SESSIONS`              | `4`           | sessions per problem                            |
| `SESSION_OUTPUT_TOKENS` | `120000`      | output-token budget per session                 |
| `MAX_TOKENS`            | `64000`       | output-token cap per model reply                |
| `TOOL_TIMEOUT`          | `1800`        | seconds per bash/python call (stated in the prompt) |
| `MAX_RETRIES`           | `8`           | retries of a failing request (about 13 min)     |
| `PROVIDER_RETRIES`      | `2`           | uncounted restarts of a session ended by a provider error |
| `PROVIDER_BACKOFF`      | `30`          | seconds before such a restart, times its number |
| `MAX_SAMPLES`           | `4`           | problems in parallel                            |

Changing any setting that `manifest.json` records makes a new run.

## Claude Code as the agent

`AGENT=claude_code` replaces the ReAct agent of step 2 by the Claude Code CLI,
Anthropic's own agent harness, running inside the same sandbox with its own
tools (shell, file editing, search in files, subagents, to-do lists), its own
system prompt and its own context compaction, plus the Lean language server.
The package `inspect_swe` installs the CLI in the sandbox and routes its model
calls back through Inspect, so the model, `EFFORT`, `MAX_TOKENS`, the session
limits, the cost, the log and the grading stay the same; subagents and
background calls use the evaluated model too. Sessions differ from step 3:
there is no handoff note, and every later session resumes the same Claude Code
conversation with the result of the check. With `SEARCH=true` the agent has
Claude Code's WebSearch (the model provider's built-in search, Anthropic's for
Claude) instead of the Tavily tool; with `NETWORK=true`, WebFetch and curl.
`manifest.json` records the agent and the `inspect_swe` version, the sample's
store the Claude Code release used, and `results.csv` the agent; run folders
end in `_claude_code`. The CLI is downloaded on the host once (about 370 MB,
cached in `~/.cache/inspect_swe`), so the host needs internet even for runs
without network. Example, an open problem with search:

```
AGENT=claude_code IDS=P063 MODEL=anthropic/claude-opus-5-5 EFFORT=max SEARCH=true scripts/run.sh
```

The runs of the paper used `AGENT=inspect`.

For a long research run on an open problem, `RUSH=on` replaces the paragraph of the first prompt
on how a session ends by the "Open-problem Rush" text (`FIRST_RUSH` in
`proofbench_eval/claude_code.py`): it states the number of sessions and their budget and asks
the agent not to stop early, and every later session asks it to continue. Background material
for a problem, such as the manuscript its statement library formalises, goes into a
`materials/` folder next to the problem file in the statements repository: its committed files
are copied into the sandbox at `Submission/Pxxx/materials/` and named in the prompt; they are
never graded.

A finished run can be continued: `CONTINUE_FROM=logs/<run> IDS=... SESSIONS=<n> scripts/run.sh`
(same `AGENT=claude_code` and the other settings as before) gives every unsolved attempt of that
run `n` more sessions. Each attempt keeps a snapshot of the files the agent changed and Claude
Code's own record of the conversation in its log; the new run puts both back into a fresh
sandbox and resumes the same conversation (`claude --resume` with the earlier session id), the
session numbering goes on, and the earlier Claude Code release is used unless
`CLAUDE_CODE_VERSION` names one. Files beyond the snapshot's 10 MB budget (smallest and
`Submission/` first) are not restored; the new run records what it restored as
`continued_from`. Run folders of continued runs end in `_continued`.

## Repository layout

```
proofbench_eval/task.py      Inspect task: agent, tools, sandbox, instructions
proofbench_eval/sessions.py  sessions with handoff notes
proofbench_eval/claude_code.py  AGENT=claude_code: sessions run by the Claude Code CLI, resuming its conversation
proofbench_eval/scorer.py    two-layer grading in a fresh verifier container
image/check_proof.py         layer 1: statement unchanged, imports, forbidden constructs, compile, axioms
image/Dockerfile             sandbox image: Lean, Mathlib, statement library, lean-lsp-mcp,
                             Comparator, Python tools, SageMath, CaDiCaL
image/proofbench.def         the same image as an Apptainer recipe
scripts/setup.sh             one-time setup: .venv with the harness and ../inspectAI-apptainer
scripts/build_image.sh       stage the statements the selected problems import; build the image
scripts/run.sh               one run: manifest, evaluation, results.csv
scripts/slurm_eval.sbatch    one run as a Slurm job with the Apptainer sandbox
scripts/hpc_preflight.sh     day-one checks on a cluster
scripts/analyze.py           logs -> results.csv
scripts/extract_proofs.py    logs -> proofs/<problem>/Submission/... (final files, helpers included)
scripts/stats.py             runs -> intervals, model comparisons, contamination split, difficulty
scripts/prefill_problem_dates.py  draft of data/problem_dates.csv from the development repository
data/problem_dates.csv       when each problem's proof became public (year; status checked/unchecked/open)
data/model_facts.csv         release date, training cutoff and size of each model, with sources
data/model_prices.yml        list prices per million tokens, for Inspect's cost tracking
tests/grader_attacks/        cheating attempts the grader must reject, and run.sh to check both layers
tests/test_targets.py        proof or disproof: which file is graded and reported (fake sandbox, seconds)
tests/mock_run.py            a whole two-session run with a scripted mock model, no API: notes, snapshot (Apptainer, 1 min)
tests/claude_code_mock_run.py the same with AGENT=claude_code: the real CLI driven by a mock model, resume, objection (1 min)
tests/claude_code_limit_run.py AGENT=claude_code: a session ended by its token budget, and the next one resumes (1 min)
tests/claude_code_continue_run.py CONTINUE_FROM: a second run continues the attempt of a first, files and conversation (2 min)
tests/comparator_smoke.py    grading on a new image without a reference solution: a synthetic challenge through Comparator (1 min)
tests/lakecache_launch.sh    run.sh (also under sbatch) mounts Lake's cache for the Comparator, or refuses to start (no API, 20 s)
tests/provider_errors_run.py the same with a rate limit and a used-up daily limit: NOANSWER, not INCORRECT
tests/zenodo_publish_guard.py the uploader with concurrent runs: another run's draft is waited for, a lock serializes uploads (fake API, seconds)
tests/objection_run.py       a mock agent replies without a tool call (budget nudge), then submits FALSE:
tests/constructive_run.py    a proof using Classical.choice, submitted to a problem declared constructive, is rejected
tests/timeout_run.py         a tool call over its limit ends at once, runs once, and leaves no process behind
tests/working_cap_run.py     the session's working-time cap ends a session in both agent modes; Comparator setup failures (3 min)
tests/memory_cap_run.py      an attempt over its memory cap loses the command, which gets the note on memory (1 min)
```

## Good to know

- A submission is the main file `Submission/Pxxx.lean` plus every file under
  `Submission/` that it imports, transitively. All of them are checked and
  built before the main file compiles.
- Layer 1 is a permissive pre-filter that picks promising candidates;
  Comparator makes the final judgment. Keep it on (`COMPARATOR=on`) for every
  graded run: some tricks pass layer 1 by design (see tests/grader_attacks).
- Comparator needs Landlock in the host kernel; `scripts/hpc_preflight.sh`
  checks that it actually engages.
- Comparator's Landlock sandbox also blocks Lake's artifact cache; mount the
  pre-filled cache described under "On an HPC cluster" or proofs importing a
  package that enables the cache are rejected as "build failed".
- Claimed solutions of open problems are checked by hand before any claim is
  made.
- Provider and sandbox failures are not the model's: a session ended by a rate
  limit, a server or connection error, or a sandbox that stopped working (its
  node out of file descriptors, the instance gone) is started again without
  counting, and a used-up
  account budget (daily limit, quota, credit) stops the problem at once; so do
  used-up search credits (Tavily refusing every search), instead of the agent
  working on without search. An unsolved problem stopped this way is scored
  NOANSWER (status `N` in `results.csv`, left out of the rates); run it again.
- Runs ending at the same time do not share a Zenodo draft: the uploader takes a
  lock next to the run folders and waits for another run's draft to be published
  (`ZENODO_WAIT`, default 3 hours); see `notes/zenodo_uploads_2026-11-03.md`.
- The per-session working-time cap (`SESSION_WORKING_TIME`) is not enforced by
  Inspect (0.3.276, and still 0.3.292) during a run (scoped working limits are checked only on
  checkpoint restore). Up to tag official-v1.2 (the paper's runs) it was therefore never
  applied, see `notes/session_limits_2026-11-03.md`; since v2 the harness checks it itself,
  after every turn (agent=inspect) or before every model call of Claude Code, and a session
  that passes it ends with `ended_by` "working". For long research sessions (`RUSH=on`) set
  `SESSION_WORKING_TIME` high enough.
- Since v2: the next session's prompt shows the rule check's verdict on the previous one; the
  prompt states the cores and memory one attempt may use (`CORES`, `MEMORY_GB`, by default the
  job's or machine's divided by the problems that run at the same time), and the memory is
  enforced per sandbox (its largest process is killed above it; `MEMORY_GB=0` for no cap and
  no statement); a shell or Python call killed with signal 9
  gets a note that memory probably ran out (agent=inspect, `proofbench_eval/tools.py`); a
  Comparator that could not run in its own environment (lake's artifact cache, a missing
  grading tool) gives NOANSWER (status `N`), not a rejection; and the Slurm wrapper's last
  line says when Slurm's OUT_OF_MEMORY only means that the kernel killed an agent's
  computation while the run finished.
- Reasoning-effort settings differ between vendors, and some models always
  think; record the effort per model and report it.
- `scripts/check_statements.sh`, `scripts/verify_comparator.sh` and
  `scripts/solution_to_submission.py` test the grading against our reference
  proofs; they need the private development repository.
- `tests/grader_attacks/run.sh` grades known cheating attempts (changed
  statements or definitions, axioms, instances or `variable`s that change what
  the statement means, kernel bypasses, ...) with each layer separately; see
  [its README](tests/grader_attacks/README.md).
