"""Strict JSON configuration for the foundation, independent of the legacy CLI."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Tuple

from .errors import ConfigurationError, ContractError
from .models import PolicyRef, ReferenceIdentity
from .serialization import stable_id


@dataclass(frozen=True)
class FoundationConfig:
    schema_version: str
    reference: ReferenceIdentity
    selected_policies: Tuple[PolicyRef, ...]
    combiner: PolicyRef
    network_mode: str = "offline"
    workers: int = 1

    def __post_init__(self) -> None:
        if self.schema_version != "foundation-config-v1":
            raise ConfigurationError("Unsupported configuration schema")
        if not isinstance(self.reference, ReferenceIdentity) or self.reference.assembly != "GRCh38":
            raise ConfigurationError("Foundation workflow requires explicit GRCh38 reference")
        if (type(self.selected_policies) not in (list, tuple) or not self.selected_policies
                or any(not isinstance(p, PolicyRef) for p in self.selected_policies)):
            raise ConfigurationError("Select explicit policy versions")
        if len(set(self.selected_policies)) != len(self.selected_policies):
            raise ConfigurationError("Duplicate policy selections")
        object.__setattr__(self, "selected_policies", tuple(sorted(
            self.selected_policies, key=lambda p: (p.policy_id, p.version))))
        if not isinstance(self.combiner, PolicyRef):
            raise ConfigurationError("Select an explicit combining policy")
        if self.network_mode != "offline":
            raise ConfigurationError("Network execution is not implemented by the foundation")
        if type(self.workers) is not int or self.workers != 1:
            raise ConfigurationError("Only one worker is supported by this contract version")

    @property
    def config_id(self) -> str:
        return stable_id("config-v1", self)

    @classmethod
    def from_mapping(cls, value: Mapping) -> "FoundationConfig":
        allowed = {"schema_version", "reference", "selected_policies",
                   "combiner", "network_mode", "workers"}
        required = {"schema_version", "reference", "selected_policies", "combiner"}
        try:
            if not isinstance(value, Mapping) or set(value) - allowed or not required <= set(value):
                raise ConfigurationError("Unknown or missing configuration fields")
            if type(value["selected_policies"]) not in (list, tuple):
                raise ConfigurationError("selected_policies must be an array")
            return cls(
                schema_version=value["schema_version"],
                reference=ReferenceIdentity(**value["reference"]),
                selected_policies=tuple(PolicyRef(**p) for p in value["selected_policies"]),
                combiner=PolicyRef(**value["combiner"]),
                network_mode=value.get("network_mode", "offline"),
                workers=value.get("workers", 1),
            )
        except (TypeError, KeyError, ContractError) as exc:
            raise ConfigurationError("Invalid configuration: " + str(exc)) from exc

    @classmethod
    def from_json(cls, source: str) -> "FoundationConfig":
        def unique_object(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ConfigurationError("Duplicate JSON key: " + key)
                result[key] = value
            return result

        def invalid_number(value):
            raise ConfigurationError("Nonfinite JSON number: " + value)

        try:
            value = json.loads(source, object_pairs_hook=unique_object,
                               parse_constant=invalid_number)
        except (TypeError, ValueError) as exc:
            raise ConfigurationError("Invalid JSON configuration: " + str(exc)) from exc
        return cls.from_mapping(value)
