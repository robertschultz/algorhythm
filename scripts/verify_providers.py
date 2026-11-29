"""Verify only the MIT catalog snapshot is present in the source tree and wheel."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
from zipfile import ZipFile

VENDOR = Path(__file__).resolve().parents[1] / "src/hyphy_curator/_vendor"
NAMES = {"__init__.py", "catalog.py", "federation.py", "sources.py", "LICENSE-curator"}
MIT_PROFILE = "hyphy_providers"


def verify(vendor=VENDOR, source=None, wheel=None):
    manifest_path = vendor / "PROVIDERS.json"
    manifest = json.loads(manifest_path.read_text())
    revision = manifest["revision"]
    if (manifest["repository"] != "https://github.com/robertschultz/hyphy-providers"
            or manifest["license"] != "MIT" or not re.fullmatch(r"[0-9a-f]{40}", revision)
            or set(manifest["sha256"]) != NAMES):
        raise ValueError("Invalid public provider pin.")
    snapshot = vendor / MIT_PROFILE
    if snapshot.is_symlink() or {p.name for p in snapshot.iterdir()} != NAMES:
        raise ValueError("Unexpected entries in public source snapshot.")
    expected = {"__init__.py": (vendor / "__init__.py").read_bytes(), "PROVIDERS.json": manifest_path.read_bytes()}
    for name in sorted(NAMES):
        path = snapshot / name
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"Expected a regular file: {name}")
        blob = path.read_bytes()
        if hashlib.sha256(blob).hexdigest() != manifest["sha256"][name]:
            raise ValueError(f"Snapshot digest mismatch: {name}")
        if source:
            upstream = "python/LICENSE-curator" if name == "LICENSE-curator" else f"python/src/hyphy_providers/{name}"
            if blob != subprocess.check_output(["git", "-C", str(source), "show", f"{revision}:{upstream}"]):
                raise ValueError(f"Source revision differs: {name}")
        expected[f"{MIT_PROFILE}/{name}"] = blob
    if wheel:
        prefix = "hyphy_curator/_vendor/"
        with ZipFile(wheel) as archive:
            names = archive.namelist()
            bundled = [name for name in names if name.startswith(prefix)]
            if sorted(bundled) != sorted(prefix + key for key in expected):
                raise ValueError("Unexpected entries in wheel vendor snapshot.")
            if any(not name.startswith("hyphy_curator/") and ".dist-info/" not in name for name in names):
                raise ValueError("Wheel contains an unexpected top-level package.")
            for name, blob in expected.items():
                if archive.read(prefix + name) != blob:
                    raise ValueError(f"Wheel differs from source snapshot: {name}")
    return revision


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, help="optional Hyphy Providers Git checkout")
    parser.add_argument("--wheel", type=Path, help="optional Curator wheel")
    args = parser.parse_args()
    try:
        print("Verified MIT provider snapshot at " + verify(source=args.source, wheel=args.wheel))
    except (KeyError, OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
