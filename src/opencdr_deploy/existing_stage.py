"""Keep the existing implicit API Gateway stage during a standalone Core upgrade.

StageDescription configures a *new* stage. Sending it again when a new
Deployment targets an existing StageName can make the update fail. We may omit
it only for the known, unchanged tracing setting on the stack's actual stage.
"""

import re
from copy import deepcopy

from .fleet_api import FleetManagerError, aws_client

_DEPLOYMENT = "AWS::ApiGateway::Deployment"
_REST_API = "AWS::ApiGateway::RestApi"
_MISMATCH = (
    "Cannot preserve the existing API Gateway stage. Check its deployment, "
    "stage name and X-Ray tracing against the installed Core settings."
)


def _require(ok):
    if not ok:
        raise FleetManagerError(_MISMATCH)


def _implicit(template):
    return [
        (logical, resource["Properties"])
        for logical, resource in template["Resources"].items()
        if resource["Type"] == _DEPLOYMENT and "StageName" in resource.get("Properties", {})
    ]


def _check_description(template, properties, tracing):
    if "StageDescription" not in properties:
        return
    description = properties["StageDescription"]
    _require(isinstance(description, dict) and description.keys() == {"TracingEnabled"})
    value = description["TracingEnabled"]
    if value is tracing:
        return
    condition = template.get("Conditions", {}).get("CoreXRayEnabled")
    _require(
        isinstance(value, dict)
        and value.keys() == {"Fn::If"}
        and isinstance(value["Fn::If"], list)
        and len(value["Fn::If"]) == 3
        and value["Fn::If"][0] == "CoreXRayEnabled"
        and value["Fn::If"][1] is True
        and value["Fn::If"][2] is False
        and condition == {"Fn::Equals": [{"Ref": "XRayEnabled"}, "true"]}
    )


def _physical(cfn, stack, logical, kind):
    detail = cfn.describe_stack_resource(StackName=stack, LogicalResourceId=logical).get(
        "StackResourceDetail", {}
    )
    physical = detail.get("PhysicalResourceId")
    _require(
        detail.get("StackId") == stack
        and detail.get("LogicalResourceId") == logical
        and detail.get("ResourceType") == kind
        and detail.get("ResourceStatus") in {"UPDATE_COMPLETE", "CREATE_COMPLETE"}
        and isinstance(physical, str)
        and re.fullmatch("[a-z0-9]{1,32}", physical)
    )
    return physical


def preserve(session, cfn, live, previous, target, settings, *, executing=False):
    """Verify the current deployment and return the input for deterministic materialization."""
    before, after = _implicit(previous), _implicit(target)
    if not before and not after:
        return target
    _require(len(before) == len(after) == 1)
    old_id, old = before[0]
    new_id, new = after[0]
    if "StageDescription" not in new and not executing:
        # No creation-only settings on either side: keep the ordinary upgrade path.
        _require("StageDescription" not in old)
        return target
    stage = settings.get("Stage")
    api = old.get("RestApiId")
    _require(
        isinstance(stage, str)
        and re.fullmatch("[a-z][a-z0-9-]{0,17}", stage)
        and old.get("StageName") == new.get("StageName")
        and new.get("StageName") in (stage, {"Ref": "Stage"})
        and api == new.get("RestApiId")
        and isinstance(api, dict)
        and api.keys() == {"Ref"}
        and isinstance(api["Ref"], str)
        and settings.get("XRayEnabled") in ("true", "false")
        and live.get("StackId")
    )
    tracing = settings["XRayEnabled"] == "true"
    for template, logical, props in ((previous, old_id, old), (target, new_id, new)):
        rest = template["Resources"].get(api["Ref"], {})
        _require(
            rest.get("Type") == _REST_API
            and "Condition" not in rest
            and "Condition" not in template["Resources"][logical]
        )
        _check_description(template, props, tracing)

    if executing:
        # Never execute a pre-fix change set. It must be prepared again.
        _require("StageDescription" not in new)
    stack = live["StackId"]
    rest_id = _physical(cfn, stack, api["Ref"], _REST_API)
    deployment = _physical(cfn, stack, old_id, _DEPLOYMENT)
    current = aws_client(session, "apigateway").get_stage(restApiId=rest_id, stageName=stage)
    _require(
        current.get("stageName") == stage
        and current.get("deploymentId") == deployment
        and current.get("tracingEnabled") is tracing
        and not current.get("canarySettings")
    )
    return update_source(target, settings)


def has_description(template):
    return any("StageDescription" in props for _, props in _implicit(template))


def update_source(target, settings):
    """Pure render step. Verify live ownership with preserve before submitting an update."""
    if not has_description(target):
        return target
    candidates = _implicit(target)
    _require(len(candidates) == 1 and settings.get("XRayEnabled") in ("true", "false"))
    new_id, props = candidates[0]
    _check_description(target, props, settings["XRayEnabled"] == "true")
    adjusted = deepcopy(target)
    del adjusted["Resources"][new_id]["Properties"]["StageDescription"]
    return adjusted


def activation_template(session, cfn, live, deployed, release, parameters):
    """Rebuild only the implicit-stage variant. The caller checks the entire generated template."""
    if has_description(release) and not has_description(deployed):
        return preserve(session, cfn, live, deployed, release, parameters)
    return release
