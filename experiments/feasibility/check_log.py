"""Check a trace log written by a gateway that signs.

    python -m experiments.feasibility.check_log TRACE_LOG PUBLIC_KEY

For every line: the link holds the hash of the line before it (the first line,
the starting value); the seal is the gateway's signature of the line with its
link; the signature of the request matches its fields. A changed, removed,
inserted or reordered line is reported at the first line where the chain breaks.
"""
import json
import sys
from pathlib import Path

from shared.signing import GENESIS, line_hash, public_key, seal_valid, signature_valid
from shared.trace_schema import ExecutionTrace


def check(lines: list[str], key) -> list[str]:
    problems, previous = [], GENESIS
    for number, line in enumerate(lines, 1):
        trace = ExecutionTrace(**json.loads(line))
        if trace.prev_hash != previous:
            problems.append(f"line {number}: link does not match the line before")
        if not seal_valid(trace, key):
            problems.append(f"line {number}: seal invalid")
        if not signature_valid(trace, key):
            problems.append(f"line {number}: request signature invalid")
        previous = line_hash(line)
    return problems


def main() -> None:
    lines = Path(sys.argv[1]).read_text(encoding="utf-8").splitlines()
    problems = check(lines, public_key(sys.argv[2]))
    print(json.dumps({"lines": len(lines), "intact": not problems, "problems": problems[:20]}, indent=1))
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
