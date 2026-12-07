"""Sets the defaults of BOOTSTRAP_OWNER and BOOTSTRAP_BRANCH in a copy of the engine's bootstrap.sh.

Usage: stamp_bootstrap.py FILE OWNER REF. Exits non-zero, leaving FILE alone, when either default is not found exactly once.
"""

import re
import sys
from pathlib import Path

OWNER_DEFAULT = re.compile(r'^(ORCH_OWNER="\$\{BOOTSTRAP_OWNER:-)[^}"]*(\}")$', re.MULTILINE)
BRANCH_DEFAULT = re.compile(r'^(REPO_BRANCH="\$\{BOOTSTRAP_BRANCH:-)[^}"]*(\}")$', re.MULTILINE)
SAFE_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
COMMIT_SHA = re.compile(r"^[0-9a-f]{40}$")


def stamp(text: str, owner: str, ref: str) -> str:
    """`text` with the owner and branch defaults replaced. ref must be a branch or tag: bootstrap refuses a sha."""
    for name, value in (("owner", owner), ("ref", ref)):
        if not SAFE_VALUE.match(value) or COMMIT_SHA.match(value):
            raise ValueError(f"not a usable {name}: {value!r}")
    for pattern, value in ((OWNER_DEFAULT, owner), (BRANCH_DEFAULT, ref)):
        text, replaced = pattern.subn(lambda match: match[1] + value + match[2], text)
        if replaced != 1:
            raise ValueError(f"expected one line matching {pattern.pattern!r}, found {replaced}")
    return text


def main(path: str, owner: str, ref: str) -> None:
    file = Path(path)
    file.write_text(stamp(file.read_text(), owner, ref))


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (TypeError, ValueError) as error:
        sys.exit(f"stamp_bootstrap.py: {error}")
