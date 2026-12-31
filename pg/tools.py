"""MCP tool server: the only way an agent can touch its sandbox.

One server wraps one sandbox. Run it over stdio for any MCP client with
`python -m pg.tools`, or connect to `make_server(box)` in the same process.
"""

import base64
import json
import re
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Annotated

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent
from pydantic import Field, ValidationError

from pg.sandbox import Sandbox, SandboxError

ALL_TOOLS = ("read_file", "write_file", "run_command", "run_tests", "compile", "submit")

MAX_TEXT = 10_000  # characters of command output shown to the model
MAX_MESSAGE = 1_500  # characters per test failure
MAX_ITEMS = 20  # test failures or compiler diagnostics shown
MAX_WRITE = 1_000_000  # bytes; Linux limits the size of a command line

Path = Annotated[str, Field(min_length=1, description="Relative to /workspace")]
Timeout = Annotated[int, Field(ge=1, le=120, description="Seconds before it is killed")]


class ToolFailure(ToolError):
    """A tool could not do its job. The type is for code, the message is for the model."""

    def __init__(self, type: str, message: str):
        super().__init__(message)
        self.type = type
        self.message = message


# --- results ---


@dataclass
class FileContent:
    content: str
    start_line: int
    total_lines: int
    truncated: bool


@dataclass
class Written:
    path: str
    bytes_written: int


@dataclass
class CommandOutput:
    exit_code: int
    stdout: str
    stderr: str
    seconds: float
    timed_out: bool
    out_of_memory: bool


@dataclass
class TestFailure:
    test: str
    message: str


@dataclass
class TestReport:
    all_passed: bool
    passed: int
    failed: int
    skipped: int
    failures: list[TestFailure]
    timed_out: bool = False
    out_of_memory: bool = False
    output: str = ""  # raw output, only when there is no usable report


@dataclass
class Diagnostic:
    file: str
    line: int
    severity: str
    message: str


@dataclass
class CompileReport:
    success: bool
    output_path: str | None
    diagnostics: list[Diagnostic]
    output: str = ""  # raw output, only when it failed without diagnostics (linker)


@dataclass
class Submission:
    accepted: bool
    message: str


# --- server ---


class ToolServer(MCPServer):
    """An MCPServer that runs one call at a time and gives every error a type."""

    def __init__(self):
        super().__init__("proving-ground")
        self.submission: str | None = None  # the agent's summary, once submitted
        self._lock = anyio.Lock()

    async def call_tool(self, name, arguments, context=None):
        async with self._lock:
            try:
                if self.submission is not None:
                    raise ToolFailure("already_submitted", "The task is already submitted.")
                await self._check_call(name, arguments)
                return await super().call_tool(name, arguments, context)
            except ToolError as error:
                return _error_result(error)

    async def _check_call(self, name: str, arguments: dict) -> None:
        """Catch two mistakes: unknown tools, and unknown arguments (the SDK ignores those)."""
        schemas = {tool.name: tool.input_schema for tool in await self.list_tools()}
        if name not in schemas:
            raise ToolFailure(
                "unknown_tool", f"No tool named {name!r}. Available: {', '.join(schemas)}."
            )
        allowed = schemas[name].get("properties", {})
        unknown = [argument for argument in arguments if argument not in allowed]
        if unknown:
            raise ToolFailure(
                "invalid_arguments",
                f"Unknown argument(s): {', '.join(unknown)}. Allowed: {', '.join(allowed)}.",
            )


def _error_result(error: ToolError) -> CallToolResult:
    # The SDK wraps whatever a tool raised, keeping the original as __cause__.
    cause = error if isinstance(error, ToolFailure) else error.__cause__
    if isinstance(cause, ToolFailure):
        type, message = cause.type, cause.message
    elif isinstance(cause, ValidationError):
        type = "invalid_arguments"
        message = "; ".join(
            f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in cause.errors()
        )
    elif isinstance(cause, SandboxError):
        type, message = "environment_error", "The sandbox failed. This is not your fault."
    else:
        type, message = "internal_error", "The tool crashed. This is not your fault."
    body = {"error_type": type, "message": message}
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(body))],
        structured_content=body,
        is_error=True,
    )


