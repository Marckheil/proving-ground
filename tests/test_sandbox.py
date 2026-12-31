"""These tests attack the sandbox. They need Docker and the built image."""

import time

import docker
import pytest

from pg.sandbox import Limits, Sandbox, SandboxError


@pytest.fixture
def box():
    with Sandbox() as sandbox:
        yield sandbox


# --- basic behaviour ---


def test_runs_a_command_and_separates_streams(box):
    result = box.run("echo out; echo err >&2; exit 3")
    assert (result.stdout, result.stderr, result.exit_code) == ("out\n", "err\n", 3)
    assert not result.ok and not result.timed_out and not result.oom_killed


def test_files_persist_between_commands(box):
    box.run("echo hello > note.txt")
    assert box.run("cat note.txt").stdout == "hello\n"


def test_can_compile_and_run_c(box):
    box.run("echo 'int puts(const char*); int main(){puts(\"hi\");}' > a.c")
    assert box.run("gcc a.c -o a && ./a").stdout == "hi\n"


def test_exit_code_is_right_when_command_closes_its_output(box):
    assert box.run("exec >&- 2>&-; sleep 1; exit 7").exit_code == 7


# --- time ---


def test_timeout_kills_the_command(box):
    result = box.run("sleep 60", timeout=1)
    assert result.timed_out and not result.ok
    assert result.seconds < 4
    assert box.run("echo alive").stdout == "alive\n"


def test_timeout_kills_detached_children(box):
    script = "setsid sh -c 'sleep 3; touch survived' >/dev/null 2>&1 & sleep 60"
    assert box.run(script, timeout=1).timed_out
    time.sleep(3)
    assert box.run("ls").stdout == ""


def test_detached_child_holding_the_pipe_cannot_hang_us(box):
    result = box.run("setsid sleep 60 &", timeout=1)
    assert result.exit_code == 0 and not result.timed_out
    assert result.seconds < 10


def test_a_program_that_exits_124_is_not_called_a_timeout(box):
    assert not box.run("exit 124").timed_out


# --- memory, processes, disk, output ---


def test_memory_hog_is_reported_as_oom():
    with Sandbox(Limits(memory_mb=64)) as box:
        result = box.run("python3 -c 'x = bytearray(500_000_000)'")
        assert result.oom_killed and not result.timed_out and not result.ok
        after = box.run("echo alive")
        assert after.stdout == "alive\n" and not after.oom_killed


def test_process_count_is_capped():
    with Sandbox(Limits(pids=20)) as box:
        result = box.run("for i in $(seq 40); do sleep 1 & done; wait")
        assert "Cannot fork" in result.stderr


def test_fork_bomb_is_contained(box):
    result = box.run("bomb() { bomb | bomb & }; bomb", timeout=2)
    assert result.seconds < 15
    box.run("true", timeout=2)
    assert box.run("echo alive").stdout == "alive\n"


def test_workspace_size_is_capped():
    with Sandbox(Limits(workspace_mb=8)) as box:
        result = box.run("head -c 50000000 /dev/zero > big")
        assert "No space left" in result.stderr


def test_output_flood_is_truncated():
    with Sandbox(Limits(max_output_bytes=1000)) as box:
        result = box.run("head -c 5000000 /dev/zero | tr '\\0' x")
        assert result.truncated and len(result.stdout) == 1000


def test_cpu_is_capped():
    # Four busy loops for two seconds would use ~8 CPU-seconds uncapped.
    with Sandbox(Limits(cpus=0.5)) as box:
        box.run("for i in 1 2 3 4; do (while :; do :; done) & done; wait", timeout=2)
        stat = box.run("head -1 /sys/fs/cgroup/cpu.stat").stdout
        assert int(stat.split()[1]) / 1e6 < 2.5


# --- isolation ---


def test_no_network(box):
    result = box.run(
        "python3 -c \"import socket; socket.create_connection(('1.1.1.1', 53), 2)\""
    )
    assert "Network is unreachable" in result.stderr
    assert "eth0" not in box.run("ls /sys/class/net").stdout


def test_agent_is_unprivileged(box):
    assert box.run("id -u").stdout.strip() == "1000"
    status = box.run("cat /proc/self/status").stdout
    assert "CapEff:\t0000000000000000" in status
    assert "CapBnd:\t0000000000000000" in status
    assert "NoNewPrivs:\t1" in status


def test_system_files_are_read_only(box):
    assert not box.run("touch /usr/local/x").ok
    root_try = docker.from_env().containers.get(box.container_id).exec_run("touch /x")
    assert b"Read-only file system" in root_try.output


def test_docker_socket_is_not_visible(box):
    assert not box.run("ls /var/run/docker.sock").ok


def test_agent_cannot_kill_its_own_sandbox(box):
    box.run("echo kept > note.txt")
    box.run("kill -KILL -1; kill -KILL 1", timeout=5)
    assert box.run("cat note.txt").stdout == "kept\n"


def test_sandboxes_do_not_share_files(box):
    box.run("echo secret > /tmp/s; echo secret > s")
    with Sandbox() as other:
        assert not other.run("ls s").ok and not other.run("ls /tmp/s").ok


# --- lifecycle ---


def test_container_is_removed_even_after_an_exception():
    with pytest.raises(RuntimeError):
        with Sandbox() as box:
            container_id = box.container_id
            raise RuntimeError
    with pytest.raises(docker.errors.NotFound):
        docker.from_env().containers.get(container_id)


def test_run_before_start_is_an_error():
    with pytest.raises(SandboxError):
        Sandbox().run("true")


def test_missing_image_is_a_sandbox_error():
    with pytest.raises(SandboxError):
        Sandbox(image="proving-ground:does-not-exist").start()
