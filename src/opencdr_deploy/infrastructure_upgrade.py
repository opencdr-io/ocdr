"""Replayable, narrowly scoped infrastructure upgrades for existing Core StackSets."""

import base64
import json
import zlib
from pathlib import Path

from .deployment_template import digest, materialize
from .fleet_api import FleetManagerError

SCHEMA = "opencdr.core-upgrade/manual-response-v1"
TEMPLATE_LIMIT = 1_000_000
SPEC_LIMIT = 64_000


def _require(valid, message):
    if not valid:
        raise FleetManagerError(message)


def _unique(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs), "Duplicate field in Core upgrade input")
    return obj


def _encoded(doc):
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _baseline(packed):
    # A paused deployment may be resumed after AWS has replaced its template.
    # Keep the exact original inside the private plan, bounded before parsing it.
    try:
        if not isinstance(packed, str) or not 0 < len(packed) < 180_000:
            raise ValueError
        dec = zlib.decompressobj()
        raw = dec.decompress(base64.b64decode(packed, validate=True), TEMPLATE_LIMIT + 1)
        if not dec.eof or dec.unused_data or len(raw) > TEMPLATE_LIMIT:
            raise ValueError
        value = json.loads(raw, object_pairs_hook=_unique)
        if not isinstance(value, dict) or _encoded(value) != raw:
            raise ValueError
        return value
    except (ValueError, zlib.error, RecursionError):
        raise FleetManagerError("Invalid original Core template in upgrade plan") from None


def read_spec(path, scope, current, manifest_sha256):
    from .stackset_deploy import current_definition

    source = Path(path)
    _require(source.is_file() and not source.is_symlink(), "Use a regular upgrade input file")
    try:
        with source.open("rb") as stream:
            raw = stream.read(SPEC_LIMIT + 1)
        if len(raw) > SPEC_LIMIT:
            raise ValueError
        spec = json.loads(raw, object_pairs_hook=_unique)
    except (OSError, ValueError, RecursionError):
        raise FleetManagerError("Cannot read the bounded Core upgrade input") from None
    _require(
        isinstance(spec, dict)
        and set(spec) == {"schema", "stack_set_arn", "from_release", "to_release", "bindings"}
        and spec["schema"] == SCHEMA
        and spec["stack_set_arn"] == scope["stack_set_arn"]
        and current
        and spec["to_release"] == manifest_sha256,
        "Review the exact source and target releases for this existing StackSet",
    )
    template, _, tags = current_definition(current)
    _require(
        tags.get("opencdr:release-sha256") == spec["from_release"]
        and tags.get("opencdr:template-sha256") == digest(template)
        and not any(p.get("NoEcho") for p in template["Parameters"].values()),
        "Review the original release and its owned, secret-free template",
    )
    packed = base64.b64encode(zlib.compress(_encoded(template))).decode("ascii")
    return {**spec, "original": packed}


def render(release, artifact, scope, recipe):
    """Derive the only supported delta. Never accept a caller-supplied patch."""
    from .core_upgrade_template import build_upgrade_template
    from .stackset_deploy import require_core_retention

    _require(
        isinstance(recipe, dict)
        and set(recipe)
        == {"schema", "stack_set_arn", "from_release", "to_release", "bindings", "original"}
        and recipe["schema"] == SCHEMA
        and scope["stack_set_arn"]
        and recipe["stack_set_arn"] == scope["stack_set_arn"]
        and recipe["to_release"] == artifact["manifest_sha256"]
        and isinstance(recipe["bindings"], dict)
        and (not recipe["bindings"] or set(recipe["bindings"]) == set(scope["target_account_id"])),
        "Upgrade input must match one exact StackSet and all its targets",
    )
    original = _baseline(recipe["original"])
    result = build_upgrade_template(
        original,
        release,
        stage=scope["stage"],
        region=scope["region"],
        bindings=recipe["bindings"],
        tracing_enabled=False,
    )
    require_core_retention(result)
    return materialize(result, artifact["parameters"])


def verify_transition(original, deployed, tags, artifact, scope, guarded):
    recipe = artifact["infrastructure_upgrade"]
    _require(
        guarded
        and isinstance(recipe, dict)
        and recipe.get("schema") == SCHEMA
        and recipe.get("from_release") == tags.get("opencdr:release-sha256")
        and recipe.get("to_release") == artifact["manifest_sha256"]
        and recipe.get("stack_set_arn") == scope["stack_set_arn"]
        and recipe.get("stack_set_arn")
        and original == _baseline(recipe.get("original"))
        and digest(deployed) == artifact["template_sha256"],
        "Infrastructure changes require a guarded upgrade of the original reviewed Core",
    )

    # The artifact is reconstructed from its pinned release by reviewed_source
    # before submit. Check the immutable storage boundary independently, too.
    def protected(t):
        return {
            k: v
            for k, v in t["Resources"].items()
            if v["Type"]
            in {"AWS::DynamoDB::Table", "AWS::DynamoDB::GlobalTable", "AWS::S3::Bucket"}
        }

    _require(
        original["Parameters"] == deployed["Parameters"]
        and protected(original) == protected(deployed),
        "This upgrade cannot change storage or deployment parameters",
    )


def with_infrastructure(source, scope, recipe):
    artifact, release, runtime, _ = source
    deployed = render(release, artifact, scope, recipe)
    body = _encoded(deployed)
    _require(len(body) <= TEMPLATE_LIMIT, "Upgraded Core template exceeds the AWS limit")
    template_hash = digest(deployed)
    root = artifact["runtime_key"].removesuffix("/runtime.zip")
    return (
        {
            **artifact,
            "infrastructure_upgrade": recipe,
            "template_sha256": template_hash,
            "template_key": f"{root}/templates/{template_hash}.json",
        },
        deployed,
        runtime,
        body,
    )
