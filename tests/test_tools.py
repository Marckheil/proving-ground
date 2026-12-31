"""Every test goes through a real MCP client, exactly as an agent would."""

import asyncio
import sys

import pytest
from mcp import Client, StdioServerParameters, stdio_client

from pg.sandbox import Limits, Sandbox
from pg.tools import MAX_TEXT, clip, make_server


class Agent:
    """A tiny synchronous MCP client."""

    def __init__(self, box, **options):
        self.box = box
        self.server = make_server(box, **options)

    def call_many(self, *calls):
        async def go():
            async with Client(self.server) as client:
                return await asyncio.gather(*(client.call_tool(n, a) for n, a in calls))

        return asyncio.run(go())

    def ok(self, tool, **arguments):
        [result] = self.call_many((tool, arguments))
        assert not result.is_error, result.content
        return result.structured_content

    def error(self, tool, **arguments):
        [result] = self.call_many((tool, arguments))
        assert result.is_error, result.structured_content
        assert result.structured_content["message"] in result.content[0].text
        return result.structured_content["error_type"]


@pytest.fixture
def agent():
    with Sandbox() as box:
        yield Agent(box)


# --- files ---


@pytest.mark.parametrize(
    "content",
    ["", "no newline", "a\nb\n", "quotes ' \" $(id) `id` \\n %s\n", "héllo 🎉\n", "x" * 300_000],
    ids=["empty", "no-newline", "lines", "shell-characters", "unicode", "large"],
)
def test_write_stores_exactly_what_was_sent(agent, content):
    agent.ok("write_file", path="dir with space/f.txt", content=content)
    stored = agent.box.run(["cat", "dir with space/f.txt"], max_output_bytes=10**6)
    assert stored.stdout == content


def test_read_pages_through_a_file(agent):
    agent.ok("write_file", path="f", content="1\n2\n3\n4")
    page = agent.ok("read_file", path="f", start_line=2, max_lines=2)
    assert page == {"content": "2\n3\n", "start_line": 2, "total_lines": 4, "truncated": True}
    assert not agent.ok("read_file", path="f", start_line=3)["truncated"]


def test_file_errors_are_typed(agent):
    agent.box.run("printf '\\377\\000' > binary; mkfifo pipe; touch secret; chmod 0 secret")
    assert agent.error("read_file", path="missing") == "file_not_found"
    assert agent.error("read_file", path="/workspace") == "is_a_directory"
    assert agent.error("read_file", path="binary") == "not_text"
    assert agent.error("read_file", path="pipe") == "not_text"
    assert agent.error("read_file", path="secret") == "cannot_read"
    assert agent.error("write_file", path="/usr/x", content="") == "cannot_write"
    assert agent.error("write_file", path="/tmp", content="") == "is_a_directory"
    assert agent.error("write_file", path="f", content="x" * 1_000_001) == "too_large"


# --- commands ---


def test_failing_command_is_a_result_not_an_error(agent):
    result = agent.ok("run_command", command="echo oops >&2; exit 3")
    assert result["exit_code"] == 3 and result["stderr"] == "oops\n"


def test_command_timeout_is_reported(agent):
    assert agent.ok("run_command", command="sleep 30", timeout_seconds=1)["timed_out"]


def test_long_output_is_clipped_in_the_middle(agent):
    out = agent.ok("run_command", command="echo first; seq 9000; echo last")["stdout"]
    assert out.startswith("first") and out.endswith("last\n") and "omitted" in out
    assert len(out) < MAX_TEXT + 100
    assert clip("abc", 3) == "abc"


# --- run_tests ---


def test_run_tests_reports_counts_and_failures(agent):
    agent.ok(
        "write_file",
        path="test_a.py",
        content="import pytest\n"
        "def test_good(): pass\n"
        "def test_bad(): assert 1 + 1 == 3\n"
        "@pytest.mark.skip\ndef test_skipped(): pass\n",
    )
    report = agent.ok("run_tests")
    assert not report["all_passed"]
    assert (report["passed"], report["failed"], report["skipped"]) == (1, 1, 1)
    assert report["failures"][0]["test"] == "test_a::test_bad"
    assert "assert (1 + 1) == 3" in report["failures"][0]["message"]


