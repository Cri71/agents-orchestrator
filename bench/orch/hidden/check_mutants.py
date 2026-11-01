"""Hidden check for orch-tests-parse-spec (test writing). Copied into the result tree only
for grading. Plants each bug below in src/orch/profiles.py and runs the repository's
tests: every bug must make them fail, and they must pass on the real code. The start
commit's own tests catch none of these bugs (checked with `orch bench verify`)."""
import os
import subprocess
import sys
from pathlib import Path

TARGET = Path("src/orch/profiles.py")
MUTANTS = [
    ("a fourth ':' field is accepted", "if len(parts) > 3:", "if len(parts) > 4:"),
    ("the effort is not lower-cased", '(effort or "").strip().lower() or None', '(effort or "").strip() or None'),
    ("the backend is not lower-cased", "AgentProfile(backend.strip().lower(),", "AgentProfile(backend.strip(),"),
    ("spaces around the model are kept", '(model or "").strip() or None', '(model or "") or None'),
    ("the spec keeps trailing colons", '.rstrip(":")', ""),
    ("counts above 9 are not parsed", r're.fullmatch(r"(.+)\*(\d+)", spec)', r're.fullmatch(r"(.+)\*(\d)", spec)'),
    ("the spec is not stripped", "    spec = spec.strip()\n", ""),
    ("a Claude name without a version keeps its prefix", 'name = name[len("claude-"):]', "pass"),
]


def tests_pass() -> bool:
    env = {**os.environ, "PYTHONPATH": "src"}
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider",
                           "tests"], env=env, capture_output=True).returncode == 0


def main() -> int:
    original = TARGET.read_text()
    if not tests_pass():
        print("the tests fail on the real code")
        return 1
    survivors = []
    try:
        for name, old, new in MUTANTS:
            if original.count(old) != 1:
                print(f"cannot plant: {name} (src/orch/profiles.py changed)")
                return 1
            TARGET.write_text(original.replace(old, new))
            if tests_pass():
                survivors.append(name)
    finally:
        TARGET.write_text(original)
    for name in survivors:
        print(f"not caught: {name}")
    print(f"{len(MUTANTS) - len(survivors)}/{len(MUTANTS)} planted bugs caught")
    return 1 if survivors else 0


if __name__ == "__main__":
    sys.exit(main())
