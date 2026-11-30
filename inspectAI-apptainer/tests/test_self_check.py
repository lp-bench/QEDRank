"""Inspect's portable sandbox checks, plus Apptainer-specific ones."""

from inspect_ai.util import SandboxEnvironment, SandboxUserUnsupportedError
from inspect_apptainer import ApptainerSandboxConfig, ApptainerSandboxEnvironment
from inspect_ai.util._sandbox.self_check import *  # noqa: F401,F403

import pytest


async def test_host_environment_not_inherited(sandbox_env: SandboxEnvironment) -> None:
    import os

    os.environ["INSPECT_APPTAINER_LEAK_TEST"] = "leaked"
    try:
        result = await sandbox_env.exec(["sh", "-c", "echo [$INSPECT_APPTAINER_LEAK_TEST]"])
    finally:
        del os.environ["INSPECT_APPTAINER_LEAK_TEST"]
    assert result.stdout.strip() == "[]", f"host variable visible in the sandbox: {result.stdout!r}"


async def test_env_values_with_commas_and_quotes(sandbox_env: SandboxEnvironment) -> None:
    value = 'a,b "quoted" c=d'
    result = await sandbox_env.exec(["sh", "-c", 'printf "%s" "$V"'], env={"V": value})
    assert result.stdout == value, f"env value mangled: {result.stdout!r}"


async def test_no_network(sandbox_env: SandboxEnvironment) -> None:
    result = await sandbox_env.exec(
        ["sh", "-c", "tail -n +3 /proc/net/dev | cut -d: -f1 | tr -d ' '"]
    )
    assert result.stdout.split() == ["lo"], f"network interfaces visible: {result.stdout!r}"


async def test_pid_namespace(sandbox_env: SandboxEnvironment) -> None:
    result = await sandbox_env.exec(["sh", "-c", "ls /proc | grep -cE '^[0-9]+$'"])
    assert int(result.stdout.strip()) < 20, f"too many processes visible: {result.stdout!r}"


async def test_background_process_survives(sandbox_env: SandboxEnvironment) -> None:
    await sandbox_env.exec(["sh", "-c", "(sleep 60 >/dev/null 2>&1 &); echo started"])
    result = await sandbox_env.exec(["sh", "-c", "ps -o comm | grep -c '^sleep'"])
    assert result.stdout.strip() != "0", "background process did not survive the exec"


# Command lines of all processes in the instance, one per line.
PROCESSES = "for d in /proc/[0-9]*; do tr '\\0' ' ' < $d/cmdline 2>/dev/null; echo; done"


async def test_timeout_ends_every_process_and_runs_once(sandbox_env: SandboxEnvironment) -> None:
    # `setsid` and a nested `timeout` start processes outside the command's process group,
    # which an in-container `timeout` would miss; they also keep the output open.
    import time

    start = time.monotonic()
    with pytest.raises(TimeoutError):
        await sandbox_env.exec(
            ["sh", "-c", "echo run >> /tmp/runs; (setsid sleep 100 &); timeout 300 sleep 99"],
            timeout=2,
        )
    assert time.monotonic() - start < 15, "the exec outlived its limit"
    runs = await sandbox_env.exec(["cat", "/tmp/runs"])
    assert runs.stdout == "run\n", f"the command did not run exactly once: {runs.stdout!r}"
    procs = (await sandbox_env.exec(["sh", "-c", PROCESSES])).stdout
    assert "sleep 100" not in procs and "sleep 99" not in procs, f"processes survived: {procs!r}"


async def test_bounded_command_leaves_nothing_behind(sandbox_env: SandboxEnvironment) -> None:
    result = await sandbox_env.exec(
        ["sh", "-c", "setsid sleep 101 </dev/null >/dev/null 2>&1 & "
                     "nohup sleep 102 >/dev/null 2>&1 & echo ok"],
        timeout=30,
    )
    assert result.stdout.strip() == "ok"
    procs = (await sandbox_env.exec(["sh", "-c", PROCESSES])).stdout
    assert "sleep 101" not in procs and "sleep 102" not in procs, f"processes survived: {procs!r}"


async def test_exit_status_124_of_the_command_is_kept(sandbox_env: SandboxEnvironment) -> None:
    result = await sandbox_env.exec(["sh", "-c", "exit 124"], timeout=30)
    assert result.returncode == 124


async def test_bounded_command_gets_its_input(sandbox_env: SandboxEnvironment) -> None:
    result = await sandbox_env.exec(["sh", "-c", "wc -l"], input="a\nb\n", timeout=30)
    assert result.stdout.strip() == "2"


async def test_exec_as_other_user_refused(sandbox_env: SandboxEnvironment) -> None:
    with pytest.raises(SandboxUserUnsupportedError):
        await sandbox_env.exec(["id"], user="root")


