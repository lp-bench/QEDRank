"""Grading environment of a freshly built image, without a reference solution: a synthetic
challenge graded by Comparator exactly as the scorer grades a submission (same sandbox
configuration as task.py, same command as scorer.run_comparator), once with a correct proof
(must be accepted) and once with a wrong one (must be rejected).

The challenge restates a theorem of the image's statement library and the solution proves it
by that theorem, so lean4export and the kernel replay go through the library modules the
problems import: the check for an image whose statements have no reference solution here
(Open-Bench), or after a Lean or Mathlib update.  Default: the Mader library of Open-Bench's
P063.  Some minutes; no API, no network.

usage: .venv/bin/python tests/comparator_smoke.py SIF [IMPORT THEOREM STATEMENT]"""
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from inspect_apptainer import ApptainerSandboxConfig, ApptainerSandboxEnvironment  # noqa: E402
from proofbench_eval.scorer import COMPARATOR, COMPARATOR_LIB  # noqa: E402

PD = "/opt/proofbench"
SIF = str(Path(sys.argv[1]).resolve())
IMPORT, THEOREM, STATEMENT = sys.argv[2:5] if len(sys.argv) > 4 else (
    "ProofBench.Mathlib_Problems.Combinatorics.SimpleGraph.MaderProblem.ProfileMain",
    "Mader.exists_isVertexConnected_of_averageDegree_307",
    "∀ (V : Type) [Fintype V] (G : SimpleGraph V) [DecidableRel G.Adj] (k : ℕ), 1 ≤ k → "
    "(307 / 100 : ℚ) * k ≤ G.averageDegree → ∃ s : Set V, (G.induce s).IsVertexConnected (k + 1)",
)


def module(proof: str) -> str:
    return f"import {IMPORT}\n\nopen SimpleGraph\n\ntheorem smoke_check : {STATEMENT} := {proof}\n"


async def grade(env, proof: str) -> tuple[bool, str]:
    await env.write_file(f"{PD}/Submission/SmokeChallenge.lean", module("sorry"))
    await env.write_file(f"{PD}/Submission/SmokeSolution.lean", module(proof))
    config = {"challenge_module": "Submission.SmokeChallenge", "solution_module": "Submission.SmokeSolution",
              "theorem_names": ["smoke_check"], "permitted_axioms": ["propext", "Classical.choice", "Quot.sound"]}
    await env.write_file(f"{PD}/Submission/_comparator_smoke.json", json.dumps(config))
    build = await env.exec(["lake", "build", "Submission.SmokeChallenge", "Submission.SmokeSolution"], cwd=PD, timeout=3600)
    cmd = ["/bin/sh", "-c", f'cd "$1" && LD_LIBRARY_PATH={COMPARATOR_LIB} exec lake env {COMPARATOR} "$2"',
           "sh", PD, f"{PD}/Submission/_comparator_smoke.json"]
    result = await env.exec(cmd, timeout=3600)
    return result.success, (build.stdout + build.stderr)[-1500:] + "\n--- comparator ---\n" + (result.stdout + result.stderr)[-3000:]


async def main() -> int:
    config = ApptainerSandboxConfig(  # as in task.py
        image=SIF, network="none", writable=["/tmp", "/var/tmp", f"{PD}/Submission", f"{PD}/.lake/build"],
        seed=[f"{PD}/.lake/build"], writable_tmpfs=False, workdir=PD,
    )
    envs = await ApptainerSandboxEnvironment.sample_init("comparator-smoke", config, {})
    failures = 0
    try:
        env = envs["default"]
        for label, proof, expect in [("correct proof", f"fun V _ G _ k hk hd ↦ {THEOREM} V G k hk hd", True),
                                     ("wrong proof", "by sorry", False)]:
            ok, out = await grade(env, proof)
            good = ok == expect
            failures += not good
            print(("PASS " if good else "FAIL ") + f"{label}: comparator {'accepted' if ok else 'rejected'}")
            if not good:
                print(out)
    finally:
        await ApptainerSandboxEnvironment.sample_cleanup("comparator-smoke", config, envs, False)
    return 1 if failures else 0


sys.exit(asyncio.run(main()))
