#!/usr/bin/env bash
# Launcher test of the Lake-cache mount (notes/grading_environment_2026-11-02.md): scripts/run.sh,
# also when started by scripts/slurm_eval.sbatch, mounts lakecache/lake read-only at
# $HOME/.cache/lake in every Apptainer sandbox, refuses to start without the cache, and the
# manifest records it.  No API, no sandbox: `inspect` is replaced by a bash function that records
# the environment run.sh hands to it.  A few seconds.  Needs lakecache/lake (scripts/make_lakecache.sh).
# (End to end, 2026-12-13: a known-good P015 proof graded through run.sh ended N, "Comparator could
# not run", with LAKECACHE=none and C with the default mount; image b41c11aaf9ec37f2.)
# usage: tests/lakecache_launch.sh
cd "$(dirname "$0")/.."
[ -e .venv/bin/activate ] && . .venv/bin/activate
[ -d lakecache/lake/outputs ] || { echo "SKIP: no lakecache/lake (scripts/make_lakecache.sh)"; exit 0; }
T=$(mktemp -d); TAG=zz_lakecache_launch_$$
trap 'rm -rf "$T" logs/${TAG}_*' EXIT
echo dummy > "$T/dummy.sif"
inspect() { { echo "BIND=${APPTAINER_BIND:-}"; echo "SBIND=${SINGULARITY_BIND:-}"; echo "LAKECACHE=${LAKECACHE:-}"; } > "$STUB_OUT"; }
export -f inspect
CACHE=$(realpath lakecache/lake)
WANT="$CACHE:$HOME/.cache/lake:ro"
fails=0
check() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1: got '$2', want '$3'"; fails=$((fails + 1)); fi; }
field() { [ -e "$STUB_OUT" ] && sed -n "s/^$1=//p" "$STUB_OUT" || echo "(not started)"; }
manifest() { python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('lake_cache',''))" "logs/${TAG}_$1/manifest.json" 2>/dev/null || echo "(no run folder)"; }
launch() {  # case name, launcher, then VAR=value settings
  local name=$1 launcher=$2; shift 2
  export STUB_OUT=$T/$name.env
  env -u APPTAINER_BIND -u SINGULARITY_BIND -u LAKECACHE "$@" SLURM_SUBMIT_DIR="$PWD" IDS=P015 \
    MODEL=mockllm/model ZENODO=off SIF="$T/dummy.sif" RUN_ID="${TAG}_$name" bash "$launcher" > "$T/$name.out" 2>&1
  status=$?
}

launch default scripts/run.sh
check "run.sh mounts the cache" "$(field BIND)" "$WANT"
check "run.sh mounts it for Singularity too" "$(field SBIND)" "$WANT"
check "manifest records the cache" "$(manifest default)" "$CACHE"

launch sbatch scripts/slurm_eval.sbatch
check "the Slurm wrapper gets the mount from run.sh" "$(field BIND)" "$WANT"

launch relative scripts/run.sh LAKECACHE=lakecache/lake
check "a relative LAKECACHE is made absolute" "$(field BIND)" "$WANT"

launch other scripts/run.sh APPTAINER_BIND=/tmp:/mnt/x
check "other binds are kept" "$(field BIND)" "/tmp:/mnt/x,$WANT"

launch none scripts/run.sh LAKECACHE=none
check "LAKECACHE=none mounts nothing" "$(field BIND)" ""
check "LAKECACHE=none is on record" "$(manifest none)" "none"

launch docker scripts/run.sh SANDBOX=docker
check "the Docker sandbox mounts nothing" "$(field BIND)" ""
check "Docker runs record no cache" "$(manifest docker)" "none"

launch missing scripts/run.sh LAKECACHE=/nonexistent/lakecache
check "a missing cache stops the run before it starts" "$status $(field BIND) $(manifest missing)" "1 (not started) (no run folder)"

launch twice scripts/run.sh APPTAINER_BIND="/tmp:$HOME/.cache/lake:ro"
check "a second mount at the same place stops the run" "$status $(field BIND)" "1 (not started)"

[ "$fails" = 0 ] && echo "all checks passed" || { echo "$fails check(s) failed; outputs in $T"; trap - EXIT; exit 1; }
