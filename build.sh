#!/bin/bash
# Builds dist/ios-bridge. The source code and license are placed next to it, as the GPL requires.
set -euo pipefail
cd "$(dirname "$0")"
uv sync -q
uv run pyinstaller --noconfirm --clean --log-level ERROR --onedir --console --name ios-bridge \
  --collect-all pymobiledevice3 --collect-all pmd_pytcp --collect-all pmd_net_addr \
  --recursive-copy-metadata pymobiledevice3 --collect-all apple_compress --collect-all pyimg4 \
  --exclude-module jedi --exclude-module parso bridge.py
# jedi and parso are IPython's optional code completion (over 5,000 files of type stubs); the bridge never uses it
cp bridge.py pyproject.toml uv.lock LICENSE dist/ios-bridge/
# GPL: the exact versions of every library inside, and where their source code is
uv run --quiet python - > dist/ios-bridge/SOURCES.txt <<'PY'
import tomllib
lock = tomllib.load(open("uv.lock", "rb"))
print("Source code of the iPhone bridge in Phonescope")
print()
print("bridge.py here is the bridge itself, licensed under GPL-3.0 (see LICENSE).")
print("It is built with these libraries, at exactly these versions (also listed in uv.lock).")
print("Their source code is published on PyPI at the addresses below.")
print("If you cannot get it there, write to hello@phonescope.app and we will send it to you.")
print()
for p in sorted(lock["package"], key=lambda p: p["name"]):
    if "registry" in p.get("source", {}):  # the libraries; the bridge itself is the local project
        print(f"{p['name']} {p['version']}  https://pypi.org/project/{p['name']}/{p['version']}/#files")
PY
