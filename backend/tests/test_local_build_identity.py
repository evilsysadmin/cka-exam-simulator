"""The local build identity covers build inputs, not quarantined proposals."""
import importlib.util
from pathlib import Path

import pytest


def load_lifecycle():
    path = Path(__file__).resolve().parents[2] / "scripts/local.py"
    spec = importlib.util.spec_from_file_location("cka_local_lifecycle", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write(root, name, content="original"):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


@pytest.fixture
def lifecycle(monkeypatch, tmp_path):
    module = load_lifecycle()
    monkeypatch.setattr(module, "ROOT", tmp_path)
    for name in (
        "backend/cka_sim/models.py", "go/go.mod", "frontend/src/main.tsx",
        "frontend/public/_headers", "deploy/Dockerfile.lab", "scenarios/curated.json",
        "frontend/package.json", "frontend/local.html", "frontend/vite.local.config.ts",
        "frontend/tsconfig.json", "frontend/vite.config.ts", "compose.local.yml", ".dockerignore",
    ):
        write(tmp_path, name)
    return module


@pytest.mark.parametrize("name", [
    "frontend/tsconfig.json", "frontend/vite.config.ts", "frontend/public/_headers",
    "frontend/src/main.tsx", ".dockerignore", "scenarios/curated.json", "deploy/Dockerfile.lab",
])
def test_build_identity_changes_with_runtime_inputs(lifecycle, tmp_path, name):
    original = lifecycle.source()
    assert len(original) == 40
    assert lifecycle.source() == original
    write(tmp_path, name, "changed")
    assert lifecycle.source() != original


def test_quarantine_and_generated_caches_do_not_change_build_identity(lifecycle, tmp_path):
    original = lifecycle.source()
    write(tmp_path, "scenarios/generated/proposal.yaml")
    write(tmp_path, "backend/cka_sim/__pycache__/models.pyc")
    write(tmp_path, "frontend/src/node_modules/example.js")
    assert lifecycle.source() == original