def make_server(box: Sandbox, tools: tuple[str, ...] = ALL_TOOLS) -> ToolServer:
    """Build a server for one sandbox, exposing only the named tools."""
    server = ToolServer()

    def read_file(
        path: Path,
        start_line: Annotated[int, Field(ge=1)] = 1,
        max_lines: Annotated[int, Field(ge=1, le=2000)] = 500,
    ) -> FileContent:
        """Read a text file. For long files, page through with start_line."""
        script = f"""
            {_CHECK_FILE}
            sed -n '$=' -- "$1" >&2
            sed -n "$2,$3p" -- "$1"
        """
        last_line = start_line + max_lines - 1
        result = box.run(["sh", "-c", script, "sh", path, str(start_line), str(last_line)])
        _raise_for_file_error(path, result)
        if "\0" in result.stdout or "\ufffd" in result.stdout:
            raise ToolFailure("not_text", f"{path} is not a UTF-8 text file.")
        total_lines = int(result.stderr.strip() or 0)
        return FileContent(
            content=result.stdout,
            start_line=start_line,
            total_lines=total_lines,
            truncated=result.truncated or last_line < total_lines,
        )

    def write_file(path: Path, content: str) -> Written:
        """Create or replace a whole file. Parent folders are created for you."""
        data = content.encode()
        if len(data) > MAX_WRITE:
            raise ToolFailure("too_large", f"Files are limited to {MAX_WRITE} bytes.")
        # Sent as base64 arguments, because /workspace is a tmpfs, which Docker's
        # file-copy API cannot write to. One argument may hold at most 128 KB.
        encoded = base64.b64encode(data).decode()
        chunks = [encoded[i : i + 96_000] for i in range(0, len(encoded), 96_000)]
        script = """
            path=$1; shift
            [ -d "$path" ] && exit 41
            mkdir -p -- "$(dirname -- "$path")" || exit 43
            printf %s "$@" | base64 -d > "$path" || exit 43
        """
        result = box.run(["sh", "-c", script, "sh", path, *chunks])
        _raise_for_file_error(path, result)
        return Written(path=path, bytes_written=len(data))

    def run_command(
        command: Annotated[str, Field(min_length=1)], timeout_seconds: Timeout = 30
    ) -> CommandOutput:
        """Run a shell command in /workspace. There is no network access.

        A non-zero exit code is a normal result, not a tool error.
        """
        result = box.run(command, timeout_seconds)
        return CommandOutput(
            exit_code=result.exit_code,
            stdout=clip(result.stdout, MAX_TEXT),
            stderr=clip(result.stderr, MAX_TEXT),
            seconds=round(result.seconds, 2),
            timed_out=result.timed_out,
            out_of_memory=result.oom_killed,
        )

    def run_tests(path: Path = ".", timeout_seconds: Timeout = 60) -> TestReport:
        """Run pytest on a file or folder and get counts plus each failure's message."""
        if not box.run(["test", "-e", path]).ok:
            raise ToolFailure("file_not_found", f"{path} does not exist.")
        report_path = f"/tmp/report-{uuid.uuid4().hex}.xml"
        run = box.run(
            ["python3", "-m", "pytest", "-q", "-p", "no:cacheprovider",
             f"--junitxml={report_path}", "--", path],
            timeout_seconds,
        )
        if run.exit_code == 5:
            raise ToolFailure("no_tests_found", f"pytest found no tests in {path}.")
        xml = box.run(["cat", report_path], max_output_bytes=5_000_000).stdout
        return _parse_tests(xml, run)

    def compile(
        sources: Annotated[list[str], Field(min_length=1, description="C source files")],
        output: Path = "a.out",
    ) -> CompileReport:
        """Compile C files with gcc (C17, warnings on) into one executable."""
        for source in sources:
            if not box.run(["test", "-e", source]).ok:
                raise ToolFailure("file_not_found", f"{source} does not exist.")
        run = box.run(
            ["gcc", "-std=c17", "-Wall", "-Wextra", "-g", "-o", output, *sources, "-lm"]
        )
        diagnostics = [
            Diagnostic(m["file"], int(m["line"]), m["severity"], m["message"])
            for m in _GCC_LINE.finditer(run.stderr)
        ]
        # Errors first, so the cap never hides one behind warnings.
        diagnostics.sort(key=lambda d: "error" not in d.severity)
        explained = any("error" in d.severity for d in diagnostics)
        return CompileReport(
            success=run.ok,
            output_path=output if run.ok else None,
            diagnostics=diagnostics[:MAX_ITEMS],
            output="" if run.ok or explained else clip(run.stderr, MAX_TEXT),
        )

    def submit(summary: Annotated[str, Field(min_length=1)]) -> Submission:
        """Hand in your work as final. Summarise what you did. Ends the task."""
        server.submission = summary
        return Submission(accepted=True, message="Submitted. The task is over.")

    available = (read_file, write_file, run_command, run_tests, compile, submit)
    functions = {function.__name__: function for function in available}
    for name in tools:
        server.add_tool(functions[name])
    return server


