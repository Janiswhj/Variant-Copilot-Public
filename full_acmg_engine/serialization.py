"""Versioned, deterministic JSON identities, not a database or signing scheme."""

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any

from .errors import ContractError


def freeze(value: Any) -> Any:
    """Copy JSON-shaped metadata into deeply immutable containers."""
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if isinstance(value, Mapping):
        if any(type(key) is not str for key in value):
            raise ContractError("Metadata keys must be strings")
        return MappingProxyType({key: freeze(item) for key, item in value.items()})
    if type(value) in (list, tuple):
        return tuple(freeze(item) for item in value)
    raise ContractError("Expected finite JSON data")


def primitive(value: Any) -> Any:
    if isinstance(value, Enum):
        return primitive(value.value)
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: primitive(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Mapping):
        if any(type(key) is not str for key in value):
            raise ContractError("Object keys must be strings")
        return {key: primitive(item) for key, item in value.items()}
    if type(value) in (list, tuple):
        return [primitive(item) for item in value]
    return freeze(value)


def canonical_json(value: Any) -> str:
    return json.dumps(primitive(value), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False)


def stable_id(namespace: str, value: Any) -> str:
    if type(namespace) is not str or not namespace.strip():
        raise ContractError("Identity namespace must be nonempty")
    payload = canonical_json({"format": "foundation-json-v1",
                              "namespace": namespace, "value": value})
    return namespace + ":" + hashlib.sha256(payload.encode("utf-8")).hexdigest()
