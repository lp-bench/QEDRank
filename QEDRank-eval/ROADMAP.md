Keep every item short: not much explanations.
When an item is done, delete it. When part of it is done, delete only that part.

# Roadmap
- Decide the next pilot (model, problems). Last: `qwen3.8-27b` solved P109–P111 3/3 (sessions 4, 3, 3; 40k output tokens/session; Comparator off, so unverified until regraded with Comparator).
- Wider local run of free Qwen on more problems, exercising Matroid (P002/P015). (needs your yes: more problems go to the university endpoint)
- When websearch is on, we must (?) allow the agent install Lean libraries and incorporate them in their proof. Checker must be adjusted accordingly because currently checker does not allow it. We should have this as a swtichable option. --libraries-on --libraries-off
(Claude: a library's code runs at compile time inside the same containers as the agent's own code, so no new way to reach the host, but unaudited third-party code. Belongs to the search-on configuration: finding and using a library is a capability we measure; fair because every model gets the same switch.)

## v2 of the harness, after the paper (changes evaluation code or agent behaviour; not during the campaign)
- Memory accounting per sandbox: a sandbox's processes must not depend on the neighbours' memory use (the job's 160 GB is shared by 8 sandboxes; the kernel killed the model's own computations in a few attempts, grading untouched).
- Working-time cap per session: Inspect (0.3.276, and still 0.3.292) does not enforce a scoped `working_limit` during a run (checked only on checkpoint restore); check it after each tool call in sessions.py, or drop the parameter. See notes/session_limits_2026-11-03.md.
- Scorer: a Comparator failure caused by its own setup ("failed to cache artifact", read-only file system) should be "could not run" (status N), not a rejection. See notes/grading_environment_2026-11-02.md.
- Slurm marks a job OUT_OF_MEMORY after any oom_kill even when the run finished and archived; the wrapper could say so in its last line.
- Feed the layer-1 verdict back: a later session starts from the files, their Lean output and the handoff note, but not from the rule check's result; P083 (Fable, no search) was a correct proof rejected four times for an altered reference `open` line, and the model never learned why (it followed its own note "submit done"). Show the rejection reasons at the start of the next session.
- Tell the model its limits (prompt change): an environment paragraph in the session prompt (cores, memory, tool timeout, network state), as commercial harnesses do in tool descriptions and system prompts.
- Explain kills: a wrapper around tool commands that turns a memory kill (bare "Killed", exit 137) into a message such as "process killed: the sandbox's memory limit was reached", so the model adapts instead of retrying (P053 retried 18 times in the Opus run).

## Claude not needed after this line. ##

WAITING for DECISION/HPC ACCESS/OTHER REASON
- inspect-apptainer: test on HPC; pick a license.
- Record cost per session. (not yet because we use free models for pilots.)
- Test P002/P015 (Matroid) end to end. (done automatically once we have a full run of an agent on all problems.)
- Run `scripts/hpc_preflight.sh proofbench-sandbox.sif` on Capella first (network namespace, binds, Landlock, tmpfs size).
- Set up a read-only GitHub deploy key on the HPC cluster.
- Release the Apptainer sandbox as a package with the paper, meaning that will will publish harness on github. this is now "inspect-apptainer" repo.
- push the statements repo (now `proofbench`) to private GitHub repo.

## CHANGES for me NOW
- data/problem_dates.csv: check the drafted years (82 unchecked, 28 of them empty; the year the proof first became public), then set status to `checked`. Draft rule in scripts/prefill_problem_dates.py.
- data/model_facts.csv (25 models, vendor sources, conflicts in `note`): check, then set status to `checked`. DeepSeek, Kimi and Qwen state no training cutoff, so they are left out of the contamination split.
- Model choice: see notes/model_availability_2026-10-08.md. Closed 2025 models are retired; o3 and GPT-5 shut down 11 Dec 2026.
- Reference solutions (only used by scripts/check_statements.sh): P011_sol is incomplete (sorry) and its statement differs from P011; P098_sol no longer compiles (Mathlib API). 8 pass both layers, 7 need the proctor library.
- ProofBench's `Hypergraph` (Mathlib_Problems/Combinatorics/Hypergraph/Basic.lean, used by P008, P029–P036, P043) clashes with Mathlib's new `Hypergraph` (v4.33): both in one file fails. Rename ours (e.g. namespace `ProofBench`) so agents can `import Mathlib`.
- P017 (2 `sorry`s), P070 (3): decide whether the agent must prove every `sorry` (current rule) or some are given facts.
- Ask ZIH: is rootless Podman available on Capella? (then use inspect-podman)
(Claude: Podman = a Docker-compatible container tool that can run without root. A ready-made Inspect sandbox for it exists (VectorInstitute/inspect-podman). If Capella offers it, we could use that instead of our own inspect-apptainer. One question in the ZIH email.)
- Paper: allowed imports also include Matroid, `Archive.Sensitivity`, imported statements.
(Claude: yes, one sentence in the grading section.)
- Paper: not only commercial APIs (Qwen via university endpoint, Kimi self-hosted).
(Claude: yes, one sentence in the harness section.)
- Paper: say each model gets one session chain per problem, never a restart.
- Paper: cite lean-eval and LeanOpenProblems as the grading designs we followed (one sentence in the grading section).
(Claude: yes. Prefer the standard term pass@1 (one attempt per problem), with "one epoch in Inspect" as a footnote; "epoch" alone usually means a training pass to readers.)
- Paper (sessions section): every session asks the model to keep the file compiling, with `sorry` for unfinished steps replaced one at a time; only the final submission must be `sorry`-free.

## OPTIONAL
- Support Gemini and Grok: libraries installed; test one sample each once keys exist.