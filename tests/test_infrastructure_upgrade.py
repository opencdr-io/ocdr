"""Check source pinning and replay of an upgrade without AWS credentials."""

import base64
import json
import zlib
from copy import deepcopy

import pytest
from test_core_upgrade_template import FIRST, SETTINGS, _grant, _template

from opencdr_deploy import infrastructure_upgrade as migration
from opencdr_deploy import stackset_deploy as deploy
from opencdr_deploy.fleet_api import FleetManagerError


@pytest.fixture
def sample(tmp_path):
    old = _template()
    scope = {**SETTINGS, "target_account_id": [FIRST], "stack_set_arn": "selected-arn"}
    spec = {
        "schema": migration.SCHEMA,
        "stack_set_arn": "selected-arn",
        "from_release": "1" * 64,
        "to_release": "2" * 64,
        "bindings": {FIRST: _grant()},
    }
    tags = {
        "opencdr:release-sha256": spec["from_release"],
        "opencdr:template-sha256": deploy.digest(old),
    }
    current = {
        "TemplateBody": json.dumps(old),
        "Parameters": [],
        "Tags": [{"Key": k, "Value": v} for k, v in tags.items()],
    }
    source = (
        {
            "manifest_sha256": spec["to_release"],
            "parameters": {"Stage": "prod"},
            "runtime_key": "root/runtime.zip",
        },
        _template(donor=True),
        b"zip",
        b"template",
    )
    path = tmp_path / "upgrade.json"
    path.write_text(json.dumps(spec))
    return path, scope, current, spec, source, tags


def test_repeatable_upgrade_after_original_replaced(sample, monkeypatch):
    path, scope, live, spec, source, tags = sample
    recipe = migration.read_spec(path, scope, live, spec["to_release"])
    art, result, _, body = migration.with_infrastructure(source, scope, recipe)
    assert art["template_key"] == "root/templates/" + deploy.sha256(body) + ".json"
    assert json.loads(body) == result
    old = json.loads(live["TemplateBody"])
    migration.verify_transition(old, result, tags, art, scope, True)
    monkeypatch.setattr(deploy, "source_template", lambda *a, **k: source)
    plan = dict(artifact=art, scope=scope, operation="update", member_barrier={})
    path.unlink()
    assert deploy.reviewed_source(None, plan)[3] == body
    with pytest.raises(FleetManagerError):
        migration.verify_transition(old, result, tags, art, scope, False)
    with pytest.raises(FleetManagerError):
        deploy.reviewed_source(None, dict(plan, operation="create"))
    recipe["bindings"][FIRST]["require_peer"] = True
    with pytest.raises(FleetManagerError):
        deploy.reviewed_source(None, plan)


@pytest.mark.parametrize(
    "field", ["stack_set_arn", "schema", "from_release", "to_release", "extra"]
)
def test_wrong_stack_or_release(sample, field):
    path, scope, live, spec, source, _ = sample
    path.write_text(json.dumps({**spec, field: "other"}))
    with pytest.raises(FleetManagerError):
        migration.read_spec(path, scope, live, spec["to_release"])


@pytest.mark.parametrize("bad", [b'{"a":1,"a":2}', b"a" * (migration.SPEC_LIMIT + 1), b"[]"])
def test_malformed_upgrade_file(sample, bad):
    path, scope, live, spec, _, _ = sample
    path.write_bytes(bad)
    with pytest.raises(FleetManagerError):
        migration.read_spec(path, scope, live, spec["to_release"])


@pytest.mark.parametrize("raw", [b"[]", b"{}", b"0" * 1_000_001])
def test_packed_original_is_bounded_and_complete(raw):
    data = zlib.compress(raw)
    if raw == b"{}":
        data += b"extra"
    with pytest.raises(FleetManagerError):
        migration._baseline(base64.b64encode(data).decode())


def test_no_storage_changes_or_unlisted_binding(sample):
    path, scope, live, spec, source, tags = sample
    recipe = migration.read_spec(path, scope, live, spec["to_release"])
    original = json.loads(live["TemplateBody"])
    altered = deepcopy(original)
    altered["Resources"]["Unexpected"] = {"Type": "AWS::S3::Bucket"}
    art = dict(source[0], infrastructure_upgrade=recipe, template_sha256=deploy.digest(altered))
    with pytest.raises(FleetManagerError, match="storage"):
        migration.verify_transition(original, altered, tags, art, scope, True)
    recipe["bindings"]["999999999999"] = _grant()
    with pytest.raises(FleetManagerError):
        migration.with_infrastructure(source, scope, recipe)
