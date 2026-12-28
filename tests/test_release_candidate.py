"""The release workflow validates HACS metadata on its exact tested commit."""

import json
from pathlib import Path

import pytest
from scripts.validate_release_candidate import validate_candidate


@pytest.fixture
def candidate(tmp_path):
    integration = tmp_path / "custom_components" / "ps5_launcher"
    integration.mkdir(parents=True)
    (integration / "__init__.py").touch()
    (tmp_path / "README.md").touch()
    (integration / "manifest.json").write_text(json.dumps({
        "domain": "ps5_launcher", "name": "PS5 AI", "version": "0.3.8.2",
    }))
    hacs = {"name": "PS5 AI", "homeassistant": "2025.1.0", "render_readme": True}
    (tmp_path / "hacs.json").write_text(json.dumps(hacs))
    return tmp_path, hacs


def test_source_candidate_matches_expected_version(candidate):
    root, _ = candidate
    validate_candidate(root, "0.3.8.2")
    with pytest.raises(ValueError, match="Manifest version"):
        validate_candidate(root, "0.3.8.3")


@pytest.mark.parametrize("metadata, error", [
    ({"homeassistant": "2026.1.0"}, "minimum Home Assistant version"),
    ({"name": "Upstream PS5LM"}, "manifest names"),
    ({"zip_release": True}, "source package"),
    ({"filename": "ps5_launcher.zip"}, "source package"),
])
def test_inconsistent_hacs_metadata_refuses_release(candidate, metadata, error):
    root, hacs = candidate
    (root / "hacs.json").write_text(json.dumps({**hacs, **metadata}))
    with pytest.raises(ValueError, match=error):
        validate_candidate(root, "0.3.8.2")


def test_missing_integration_package_refuses_release(candidate):
    root, _ = candidate
    (root / "custom_components/ps5_launcher/__init__.py").unlink()
    with pytest.raises(ValueError, match="Missing integration package"):
        validate_candidate(root, "0.3.8.2")
