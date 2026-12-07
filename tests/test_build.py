import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
spec = importlib.util.spec_from_file_location("stamp_bootstrap", SCRIPTS / "stamp_bootstrap.py")
stamp_bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stamp_bootstrap)

FAKE_BOOTSTRAP = """#!/bin/bash
ORCH_OWNER="${BOOTSTRAP_OWNER:-mauro-lanza}"
ORCH_NAME="tenon"
REPO_BRANCH="${BOOTSTRAP_BRANCH:-main}"
"""


def test_the_stamp_replaces_the_owner_and_branch_defaults_only():
    stamped = stamp_bootstrap.stamp(FAKE_BOOTSTRAP, "acme", "v1.2.0")
    assert stamped == FAKE_BOOTSTRAP.replace("mauro-lanza", "acme").replace(":-main}", ":-v1.2.0}")
    assert stamp_bootstrap.stamp(stamped, "feature-x", "release/1") != stamped


@pytest.mark.parametrize("broken", [
    FAKE_BOOTSTRAP.replace('ORCH_OWNER="${BOOTSTRAP_OWNER:-mauro-lanza}"', 'ORCH_OWNER="${OWNER}"'),
    FAKE_BOOTSTRAP.replace('REPO_BRANCH="${BOOTSTRAP_BRANCH:-main}"', "REPO_BRANCH=main"),
    FAKE_BOOTSTRAP + 'ORCH_OWNER="${BOOTSTRAP_OWNER:-other}"\n',
    "",
], ids=["no owner default", "no branch default", "owner default twice", "empty file"])
def test_the_stamp_fails_when_it_does_not_apply_exactly_once(broken):
    with pytest.raises(ValueError, match="expected one line"):
        stamp_bootstrap.stamp(broken, "acme", "v1")


@pytest.mark.parametrize("owner, ref", [("", "main"), ("acme", ""), ("a b", "main"), ("acme", 'x"; rm -rf ~; "'),
                                        ("acme", "$(id)"),
                                        ("acme", "0123456789abcdef0123456789abcdef01234567"), ("-acme", "main")])
def test_the_stamp_refuses_values_that_are_not_a_plain_owner_and_a_branch_or_tag(owner, ref):
    with pytest.raises(ValueError, match="not a usable"):
        stamp_bootstrap.stamp(FAKE_BOOTSTRAP, owner, ref)


def test_a_failed_stamp_leaves_the_file_as_it_was(tmp_path):
    file = tmp_path / "bootstrap.sh"
    file.write_text("no defaults here\n")
    with pytest.raises(ValueError):
        stamp_bootstrap.main(str(file), "acme", "main")
    assert file.read_text() == "no defaults here\n"


@pytest.mark.allow_real_processes
def test_the_build_stops_when_the_stamp_fails_and_when_called_wrongly(tmp_path):
    file = tmp_path / "bootstrap.sh"
    file.write_text("no defaults here\n")
    failed = subprocess.run([sys.executable, str(SCRIPTS / "stamp_bootstrap.py"), str(file), "acme", "main"],
                            capture_output=True, text=True)
    assert failed.returncode != 0 and "expected one line" in failed.stderr
    usage = subprocess.run(["bash", str(SCRIPTS / "build-app.sh")], capture_output=True, text=True)
    assert usage.returncode == 1 and "usage" in usage.stderr
    assert subprocess.run(["bash", "-n", str(SCRIPTS / "build-app.sh")]).returncode == 0
