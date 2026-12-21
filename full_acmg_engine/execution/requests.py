"""Pure stored-assessment request validation shared by execution and batch storage."""
from ..errors import ContractError
from ..models import strings, text


VERSION = "execution-request-v1"


def normalize_request(request: dict) -> dict:
    allowed = {"config_id", "context_id", "assessment_ids", "complete", "operational_failures"}
    if type(request) is not dict or set(request) != allowed:
        raise ContractError("Unknown or missing execution request fields")
    for key in ("config_id", "context_id"):
        text(request[key], key)
    if type(request["assessment_ids"]) is not list or len(request["assessment_ids"]) > 1000:
        raise ContractError("Bounded assessment ID list required")
    if any(type(i) is not str or not i for i in request["assessment_ids"]):
        raise ContractError("Assessment IDs must be nonempty strings")
    if len(set(request["assessment_ids"])) != len(request["assessment_ids"]):
        raise ContractError("Duplicate assessment IDs")
    if type(request["complete"]) is not bool:
        raise ContractError("Explicit completeness boolean required")
    failures = strings(request["operational_failures"], "operational_failures")
    return dict(request, assessment_ids=sorted(request["assessment_ids"]),
                operational_failures=sorted(failures))
