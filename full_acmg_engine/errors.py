"""Stable failures at module boundaries."""


class ContractError(ValueError):
    code = "INVALID_CONTRACT"


class ConfigurationError(ContractError):
    code = "INVALID_CONFIGURATION"


class MissingPolicyError(ContractError):
    code = "MISSING_POLICY"


class PolicyConflictError(ContractError):
    code = "POLICY_CONFLICT"


class UnsupportedCapabilityError(ContractError):
    code = "UNSUPPORTED_CAPABILITY"