# --- helpers ---

# Exit codes our scripts use to report file problems.
_FILE_ERRORS = {
    40: ("file_not_found", "{} does not exist."),
    41: ("is_a_directory", "{} is a directory. Use run_command with ls to list it."),
    42: ("not_text", "{} is not a regular file."),
    43: ("cannot_write", "Could not write {}: {}"),
    44: ("cannot_read", "No permission to read {}."),
}
_CHECK_FILE = """
    [ -e "$1" ] || exit 40
    [ -d "$1" ] && exit 41
    [ -f "$1" ] || exit 42
    [ -r "$1" ] || exit 44
"""
_GCC_LINE = re.compile(
    r"^(?P<file>[^:\n]+):(?P<line>\d+):(?:\d+:)? "
    r"(?P<severity>fatal error|error|warning): (?P<message>.*)$",
    re.MULTILINE,
)


def _raise_for_file_error(path: str, result) -> None:
    if result.exit_code in _FILE_ERRORS:
        type, message = _FILE_ERRORS[result.exit_code]
        raise ToolFailure(type, message.format(path, clip(result.stderr.strip(), 300)))
    if not result.ok:
        raise SandboxError(f"file helper failed: {result}")


def _parse_tests(xml: str, run) -> TestReport:
    try:
        cases = list(ET.fromstring(xml).iter("testcase"))
    except ET.ParseError:  # pytest was killed or crashed before writing a report
        return TestReport(
            all_passed=False, passed=0, failed=0, skipped=0, failures=[],
            timed_out=run.timed_out, out_of_memory=run.oom_killed,
            output=clip(run.stdout + run.stderr, MAX_TEXT),
        )
    failures, skipped = [], 0
    for case in cases:
        problem = case.find("failure")
        if problem is None:
            problem = case.find("error")
        if problem is not None:
            name = "::".join(filter(None, [case.get("classname"), case.get("name")]))
            failures.append(TestFailure(name, clip(problem.text or "", MAX_MESSAGE)))
        elif case.find("skipped") is not None:
            skipped += 1
    return TestReport(
        all_passed=run.ok,
        passed=len(cases) - len(failures) - skipped,
        failed=len(failures),
        skipped=skipped,
        failures=failures[:MAX_ITEMS],
        out_of_memory=run.oom_killed,
    )


def clip(text: str, limit: int) -> str:
    """Shorten text by cutting the middle. Errors tend to be at the start or end."""
    if len(text) <= limit:
        return text
    half = limit // 2
    omitted = len(text) - 2 * half
    return f"{text[:half]}\n[... {omitted} characters omitted ...]\n{text[-half:]}"


if __name__ == "__main__":
    with Sandbox() as sandbox:
        make_server(sandbox).run()
