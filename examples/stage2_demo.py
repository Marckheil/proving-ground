"""Stage 2 check: play the agent by hand and fix a bug through MCP tools."""

import asyncio
import json

from mcp import Client

from pg.sandbox import Sandbox
from pg.tools import make_server

BUGGY = "def biggest(xs):\n    return min(xs)\n"
FIXED = "def biggest(xs):\n    return max(xs)\n"
TESTS = "from calc import biggest\n\ndef test_biggest():\n    assert biggest([1, 3, 2]) == 3\n"

STEPS = [
    ("write_file", {"path": "calc.py", "content": BUGGY}),
    ("write_file", {"path": "test_calc.py", "content": TESTS}),
    ("run_tests", {}),
    ("read_file", {"path": "clac.py"}),  # typo in the file name
    ("run_command", {"command": "ls", "timeout": 5}),  # wrong argument name
    ("write_file", {"path": "calc.py", "content": FIXED}),
    ("run_tests", {}),
    ("submit", {"summary": "Used max instead of min."}),
    ("run_command", {"command": "ls"}),  # too late
]


async def main():
    with Sandbox() as box:
        async with Client(make_server(box)) as client:
            tools = (await client.list_tools()).tools
            print("tools:", ", ".join(tool.name for tool in tools), "\n")
            for name, arguments in STEPS:
                result = await client.call_tool(name, arguments)
                status = "ERROR" if result.is_error else "ok"
                print(f"{status:5} {name:12} {json.dumps(result.structured_content)[:150]}")


asyncio.run(main())
