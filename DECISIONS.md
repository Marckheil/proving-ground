# Decision log

Why Proving Ground is built the way it is, written as each stage is built.
Each entry gives the choice, the reason, and what it costs.

## Before stage 1: project-wide

### 0.1 The submit gate and the final grade are separate checks
**Choice:** The agent can run a *self-check* on visible tests, and that is what gates
`submit`. After the run ends, a *final grader* runs hidden tests once. The agent never
sees its result.
**Why:** If one verifier did both jobs, a gated agent could never submit work that the
grader fails. "Confidently wrong" would be about 0% by construction and the self-check
experiment would prove nothing. Repeated submits could also leak the hidden tests.
**Cost:** Every task needs two sets of tests.

### 0.2 The self-check experiment has three configs
**Choice:** No gate, prompt only ("double-check your work"), and enforced gate.
**Why:** With only on and off, we could not tell whether enforcement helps or whether
asking nicely does just as well.
**Cost:** 50% more runs than a two-way comparison.

### 0.3 Repeated trials, with statistics over tasks
**Choice:** Run each task 3 times per config and bootstrap by resampling whole tasks.
**Why:** The Claude API has no seed parameter, so these are repeats and not seeds.
Repeats of one task are correlated. Treating them as independent would make the
confidence intervals too narrow.

### 0.4 Python 3.12 and Streamlit
**Why:** 3.12 was already installed, and nothing needs 3.11. Streamlit keeps the
effort on the evals and not on a frontend.

## Stage 1: sandbox

### 1.1 One fresh container per run
**Why:** Leftover files or processes from one run could change the next run's result.
**Alternative:** Reusing a pool of containers starts faster but needs a perfect reset.
**Limit:** Containers share a kernel, so a kernel exploit could escape. That is
acceptable for a model solving coding tasks. For hostile multi-user code, use gVisor
or microVMs such as Firecracker.

### 1.2 Several independent layers of isolation
**Choice:** No network, unprivileged user, no Linux capabilities, `no-new-privileges`,
read-only system files, and no Docker socket inside.
**Why:** Each layer still holds if another is misconfigured. No network also stops the
agent from downloading solutions and keeps runs repeatable.
**Cost:** Everything a task needs must be installed in the image beforehand.

### 1.3 Limits on CPU, memory, processes, disk and output
**Why:** Each stops a different failure: busy loops, memory leaks, fork bombs, full
disks, and huge output that would fill our memory or the model's context.
**Details:** Swap is disabled, so exceeding memory is a clear kill and not a slowdown.
The workspace is an in-memory filesystem because that gives a size cap on any host.
Its contents count toward the memory limit and disappear with the container.

### 1.4 Timeouts are enforced inside the container, with a backstop outside
**Choice:** Commands run under `timeout --signal=KILL`. After a timeout we also kill
every process the agent owns.
**Why:** Docker cannot cancel a running `exec`: if the client stops waiting, the command
keeps going. `timeout` kills the process group, but a process can leave its group with
`setsid`, so the second kill is needed.
**Why SIGKILL:** A program can ignore SIGTERM.

### 1.5 The idle process is root, but the agent is not
**Choice:** The container stays up through `sleep` running as root with no capabilities.
Agent commands run as uid 1000.
**Why:** In the first draft both used the same user, so an agent running `kill -1` would
have destroyed its own sandbox and files. It also makes "kill all agent processes" safe.

### 1.6 Command failures are results; sandbox failures are exceptions
**Choice:** Non-zero exits, timeouts and OOMs come back in `CommandResult`. Only a broken
sandbox raises `SandboxError`.
**Why:** A failing command is normal, and the agent should see it and react. A broken
sandbox is our fault and must not count as the agent failing a task.

### 1.7 OOM is read from the kernel, not guessed from the exit code
**Choice:** Compare the cgroup `oom_kill` counter before and after each command.
**Why:** Exit code 137 only means SIGKILL, which could be a timeout, an OOM, or the
program killing itself. Docker's own `OOMKilled` flag describes the container, not one
command.
**Cost:** Two small extra `exec` calls per command.

### 1.8 The tests were tested
**Choice:** We removed each protection in turn and checked that a test failed.
**Result:** 10 of 11 removals were caught. The miss is the loop that waits for Docker to
record an exit code: we could not reproduce that race, so the loop is only defensive.

## Stage 2: MCP tool server

### 2.1 MCP instead of plain Python functions
**Choice:** Tools live behind an MCP server, one server per sandbox.
**Why:** The tools are independent of the agent. The harness connects in-process, and any
MCP client can use the same server over stdio (`python -m pg.tools`). Kernel Agent can
reuse it unchanged.
**Cost:** An extra layer and a dependency. We use SDK version 2, whose API differs from
most examples online (`FastMCP` is now `MCPServer`).

### 2.2 A few specific tools plus one general one
**Choice:** `read_file`, `write_file`, `run_tests`, `compile` and `submit`, with
`run_command` for everything else.
**Why:** Specific tools give structured results and are hard to misuse. `run_command`
means the agent is never stuck because we failed to foresee a need.
**Note:** Tools can be switched off per config, which experiment 2 needs.

### 2.3 Every error has a type
**Choice:** Errors return `error_type` and a message saying what to do next.
**Why:** The message helps the model correct itself. The type lets our code count
failures by category without parsing English. `environment_error` and `internal_error`
mean the fault is ours, so those runs must not count against the agent.

### 2.4 A failing command or test is a result, not an error
**Why:** "The tests failed" means the tool worked. If that counted as a tool error, the
"tool misuse" numbers would be meaningless.

### 2.5 Unknown arguments are rejected
**Choice:** We check argument names ourselves.
**Why:** The SDK silently ignores names it does not know. An agent sending `timeout=5`
instead of `timeout_seconds=5` would believe it had worked.

### 2.6 One call at a time
**Choice:** A lock around every tool call.
**Why:** Models can request several tools at once, and the SDK really runs them in
parallel. Two edits could race, and an OOM could be blamed on the wrong command, since
detection compares a counter before and after (1.7).
**Cost:** Parallel calls are no faster.

### 2.7 Output is cut in the middle
**Choice:** Show at most 10,000 characters of each output stream, keeping both ends.
**Why:** Output costs tokens and is sent again on every later turn. Errors are usually at
the start or the end.
**Limit:** The sandbox keeps only the first 64 KB of a stream, so the real end of a very
long output is lost before this step.

### 2.8 Test results come from pytest's XML report
**Why:** It is stable and machine-readable, unlike the terminal text. If there is no
report (crash, timeout, `os._exit`), `all_passed` is always false. Missing evidence is
never treated as success.
**Limit:** The agent controls the sandbox and could fake a report. That is acceptable for
a self-check, and it is why the final grader must not trust anything in this container.

### 2.9 Paths are not restricted to the workspace
**Why:** The container is the security boundary. The agent has a shell, so checking paths
in `read_file` would look like security without adding any.

### 2.10 Files are written through command arguments
**Choice:** Content is sent as base64 in arguments of 96 KB.
**Why:** The workspace is a tmpfs, which Docker's copy API cannot write to. Base64 avoids
all quoting problems, and Linux caps one argument at 128 KB.
**Cost:** Files are limited to 1 MB, which is plenty for these tasks.

### 2.11 Bugs the tests found
- `compile` passed `--` to gcc, which gcc rejects, so it never worked at first.
- A container dying mid-run was labelled `internal_error`. Docker's exceptions are now
  converted to `SandboxError` in one place and reported as `environment_error`.

### 2.12 `submit` is not gated yet
It records the summary and blocks further calls. The gate arrives in stage 4.