def test_run_tests_all_passing(agent):
    agent.ok("write_file", path="test_a.py", content="def test_good(): pass\n")
    assert agent.ok("run_tests", path="test_a.py")["all_passed"]


def test_run_tests_never_reports_success_when_tests_could_not_run(agent):
    agent.ok("write_file", path="test_syntax.py", content="def broken(:\n")
    report = agent.ok("run_tests", path="test_syntax.py")
    assert not report["all_passed"] and "SyntaxError" in report["failures"][0]["message"]

    agent.ok("write_file", path="test_exit.py", content="import os\nos._exit(0)\n")
    assert not agent.ok("run_tests", path="test_exit.py")["all_passed"]

    agent.ok("write_file", path="test_hang.py", content="def test_x():\n while True: pass\n")
    report = agent.ok("run_tests", path="test_hang.py", timeout_seconds=2)
    assert report["timed_out"] and not report["all_passed"]


def test_run_tests_errors(agent):
    assert agent.error("run_tests", path="nope") == "file_not_found"
    assert agent.error("run_tests") == "no_tests_found"


# --- compile ---


def test_compile_success_with_warning(agent):
    agent.ok("write_file", path="a.c", content="int main(void) { int unused; return 0; }\n")
    report = agent.ok("compile", sources=["a.c"], output="prog")
    assert report["success"] and report["output_path"] == "prog"
    assert report["diagnostics"][0]["severity"] == "warning"
    assert agent.ok("run_command", command="./prog")["exit_code"] == 0


def test_compile_error_has_a_location(agent):
    agent.ok("write_file", path="a.c", content="int main(void) {\n  return x;\n}\n")
    report = agent.ok("compile", sources=["a.c"])
    first = report["diagnostics"][0]
    assert not report["success"] and report["output_path"] is None
    assert (first["file"], first["line"], first["severity"]) == ("a.c", 2, "error")


def test_linker_error_shows_raw_output(agent):
    agent.ok("write_file", path="a.c", content="int f(void); int main(void) { return f(); }\n")
    report = agent.ok("compile", sources=["a.c"])
    assert not report["success"] and "undefined reference" in report["output"]
    assert agent.error("compile", sources=["nope.c"]) == "file_not_found"


# --- malformed calls ---


def test_malformed_calls_are_typed(agent):
    assert agent.error("read_file") == "invalid_arguments"
    assert agent.error("read_file", path=5) == "invalid_arguments"
    assert agent.error("run_command", command="ls", timeout_seconds=999) == "invalid_arguments"
    assert agent.error("run_command", command="ls", timeout=5) == "invalid_arguments"
    assert agent.error("no_such_tool") == "unknown_tool"


def test_dead_sandbox_is_not_blamed_on_the_agent():
    with Sandbox() as box:
        agent = Agent(box)
        box.destroy()
        assert agent.error("run_command", command="ls") == "environment_error"


def test_container_dying_underneath_us_is_an_environment_error():
    with Sandbox() as box:
        agent = Agent(box)
        box._container.kill()
        assert agent.error("run_command", command="ls") == "environment_error"


# --- server behaviour ---


def test_submit_ends_the_task(agent):
    assert agent.ok("submit", summary="fixed it")["accepted"]
    assert agent.server.submission == "fixed it"
    assert agent.error("run_command", command="ls") == "already_submitted"


def test_parallel_calls_run_one_at_a_time(agent):
    command = "[ -e lock ] && echo overlap; touch lock; sleep 0.3; rm lock"
    results = agent.call_many(*[("run_command", {"command": command})] * 4)
    assert [r.structured_content["stdout"] for r in results] == [""] * 4


def test_only_selected_tools_are_exposed():
    with Sandbox() as box:
        agent = Agent(box, tools=("run_command", "submit"))
        assert agent.error("run_tests") == "unknown_tool"
        assert agent.ok("run_command", command="echo hi")["stdout"] == "hi\n"


def test_works_over_stdio_as_a_separate_process():
    async def go():
        server = StdioServerParameters(command=sys.executable, args=["-m", "pg.tools"])
        async with Client(stdio_client(server)) as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
            result = await client.call_tool("run_command", {"command": "whoami"})
            return names, result.structured_content["stdout"]

    names, user = asyncio.run(go())
    assert len(names) == 6 and user == "agent\n"
