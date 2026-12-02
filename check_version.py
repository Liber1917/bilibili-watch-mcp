"""Fail unless the version number is identical everywhere, and matches the release tag when one is given.

Usage: python check_version.py [EXPECTED_VERSION]
"""
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent
INIT = "bilibili_watch_mcp/__init__.py"


def search(pattern, name):
    text = (ROOT / name).read_text(encoding="utf-8")
    return re.search(pattern, text, re.M).group(1)


server = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
versions = {
    "pyproject.toml": search(r'^version\s*=\s*"([^"]+)"', "pyproject.toml"),
    "server.json version": server["version"],
    "server.json packages[0].version": server["packages"][0]["version"],
    INIT: search(r'^__version__\s*=\s*"([^"]+)"', INIT),
}
expected = sys.argv[1] if len(sys.argv) > 1 else versions["pyproject.toml"]
wrong = {where: version for where, version in versions.items() if version != expected}
if wrong:
    sys.exit(
        f"version mismatch, expected {expected!r}: "
        + ", ".join(f"{where} has {version!r}" for where, version in wrong.items())
    )
print(f"version {expected} is consistent in all {len(versions)} places")
