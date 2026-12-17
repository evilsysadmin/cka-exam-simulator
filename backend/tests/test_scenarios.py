import json

import yaml

import httpx
import pytest
from pydantic import ValidationError

from cka_sim.catalog import MAX_PROPOSAL_BYTES, load_bank, load_proposal, proposal_digest, save_generated
from cka_sim.grading import grade_state
from cka_sim.models import Scenario
from cka_sim.ollama import GenerationError, generate
from cka_sim.render import fixture_objects, render_yaml


@pytest.fixture
def bank():
    return load_bank()


def test_bank_contains_three_different_scenarios(bank):
    assert len(bank) == 3
    assert {s.scenario_type for s in bank.values()} == {
        "deployment_scale", "service_selector", "deployment_resources"}


def test_fixtures_are_fixed_and_namespaced(bank):
    for s in bank.values():
        docs = fixture_objects(s)
        assert [d["kind"] for d in docs] == ["Namespace", "Deployment", "Service"]
        container = docs[1]["spec"]["template"]["spec"]["containers"][0]
        assert container["image"].startswith("ghcr.io/nginxinc/nginx-unprivileged:1.27-alpine@sha256:")
        assert container["ports"][0]["containerPort"] == 8080
        assert container["securityContext"]["runAsNonRoot"] is True
        assert container["securityContext"]["runAsUser"] == 101
        assert container["securityContext"]["capabilities"]["drop"] == ["ALL"]
        assert docs[2]["spec"]["ports"][0] == {"port": 80, "targetPort": 8080}
        assert docs[2]["metadata"]["namespace"] == s.namespace
        assert "hostPath" not in render_yaml(s)
        resources = container["resources"]
        if s.scenario_type == "deployment_resources":
            assert resources["requests"]["cpu"] == "16000m"
            assert resources["limits"]["cpu"] == "16000m"
        else:
            assert resources["requests"]["cpu"] == "10m"
            assert resources["limits"]["cpu"] == "250m"
        assert container["securityContext"].get("privileged") is not True


@pytest.mark.parametrize("field,value", [
    ("namespace", "default"),
    ("namespace", "cka-../../etc"),
    ("deployment", "foo;rm -rf /"),
    ("slug", "../escape"),
    ("story", "Visit https://invalid.test"),
    ("story", "sudo rm -rf everything"),
])
def test_unsafe_values_rejected(bank, field, value):
    data = bank["scale-payment-api"].model_dump()
    data[field] = value
    with pytest.raises(ValidationError):
        Scenario.model_validate(data)


def test_unknown_executable_field_rejected(bank):
    data = bank["scale-payment-api"].model_dump()
    data["setup_command"] = "cat /etc/passwd"
    with pytest.raises(ValidationError):
        Scenario.model_validate(data)


def test_initial_states_cannot_pass_by_design(bank):
    for s in bank.values():
        data = s.model_dump()
        if s.scenario_type == "deployment_scale":
            data["initial_replicas"] = s.target_replicas
        elif s.scenario_type == "service_selector":
            data["initial_selector"] = s.target_selector
        else:
            data["initial_replicas"] = s.target_replicas + 1
        with pytest.raises(ValidationError):
            Scenario.model_validate(data)


def test_candidate_cannot_see_private_fixture(bank):
    view = bank["scale-payment-api"].candidate_view()
    assert "initial_replicas" not in view
    assert "initial_selector" not in view
    assert "target_selector" not in view


def test_generated_proposal_quarantine(bank, tmp_path):
    data = bank["scale-payment-api"].model_dump(mode="json")
    data.update(slug="generated-payments", namespace="cka-generated-payments")
    s = Scenario.model_validate_json(json.dumps(data))
    output = save_generated(s, tmp_path / "generated")
    assert output.suffix == ".yaml"
    assert yaml.safe_load(output.read_text())["slug"] == s.slug
    assert load_proposal(output) == s
    with pytest.raises(FileExistsError):
        save_generated(s, tmp_path / "generated")
    assert not (tmp_path / f"{s.slug}.json").exists()


