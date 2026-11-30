"""Configuration of the Apptainer sandbox.

The task's ``sandbox`` is ``("apptainer", CONFIG)`` where CONFIG is a path to a
``.sif`` image, a path to a YAML/JSON file with the fields below, or an
``ApptainerSandboxConfig``.
"""

import json
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field


class ApptainerSandboxConfig(BaseModel, frozen=True):
    image: str
    """Image to run: a ``.sif`` path, or any image URI Apptainer accepts."""

    network: Literal["none", "host"] = "none"
    """``none`` starts the instance in an empty network namespace (``--net
    --network none``, the only network an unprivileged user may request);
    ``host`` shares the host network."""

    writable: list[str] = Field(default_factory=lambda: ["/tmp", "/var/tmp"])
    """Container paths that get a fresh, per-sample host scratch directory bound
    over them.  Everything written there is discarded with the sample.  The
    Inspect sandbox tools are installed under ``/var/tmp``."""

    writable_tmpfs: bool = True
    """Make the rest of the image writable through a small in-memory overlay
    (``--writable-tmpfs``; its size is set by the site, 64 MiB by default).
    Avoid it for long-running sandboxes that read many files: a rootless
    Apptainer provides this overlay with ``fuse-overlayfs``, which keeps one
    file descriptor per file ever looked up and, at the process's limit, makes
    every ``open()`` in the sandbox fail with "Too many open files" (a Lean
    sandbox on a cluster with a 131,072 limit got there after about 3,000
    commands).  Without it the root stays read-only (kernel overlay) and only
    the ``writable`` paths can be written; see ``seed``."""

    seed: list[str] = Field(default_factory=list)
    """Paths of ``writable`` whose scratch directory is first filled with the
    image's content at that path (``cp -a`` in a throwaway container), so the
    sandbox starts with what the image ships there and can write into it:
    the way to make a populated directory of the read-only image writable
    without ``writable_tmpfs``, e.g. a Lean project's build directory."""

    writable_home: bool = False
    """Give the home directory a fresh, per-sample host scratch directory
    (``--home``), discarded with the sample like the ``writable`` paths, instead
    of the in-memory one ``--containall`` provides (64 MiB by default, set by the
    site): for agents that keep their state or caches there, e.g. Claude Code's
    conversation record and a ``pip`` cache.  The home keeps its path."""

    memory_limit_mb: int | None = None
    """Cap the sandbox's memory at this many MB: once a second the anonymous resident memory
    of its processes (all in the instance's PID namespace) is added up, and when it passes the
    cap the largest process is killed with SIGKILL (``_memory.py``).  For sandboxes that share
    one batch job's memory, so that none can use up the others'; enforced in user space,
    because rootless Apptainer can set a cgroup limit only where the cluster delegates
    cgroups.  None: no cap."""

    binds: list[str] = Field(default_factory=list)
    """Extra ``--bind`` specifications (``src:dst[:ro]``), e.g. read-only data."""

    env: dict[str, str] = Field(default_factory=dict)
    """Environment variables set for every command.  The host environment is
    never passed in (``--cleanenv``); the image's own environment still applies."""

    workdir: str = "/"
    """Working directory for commands and for relative file paths."""

    timeout_command: str = "/usr/bin/timeout"
    """Not used any more: a command with a timeout runs under a shell watchdog
    (``EXEC_WRAPPER`` in ``_sandbox.py``) that ends every process it started; an
    in-container ``timeout`` missed processes in a new process group."""

    fakeroot: bool = False
    """Start the instance with ``--fakeroot`` (appear as root inside)."""

    root_as_user: bool = False
    """Run a command requested as ``root`` as the invoking user instead of
    refusing it.  For agents that install their own files as ``root`` into
    the writable paths (e.g. the agents of ``inspect_swe``, which ``mkdir`` and
    ``chmod`` under ``/var/tmp``): there the invoking user may do the same.  A
    command that really needs root then fails like any failing command.  Other
    users are still refused."""

    apptainer: str | None = None
    """Path or name of the Apptainer binary; by default ``apptainer`` is used,
    then ``singularity``."""

    start_args: list[str] = Field(default_factory=list)
    """Extra arguments for ``instance start``."""

    exec_args: list[str] = Field(default_factory=list)
    """Extra arguments for every ``exec``."""

    start_timeout: int = 600
    """Seconds allowed for ``instance start`` (large images mount slowly)."""

    services: dict[str, dict[str, Any]] = Field(default_factory=dict)
    """Additional named instances per sample, e.g. ``{"verifier": {"network":
    "none"}}``: each gets this config with the given fields overridden and is
    reachable as ``sandbox("verifier")``."""

    def __hash__(self) -> int:
        # Inspect hashes sandbox configs to group samples; list and dict fields
        # make pydantic's default hash fail.
        return hash(self.model_dump_json())


def resolve_config(config: BaseModel | str | None) -> ApptainerSandboxConfig:
    if config is None:
        raise ValueError(
            "the apptainer sandbox needs a config: sandbox=('apptainer', 'image.sif') "
            "or a path to an apptainer.yaml"
        )
    if isinstance(config, ApptainerSandboxConfig):
        return config
    if isinstance(config, BaseModel):
        return ApptainerSandboxConfig(**config.model_dump())
    path = Path(config)
    if path.suffix in (".yaml", ".yml", ".json"):
        text = path.read_text(encoding="utf-8")
        data = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
        if not isinstance(data, dict):
            raise ValueError(f"{path}: expected a mapping of apptainer sandbox options")
        image = data.get("image")
        if isinstance(image, str) and "://" not in image and not Path(image).is_absolute():
            data["image"] = str((path.parent / image).resolve())
        return ApptainerSandboxConfig(**data)
    return ApptainerSandboxConfig(image=str(path))