async def test_root_as_user() -> None:
    """With `root_as_user`, a command requested as root runs as the invoking user (as the
    agents of inspect_swe need for their installs); another user is still refused."""
    import os
    from pathlib import Path

    IMAGE = os.environ.get("INSPECT_APPTAINER_TEST_IMAGE", str(Path(__file__).parent / "alpine.sif"))
    config = ApptainerSandboxConfig(image=IMAGE, workdir="/tmp", root_as_user=True)
    envs = await ApptainerSandboxEnvironment.sample_init("root-as-user", config, {})
    try:
        env = envs["default"]
        result = await env.exec(["id", "-u"], user="root")
        assert result.success and result.stdout.strip() == str(os.geteuid()), result
        with pytest.raises(SandboxUserUnsupportedError):
            await env.exec(["id"], user="nobody")
        await env.write_file("/tmp/root-as-user", "x", user="root")
        assert await env.read_file("/tmp/root-as-user", user="root") == "x"
        with pytest.raises(SandboxUserUnsupportedError):
            await env.read_file("/tmp/root-as-user", user="nobody")
    finally:
        await ApptainerSandboxEnvironment.sample_cleanup("root-as-user", config, envs, False)


async def test_writable_home() -> None:
    """With `writable_home`, the home keeps its path but lives in the sample's host scratch
    directory, so it holds more than the 64 MiB in-memory home of `--containall`, and it is
    discarded with the sample."""
    import os
    from pathlib import Path

    IMAGE = os.environ.get("INSPECT_APPTAINER_TEST_IMAGE", str(Path(__file__).parent / "alpine.sif"))
    config = ApptainerSandboxConfig(image=IMAGE, workdir="/tmp", writable_home=True)
    envs = await ApptainerSandboxEnvironment.sample_init("writable-home", config, {})
    env = envs["default"].as_type(ApptainerSandboxEnvironment)
    try:
        result = await env.exec(["sh", "-c", 'echo "$HOME"; dd if=/dev/zero of="$HOME/big" bs=1M count=100 2>&1'])
        assert result.success, result
        assert result.stdout.splitlines()[0] == str(Path.home()), result.stdout
        assert (env._scratch / "home" / "big").stat().st_size == 100 * 2**20
    finally:
        await ApptainerSandboxEnvironment.sample_cleanup("writable-home", config, envs, False)
    assert not (env._scratch / "home").exists()


async def test_memory_limit() -> None:
    """With `memory_limit_mb`, a sandbox whose processes pass the cap loses its largest process
    (SIGKILL, exit status 137), while a sandbox beside it within its cap is not touched."""
    import asyncio
    import os
    import time
    from pathlib import Path

    IMAGE = os.environ.get("INSPECT_APPTAINER_TEST_IMAGE", str(Path(__file__).parent / "alpine.sif"))
    config = ApptainerSandboxConfig(image=IMAGE, workdir="/tmp", memory_limit_mb=200)
    # a shell variable of the given size: anonymous memory held for 6 s
    hold = 'x=$(head -c {} /dev/zero | tr "\\0" a); sleep 6; echo held ${{#x}}'
    big = await ApptainerSandboxEnvironment.sample_init("memory-big", config, {})
    small = await ApptainerSandboxEnvironment.sample_init("memory-small", config, {})
    try:
        t0 = time.monotonic()
        over, within = await asyncio.gather(
            big["default"].exec(["sh", "-c", hold.format(400 * 2**20)], timeout=60),
            small["default"].exec(["sh", "-c", hold.format(50 * 2**20)], timeout=60),
        )
        assert not over.success and over.returncode in (137, -9), over
        assert within.success and "held 52428800" in within.stdout, within
        assert time.monotonic() - t0 < 30
    finally:
        await ApptainerSandboxEnvironment.sample_cleanup("memory-big", config, big, False)
        await ApptainerSandboxEnvironment.sample_cleanup("memory-small", config, small, False)


async def test_scratch_discarded_between_samples(sandbox_env: SandboxEnvironment) -> None:
    result = await sandbox_env.exec(["sh", "-c", "ls -A /tmp /var/tmp | grep -v ':' | grep -v '^$' | wc -l"])
    assert result.stdout.strip() == "0", f"scratch not fresh: {result.stdout!r}"


async def test_seeded_writable_without_tmpfs_overlay() -> None:
    """Without the writable tmpfs (fuse-overlayfs, which leaks file descriptors) the root is
    read-only, a seeded writable path starts with the image's content and can be written, and
    no FUSE overlay serves the root."""
    import os
    from pathlib import Path

    IMAGE = os.environ.get("INSPECT_APPTAINER_TEST_IMAGE", str(Path(__file__).parent / "alpine.sif"))
    config = ApptainerSandboxConfig(
        image=IMAGE, workdir="/tmp", writable_tmpfs=False, writable=["/tmp", "/var/tmp", "/etc"], seed=["/etc"]
    )
    envs = await ApptainerSandboxEnvironment.sample_init("seed-check", config, {})
    try:
        env = envs["default"]
        release = await env.exec(["cat", "/etc/passwd"])
        assert release.success and release.stdout.strip(), "seeded /etc lacks the image's files"
        written = await env.exec(["sh", "-c", "echo x > /etc/seed-check && cat /etc/seed-check"])
        assert written.success and written.stdout.strip() == "x", "seeded /etc is not writable"
        root = await env.exec(["sh", "-c", "echo x > /seed-check"])
        assert not root.success, "the root should be read-only without the tmpfs overlay"
        mounts = await env.exec(["sh", "-c", "grep -c fuse-overlayfs /proc/mounts || true"])
        assert mounts.stdout.strip() == "0", f"a FUSE overlay is in use: {mounts.stdout}"
    finally:
        await ApptainerSandboxEnvironment.sample_cleanup("seed-check", config, envs, False)