@pytest.mark.parametrize("invalid", [
    "slug: fake\\nslug: repeated\\n",
    "!!python/object/apply:os.system ['id']",
    "anchor: &a value\\nref: *a\\n",
    "---\\nslug: foo\\n---\\nslug: bar\\n",
])
def test_proposal_yaml_rejects_unsafe_syntax(tmp_path, invalid):
    path = tmp_path / "proposal-example.yaml"
    path.write_text(invalid.replace("\\n", "\n"))
    with pytest.raises((ValueError, ValidationError)):
        load_proposal(path)


def test_proposal_yaml_rejects_extra_fields_and_curated_identity(bank, tmp_path):
    s = bank["scale-payment-api"]
    data = s.model_dump(mode="json")
    data["grader_code"] = "exit(0)"
    file = tmp_path / f"{s.slug}.yaml"
    file.write_text(yaml.safe_dump(data))
    with pytest.raises(ValidationError):
        load_proposal(file)
    data.pop("grader_code")
    file.write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError, match="collides"):
        load_proposal(file)


def test_proposal_yaml_rejects_namespace_reuse_and_size(bank, tmp_path):
    original = bank["scale-payment-api"].model_dump(mode="json")
    original.update(slug="new-lab", namespace="cka-new-lab")
    s = Scenario.model_validate_json(json.dumps(original))
    directory = tmp_path / "generated"
    output = save_generated(s, directory)
    colliding = Scenario.model_validate_json(json.dumps({**original, "slug": "newer-lab"}))
    with pytest.raises(ValueError, match="namespace"):
        save_generated(colliding, directory)
    output.write_text("a" * 17_000)
    with pytest.raises(ValueError, match="size"):
        load_proposal(output)


def test_ollama_rejects_external_url_before_any_request():
    with pytest.raises(GenerationError, match="loopback"):
        generate(model="test", base_url="https://remote.example:11434")



def test_scale_grading_requires_availability(bank):
    s = bank["scale-payment-api"]
    assert not grade_state(s, deployment={"spec": {"replicas": 1}, "status": {"availableReplicas": 1}}).passed
    assert not grade_state(s, deployment={"spec": {"replicas": 3}, "status": {"availableReplicas": 0}}).passed
    assert grade_state(s, deployment={"spec": {"replicas": 3}, "status": {"availableReplicas": 3}}).passed


def test_selector_grading_requires_correct_selector_and_backends(bank):
    s = bank["fix-catalog-service"]
    dep = {"spec": {"replicas": 2}}
    service = {"spec": {"selector": {"app": s.target_selector}}}
    ready = {"items": [{"endpoints": [{"conditions": {"ready": True}}]}]}
    assert grade_state(s, deployment=dep, service=service, endpoint_slices=ready).passed
    assert not grade_state(s, deployment=dep, service=service, endpoint_slices={"items": []}).passed
    assert not grade_state(s, deployment={}, service=service, endpoint_slices=ready).passed
    assert not grade_state(s, deployment=dep,
                           service={"spec": {"selector": {"app": s.initial_selector}}},
                           endpoint_slices=ready).passed


def test_endpoint_slice_with_null_endpoints_is_unsolved_not_an_error(bank):
    s = bank["fix-catalog-service"]
    deployment = {"spec": {"replicas": s.target_replicas}}
    service = {"spec": {"selector": {"app": s.target_selector}}}
    for slices in ({"items": [{"endpoints": None}]}, {"items": None}, {"items": []}):
        grade = grade_state(s, deployment=deployment, service=service, endpoint_slices=slices)
        assert grade.passed is False
        assert grade.checks[1] == {"name": "Backends listos", "passed": False}


