#!/usr/bin/env python3
"""Stand-in for the `hermes` binary, driven by a JSON script.

watch_state.py invokes the Hermes CLI as a subprocess (never a shell), with
the binary path taken from the WATCH_STATE_HERMES_CLI environment variable.
Tests point that variable at this file and describe the canned responses in a
JSON file named by HERMES_STUB_SCRIPT:

    [
      {"args_contains": "cron list", "stdout_file": "<abs path>", "exit": 0},
      {"args_contains": "cron runs", "stdout": "inline text", "exit": 0}
    ]

The first entry whose "args_contains" is a substring of the joined argv wins;
its "stdout_file" (or inline "stdout") is written to stdout and its "exit"
code is returned. An unmatched invocation exits 127 with a message on stderr,
the way a real binary reports an unknown subcommand -- so a test that forgets
to script a call fails loudly instead of silently returning nothing.

When HERMES_STUB_LOG names a file, every invocation appends its joined argv to
it. That is how a test proves a NEGATIVE: that the helper never asked the CLI
to remove a job, and never shelled out at all when it had no job id.

Python stdlib only, no imports from the project.
"""

import json
import os
import sys


def _load_script(path):
    with open(path, "r", encoding="utf-8") as handle:
        steps = json.load(handle)
    return steps if isinstance(steps, list) else []


def main(argv):
    script_path = os.environ.get("HERMES_STUB_SCRIPT")
    if not script_path:
        sys.stderr.write("hermes_stub: HERMES_STUB_SCRIPT is not set\n")
        return 127

    joined = " ".join(argv)
    log_path = os.environ.get("HERMES_STUB_LOG")
    if log_path:
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(joined + "\n")

    for step in _load_script(script_path):
        if step.get("args_contains", "") not in joined:
            continue
        stdout_file = step.get("stdout_file")
        if stdout_file:
            with open(stdout_file, "r", encoding="utf-8") as handle:
                sys.stdout.write(handle.read())
        elif step.get("stdout"):
            sys.stdout.write(step["stdout"])
        if step.get("stderr"):
            sys.stderr.write(step["stderr"])
        return int(step.get("exit", 0))

    sys.stderr.write(f"hermes_stub: no scripted response for: {joined}\n")
    return 127


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
