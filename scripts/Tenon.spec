import os
from pathlib import Path

root = Path(SPECPATH).parent
version = os.environ["TENON_UI_VERSION"]
build = os.environ["TENON_UI_BUILD"]

analysis = Analysis([str(root / "src/tenon_ui/app.py")], pathex=[str(root / "src")], excludes=["tkinter"])
exe = EXE(PYZ(analysis.pure), analysis.scripts, [], exclude_binaries=True, name="tenon-ui", console=False,
          target_arch="arm64")
collected = COLLECT(exe, analysis.binaries, analysis.datas, name="tenon-ui")
BUNDLE(collected, name="Tenon.app", bundle_identifier=os.environ["TENON_UI_BUNDLE_ID"], version=version,
       info_plist={"CFBundleName": "Tenon", "CFBundleDisplayName": "Tenon", "CFBundleExecutable": "tenon-ui",
                   "CFBundleShortVersionString": version, "CFBundleVersion": build, "LSUIElement": True,
                   "LSMinimumSystemVersion": "13.0", "NSHighResolutionCapable": True})
