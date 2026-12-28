"""Validate the HACS source package before publishing the candidate locally."""

import argparse
import json
from pathlib import Path


MINIMUM_HA = "2025.1.0"  # Match the minimum-version test matrix and hacs.json.
DOMAIN = "ps5_launcher"


def validate_candidate(root: Path, version: str) -> None:
    """Reject packaging or release metadata inconsistent with the tested commit."""
    hacs = json.loads((root / "hacs.json").read_text(encoding="utf-8"))
    integration = root / "custom_components" / DOMAIN
    manifest = json.loads((integration / "manifest.json").read_text(encoding="utf-8"))

    if not (integration / "__init__.py").is_file():
        raise ValueError(f"Missing integration package: {integration}")
    if manifest.get("domain") != DOMAIN:
        raise ValueError(f"Manifest domain must be {DOMAIN}")
    if manifest.get("version") != version:
        raise ValueError(f"Manifest version must match candidate release {version}")
    if not hacs.get("name") or hacs["name"] != manifest.get("name"):
        raise ValueError("HACS and integration manifest names must match")
    if hacs.get("homeassistant") != MINIMUM_HA:
        raise ValueError(f"HACS minimum Home Assistant version must match CI ({MINIMUM_HA})")
    if hacs.get("zip_release", False) or hacs.get("filename"):
        raise ValueError("Fork releases use a HACS source package, not a zip asset")
    if not (root / "README.md").is_file():
        raise ValueError("The source package must include the README")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="Expected manifest version, without v prefix")
    args = parser.parse_args()
    try:
        validate_candidate(Path(__file__).resolve().parents[1], args.version)
    except (OSError, ValueError) as err:
        parser.exit(1, f"Release candidate validation failed: {err}\n")
    print(f"HACS source-package metadata matches release v{args.version}")


if __name__ == "__main__":
    main()
