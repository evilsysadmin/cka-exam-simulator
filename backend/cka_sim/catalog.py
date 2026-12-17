"""Curated JSON bank and quarantined YAML proposals from untrusted LLMs."""
import json
import os
import stat
from hashlib import sha256
from pathlib import Path

import yaml
from yaml.events import AliasEvent
from .models import Scenario

def _source_root() -> Path:
    """Resolve the readonly curated bank independently of an installed wheel.

    For local editable development the source tree is still the default.
    A hardened staging install explicitly pins its source checkout through
    the environment; never resolve a missing/unsafe override by falling back
    to the package directory or an empty scenario catalog.
    """
    configured = os.getenv("CKA_SCENARIO_SOURCE_ROOT")
    if configured is None:
        return Path(__file__).resolve().parents[2]
    path = Path(configured)
    if not path.is_absolute() or ".." in path.parts or not path.is_dir():
        raise ValueError("CKA source root must be an existing absolute directory")
    scenarios = path / "scenarios"
    if any(candidate.is_symlink()
           for candidate in (path, *path.parents, scenarios)):
        raise ValueError("CKA source root must not traverse symlinks")
    if not scenarios.is_dir():
        raise ValueError("CKA source root must contain a scenarios directory")
    return path


ROOT = _source_root()
BANK = ROOT / "scenarios"
PROPOSALS = BANK / "generated"
MAX_PROPOSAL_BYTES = 16_384


def load_bank(directory: Path = BANK) -> dict[str, Scenario]:
    scenarios: dict[str, Scenario] = {}
    namespaces: set[str] = set()
    for path in sorted(directory.iterdir()):
        if path.suffix != ".json":
            continue
        if path.is_symlink() or not path.is_file():
            raise ValueError("Curated entry must be a regular JSON file")
        s = Scenario.model_validate_json(path.read_text(encoding="utf-8"))
        if path.stem != s.slug:
            raise ValueError(f"File name and slug differ: {path.name}")
        if s.slug in scenarios or s.namespace in namespaces:
            raise ValueError("Duplicate curated slug or namespace")
        scenarios[s.slug] = s
        namespaces.add(s.namespace)
    if not scenarios:
        raise ValueError("Curated scenario bank is empty")
    return scenarios


class _UniqueKeysLoader(yaml.SafeLoader):
    """Reject duplicate mapping keys instead of silently overwriting policy fields."""

    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise ValueError("Duplicate or non-string YAML mapping key")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def _check_curated_collisions(s: Scenario) -> None:
    for curated in load_bank().values():
        if s.slug == curated.slug or s.namespace == curated.namespace:
            raise ValueError("Proposal collides with a curated slug or namespace")


def _read_proposal_snapshot(path: Path) -> bytes:
    """Read only a bounded regular YAML file; never follow a final symlink."""
    if path.suffix != ".yaml" or path.is_symlink() or not path.is_file():
        raise ValueError("Proposal must be a regular .yaml file (not a symlink)")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Proposal must be a regular .yaml file (not a symlink)")
        if info.st_size > MAX_PROPOSAL_BYTES:
            raise ValueError("YAML proposal exceeds size limit")
        snapshot = stream.read(MAX_PROPOSAL_BYTES + 1)
    if len(snapshot) > MAX_PROPOSAL_BYTES:
        raise ValueError("YAML proposal exceeds size limit")
    return snapshot


def proposal_digest(path: Path) -> str:
    """Recheck exact proposal bytes without parsing or unbounded reads."""
    return sha256(_read_proposal_snapshot(path)).hexdigest()


def load_proposal_with_digest(path: Path) -> tuple[Scenario, str]:
    """Validate and hash the same bounded byte snapshot of a proposal."""
    snapshot = _read_proposal_snapshot(path)
    raw = snapshot.decode("utf-8")
    try:
        if any(isinstance(event, AliasEvent) or getattr(event, "anchor", None) is not None
               for event in yaml.parse(raw)):
            raise ValueError("YAML aliases and anchors are not allowed")
        data = yaml.load(raw, Loader=_UniqueKeysLoader)
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid proposal YAML: {exc}") from exc
    scenario = Scenario.model_validate_json(json.dumps(data))
    if path.stem != scenario.slug:
        raise ValueError("YAML filename must match proposal slug")
    _check_curated_collisions(scenario)
    return scenario, sha256(snapshot).hexdigest()


def load_proposal(path: Path) -> Scenario:
    """Parse data only; no commands, YAML objects, or candidate publication."""
    scenario, _ = load_proposal_with_digest(path)
    return scenario


def save_generated(s: Scenario, directory: Path = PROPOSALS) -> Path:
    """Save only validated DSL as YAML under a quarantine directory."""
    s = Scenario.model_validate_json(s.model_dump_json())
    _check_curated_collisions(s)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{s.slug}.yaml"
    if path.exists():
        raise FileExistsError(path)
    for existing in sorted(directory.glob("*.yaml")):
        previous = load_proposal(existing)
        if previous.namespace == s.namespace:
            raise ValueError("Another proposal already uses this namespace")
    path = directory / f"{s.slug}.yaml"
    with path.open("x", encoding="utf-8") as fp:
        yaml.safe_dump(s.model_dump(mode="json"), fp, allow_unicode=True,
                       sort_keys=False)
    return path