def test_resource_scenario_requires_correct_cpu_and_completed_rollout(bank):
    s = bank["recover-scheduler-capacity"]
    deployment = {
        "metadata": {"generation": 2},
        "spec": {
            "replicas": s.target_replicas,
            "template": {"spec": {"containers": [
                {"name": "web", "resources": {
                    "requests": {"cpu": "10m"}, "limits": {"cpu": "250m"}}},
            ]}},
        },
        "status": {"observedGeneration": 2, "updatedReplicas": 2,
                   "availableReplicas": 2},
    }
    assert grade_state(s, deployment=deployment).passed
    assert not grade_state(s, deployment={}).passed
    deployment["spec"]["template"]["spec"]["containers"][0]["resources"]["requests"]["cpu"] = "16000m"
    assert not grade_state(s, deployment=deployment).passed
    deployment["spec"]["template"]["spec"]["containers"][0]["resources"]["requests"]["cpu"] = "10m"
    deployment["status"]["observedGeneration"] = 1
    assert not grade_state(s, deployment=deployment).passed
    deployment["status"]["observedGeneration"] = 2
    deployment["status"]["updatedReplicas"] = 1
    assert not grade_state(s, deployment=deployment).passed
    deployment["status"]["updatedReplicas"] = 2
    deployment["spec"]["replicas"] = 1
    assert not grade_state(s, deployment=deployment).passed


def test_ollama_cannot_generate_curated_only_resource_type():
    with pytest.raises(ValueError, match="Unsupported"):
        generate(model="local-test", scenario_type="deployment_resources")


def test_ollama_receives_json_schema(bank):
    seen = {}
    def handler(request):
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"response": bank["scale-payment-api"].model_dump_json()})
    result = generate(model="local-test", transport=httpx.MockTransport(handler))
    assert result.scenario_type == "deployment_scale"
    assert seen["format"]["type"] == "object"
    assert seen["format"]["additionalProperties"] is False
    assert seen["stream"] is False


def test_ollama_rejects_untrusted_script(bank):
    data = bank["scale-payment-api"].model_dump()
    data["grader_code"] = "exit(0)"
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"response": json.dumps(data)}))
    with pytest.raises(GenerationError):
        generate(model="test", transport=transport)


def test_ollama_rejects_wrong_scenario_type(bank):
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"response": bank["scale-payment-api"].model_dump_json()}))
    with pytest.raises(GenerationError):
        generate(model="test", scenario_type="service_selector", transport=transport)


def test_ollama_network_failure_does_not_publish():
    def fail(request):
        raise httpx.ConnectError("disconnected")
    with pytest.raises(GenerationError):
        generate(model="test", transport=httpx.MockTransport(fail))


def test_proposal_digest_rejects_oversized_and_nonregular_inputs(tmp_path):
    path = tmp_path / "proposal.yaml"
    path.write_bytes(b"x" * (MAX_PROPOSAL_BYTES + 1))
    with pytest.raises(ValueError, match="size"):
        proposal_digest(path)
    path.unlink()
    path.mkdir()
    with pytest.raises(ValueError, match="regular"):
        proposal_digest(path)
    path.rmdir()
    outside = tmp_path / "outside"
    outside.write_bytes(b"private")
    path.symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        proposal_digest(path)


def test_curated_bank_rejects_duplicate_namespaces(bank, tmp_path):
    first = bank["scale-payment-api"]
    (tmp_path / f"{first.slug}.json").write_text(first.model_dump_json())
    duplicate = {**first.model_dump(mode="json"), "slug": "duplicate-lab"}
    (tmp_path / "duplicate-lab.json").write_text(json.dumps(duplicate))
    with pytest.raises(ValueError, match="namespace"):
        load_bank(tmp_path)


def test_curated_bank_rejects_empty_missing_and_symlinked_entries(bank, tmp_path):
    with pytest.raises(ValueError, match="empty"):
        load_bank(tmp_path)
    with pytest.raises(FileNotFoundError):
        load_bank(tmp_path / "missing")
    outside = tmp_path / "outside.txt"
    outside.write_text(bank["scale-payment-api"].model_dump_json())
    (tmp_path / "scale-payment-api.json").symlink_to(outside)
    with pytest.raises(ValueError, match="regular"):
        load_bank(tmp_path)
