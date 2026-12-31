"""Stage 1 check: watch the sandbox contain bad behaviour."""

from pg.sandbox import Limits, Sandbox

CASES = [
    ("normal command", "echo hello from $(whoami)", 10),
    ("infinite loop", "while :; do :; done", 2),
    ("memory hog", "python3 -c 'x = bytearray(2_000_000_000)'", 10),
    ("network access", "python3 -c \"import socket; socket.create_connection(('1.1.1.1', 53), 2)\"", 10),
    ("kill own sandbox", "kill -KILL -1", 5),
    ("still alive?", "echo yes", 10),
]

with Sandbox(Limits(memory_mb=256)) as box:
    for name, command, timeout in CASES:
        r = box.run(command, timeout)
        last_line = (r.stdout or r.stderr).strip().splitlines()[-1:] or [""]
        print(
            f"{name:18} exit={r.exit_code:<4} {r.seconds:4.1f}s "
            f"timed_out={r.timed_out!s:5} oom={r.oom_killed!s:5} {last_line[0][:60]}"
        )
