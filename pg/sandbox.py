"""Disposable Docker containers with hard resource limits.

One Sandbox is one container, used for one agent run and then destroyed.

    with Sandbox() as box:
        result = box.run("python3 main.py", timeout=10)
"""

import threading
import time
import uuid
from dataclasses import dataclass

import docker
from docker.errors import DockerException, NotFound
from requests import RequestException

IMAGE = "proving-ground:latest"
WORKDIR = "/workspace"
AGENT_USER = "1000:1000"
LABEL = "proving-ground"  # marks our containers so cleanup never touches others

KILLED_EXIT = 137  # 128 + SIGKILL


class SandboxError(Exception):
    """The sandbox itself failed, as opposed to a command inside it."""


@dataclass(frozen=True)
class Limits:
    cpus: float = 1.0
    memory_mb: int = 512
    pids: int = 128
    workspace_mb: int = 64
    max_output_bytes: int = 64_000  # per stream, per command


@dataclass(frozen=True)
class CommandResult:
    exit_code: int
    stdout: str
    stderr: str
    seconds: float
    timed_out: bool = False
    oom_killed: bool = False
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and not self.oom_killed


class Sandbox:
    def __init__(self, limits: Limits = Limits(), image: str = IMAGE):
        self.limits = limits
        self.image = image
        self._client = docker.from_env()
        self._container = None

    def __enter__(self) -> "Sandbox":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.destroy()

    @property
    def container_id(self) -> str:
        return self._require_container().id

    def start(self) -> None:
        if self._container is not None:
            raise SandboxError("sandbox already started")
        limits = self.limits
        try:
            self._container = self._client.containers.run(
                self.image,
                ["sleep", "infinity"],
                name=f"pg-{uuid.uuid4().hex[:12]}",
                labels={LABEL: "1"},
                detach=True,
                init=True,  # a real PID 1, so killed processes are reaped
                # Isolation
                network_mode="none",
                # Only the idle `sleep` is root, and it has no capabilities.
                # Commands run as AGENT_USER, so they cannot kill it.
                user="0:0",
                cap_drop=["ALL"],
                security_opt=["no-new-privileges"],
                read_only=True,
                tmpfs={
                    WORKDIR: f"rw,exec,size={limits.workspace_mb}m,uid=1000,gid=1000",
                    "/tmp": f"rw,exec,size={limits.workspace_mb}m,mode=1777",
                },
                # Resources
                nano_cpus=int(limits.cpus * 1e9),
                mem_limit=f"{limits.memory_mb}m",
                memswap_limit=f"{limits.memory_mb}m",  # equal to mem_limit: no swap
                pids_limit=limits.pids,
            )
        except (DockerException, RequestException) as e:
            raise SandboxError(f"could not start sandbox: {e}") from e

    def destroy(self) -> None:
        """Remove the container. Safe to call more than once."""
        if self._container is None:
            return
        try:
            self._container.remove(force=True)
        except NotFound:
            pass
        self._container = None

    def run(
        self,
        command: str | list[str],
        timeout: float = 30,
        max_output_bytes: int | None = None,
    ) -> CommandResult:
        """Run a command. Failures inside the command are returned, not raised.

        A string goes through the shell. A list is run as is, so its arguments
        need no quoting.

        Background processes may outlive a command that finishes normally (so an
        agent can start a server), but nothing survives a command that times out.
        """
        try:
            return self._run(command, timeout, max_output_bytes)
        except (DockerException, RequestException) as e:
            raise SandboxError(f"docker failed while running a command: {e}") from e

    def _run(self, command, timeout, max_output_bytes) -> CommandResult:
        container = self._require_container()
        argv = ["sh", "-c", command] if isinstance(command, str) else command
        ooms_before = self._oom_kills()
        api = self._client.api
        exec_id = api.exec_create(
            container.id,
            # `timeout` signals the whole process group, so children die too.
            ["timeout", "--signal=KILL", str(timeout), *argv],
            workdir=WORKDIR,
            user=AGENT_USER,
        )["Id"]

        output = _Output(max_output_bytes or self.limits.max_output_bytes)
        started = time.monotonic()
        reader = threading.Thread(
            target=output.read_from,
            args=(api.exec_start(exec_id, stream=True, demux=True),),
            daemon=True,
        )
        reader.start()
        # Backstop: a command can detach from its process group and hold the
        # output pipe open after `timeout` has finished.
        reader.join(timeout + 2)
        if reader.is_alive():
            self._kill_agent_processes()
            reader.join(5)
        exit_code = self._wait_for_exit(exec_id, started + timeout + 5)
        seconds = time.monotonic() - started

        oom_killed = self._oom_kills() > ooms_before
        timed_out = exit_code == KILLED_EXIT and seconds >= timeout and not oom_killed
        if timed_out:
            self._kill_agent_processes()  # including any that detached
        return CommandResult(
            exit_code=exit_code,
            stdout=output.text(0),
            stderr=output.text(1),
            seconds=seconds,
            timed_out=timed_out,
            oom_killed=oom_killed,
            truncated=output.truncated,
        )

    def _require_container(self):
        if self._container is None:
            raise SandboxError("sandbox is not running")
        return self._container

    def _oom_kills(self) -> int:
        """How many processes the kernel has OOM-killed in this container."""
        _, out = self._require_container().exec_run(
            ["cat", "/sys/fs/cgroup/memory.events"]
        )
        for line in out.decode().splitlines():
            name, _, value = line.partition(" ")
            if name == "oom_kill":
                return int(value)
        raise SandboxError(f"cannot read OOM counter: {out.decode()[:200]}")

    def _wait_for_exit(self, exec_id: str, deadline: float) -> int:
        """Docker may close the output stream before it records the exit code."""
        while True:
            state = self._client.api.exec_inspect(exec_id)
            if state["ExitCode"] is not None:
                return state["ExitCode"]
            if time.monotonic() > deadline:
                self._kill_agent_processes()
                return KILLED_EXIT
            time.sleep(0.02)

    def _kill_agent_processes(self) -> None:
        # `kill -1` signals every process the caller is allowed to signal.
        # Run as the agent user, that is everything except root's `sleep`.
        self._require_container().exec_run(
            ["sh", "-c", "kill -KILL -1"], user=AGENT_USER
        )


class _Output:
    """Collects stdout and stderr, keeping only the first `limit` bytes of each."""

    def __init__(self, limit: int):
        self.limit = limit
        self.truncated = False
        self._streams = (bytearray(), bytearray())

    def read_from(self, chunks) -> None:
        for pair in chunks:
            for buffer, chunk in zip(self._streams, pair):
                if not chunk:
                    continue
                room = self.limit - len(buffer)
                buffer += chunk[:room]
                if len(chunk) > room:
                    self.truncated = True

    def text(self, index: int) -> str:
        return bytes(self._streams[index]).decode("utf-8", errors="replace")


def cleanup_stale() -> int:
    """Remove containers left behind by a crashed harness. Returns the count."""
    stale = docker.from_env().containers.list(all=True, filters={"label": LABEL})
    for container in stale:
        container.remove(force=True)
    return len(stale)
