import os
import re
import shutil
import subprocess
from pathlib import Path

from tenon_ui import app as tray_app

LAYER = Path(__file__).resolve().parents[1]
RESERVED_PREFIXES = ("tenon_", "drift_correction_", "ansible_", "_cs_")


def layer_text(path):
    return (LAYER / path).read_text()


def test_the_agent_label_in_the_app_is_the_layers():
    assert re.search(r"^\s*- label: (\S+)$", layer_text("vars/Darwin.yml"), re.MULTILINE).group(1) == tray_app.AGENT_LABEL


def test_the_agent_runs_the_shim_the_capability_deploys():
    program = re.search(r"program: ['\"](.+)['\"]", layer_text("vars/Darwin.yml")).group(1)
    assert f'dest: "{program}"' in layer_text("capabilities.yml")


def test_the_shim_bundle_id_is_a_layer_var_with_a_neutral_default():
    var = "tenonui_bundle_id"
    assert not var.startswith(RESERVED_PREFIXES)
    assert f"{{{{ {var} }}}}" in layer_text("templates/macos/Info.plist.j2")
    assert not (LAYER / "files/macos/Info.plist").exists()
    assert layer_text("vars.yml").strip() == f"{var}: io.github.tenon-ui.shim"


def test_no_personal_names_in_the_layer_or_the_source():
    files = [*LAYER.glob("*.yml"), *LAYER.glob("vars/*.yml"), *(LAYER / "files").rglob("*"),
             *(LAYER / "templates").rglob("*"), *(LAYER / "src").rglob("*.py")]
    assert [str(f) for f in files if f.is_file() and "mauro-lanza" in f.read_text()] == []


def fake_program(path, name):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/bin/sh\necho "{name} $*"\n')
    path.chmod(0o755)


def run_shim(tmp_path, bundle):
    shim = tmp_path / "shim"
    tmp_path.mkdir(parents=True, exist_ok=True)
    shutil.copy(LAYER / "files/macos/tenon-ui", shim)
    shim.chmod(0o755)
    home = tmp_path / "home"
    fake_program(home / ".local/bin/tenon-ui", "uv")
    if bundle:
        fake_program(tmp_path / "Applications/Tenon.app/Contents/MacOS/tenon-ui", "bundle")
    env = {**os.environ, "HOME": str(home), "TENON_UI_APPLICATIONS_DIR": str(tmp_path / "Applications")}
    return subprocess.run([str(shim), "--flag"], env=env, capture_output=True, text=True, timeout=30).stdout.strip()


def test_the_shim_launches_the_bundle_when_it_is_installed_and_the_uv_install_otherwise(tmp_path):
    assert run_shim(tmp_path / "without", bundle=False) == "uv --flag"
    assert run_shim(tmp_path / "with", bundle=True) == "bundle --flag"
