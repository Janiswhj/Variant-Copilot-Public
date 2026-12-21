"""Bounded trusted-process boundary and strict neutral response contract.

The neutral JSON contract is project-defined, not an assumed AAVC output schema.
Raw diagnostics are deliberately not retained. Real providers remain gated.
"""

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Optional, Sequence, Tuple
from uuid import uuid4

from ..errors import ContractError
from ..interfaces import SourceResult
from ..models import (Allele, InterpretationContext, Strength, metadata, strings, text, digest)
from ..policies import CapabilityManifest
from ..serialization import canonical_json, stable_id


class ProviderOutputError(ValueError):
    """Output failed the declared contract; no partial source results accepted."""


def _sha(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _file_hash(path: str) -> str:
    result = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


@dataclass(frozen=True)
class ProviderSpec:
    capabilities: CapabilityManifest
    argv: Tuple[str, ...]
    file_sha256: Mapping
    review_reference: str
    raw_classes: Tuple[str, ...]
    timeout_seconds: float = 5.0
    max_output_bytes: int = 1024 * 1024

    def __post_init__(self) -> None:
        if not isinstance(self.capabilities, CapabilityManifest):
            raise ContractError("Explicit capabilities required")
        if "prepared_alleles" not in self.capabilities.input_modes:
            raise ContractError("Provider must declare prepared_alleles input")
        if type(self.argv) not in (tuple, list) or not self.argv:
            raise ContractError("Explicit argument-list command required")
        for value in self.argv:
            text(value, "argument")
        object.__setattr__(self, "argv", tuple(self.argv))
        if not Path(self.argv[0]).is_absolute():
            raise ContractError("Executable must be an absolute path")
        object.__setattr__(self, "file_sha256", metadata(self.file_sha256))
        if self.argv[0] not in self.file_sha256:
            raise ContractError("Executable checksum required")
        for path, sha in self.file_sha256.items():
            if not Path(path).is_absolute():
                raise ContractError("Pinned file paths must be absolute")
            digest(sha)
        text(self.review_reference, "review_reference")
        object.__setattr__(self, "raw_classes", strings(self.raw_classes, "raw_classes"))
        if not self.raw_classes:
            raise ContractError("Explicit raw classification vocabulary required")
        if (type(self.timeout_seconds) not in (int, float) or not math.isfinite(self.timeout_seconds)
                or not 0 < self.timeout_seconds <= 60):
            raise ContractError("Timeout must be finite and between zero and 60 seconds")
        if type(self.max_output_bytes) is not int or not 0 < self.max_output_bytes <= 10 * 1024 * 1024:
            raise ContractError("Output retention limit must be between 1 byte and 10 MiB")


def _strict_json(body: bytes):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ProviderOutputError("DUPLICATE_JSON_KEY")
            result[key] = value
        return result

    def invalid(value):
        raise ProviderOutputError("NONFINITE_JSON")

    try:
        return json.loads(body.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ProviderOutputError("INVALID_JSON") from exc


def parse_output(body: bytes, spec: ProviderSpec, expected: Mapping):
    """Return validated raw rows. Both cardinalities require exactly each requested context."""
    data = _strict_json(body)
    if not isinstance(data, dict) or set(data) != {"schema_version", "provider_id", "provider_version", "results"}:
        raise ProviderOutputError("INVALID_ENVELOPE")
    capability = spec.capabilities
    if (data["schema_version"] != "provider-json-v1" or data["provider_id"] != capability.component_id
            or data["provider_version"] != capability.version or type(data["results"]) is not list):
        raise ProviderOutputError("PROVIDER_OR_SCHEMA_MISMATCH")
    seen = set()
    for row in data["results"]:
        if not isinstance(row, dict) or set(row) != {"context_token", "allele_token", "raw_classification", "assessments"}:
            raise ProviderOutputError("INVALID_RESULT")
        token = row["context_token"]
        if type(token) is not str or token not in expected or token in seen:
            raise ProviderOutputError("UNREQUESTED_OR_DUPLICATE_CONTEXT")
        seen.add(token)
        if row["allele_token"] != expected[token]["allele_token"]:
            raise ProviderOutputError("ALLELE_MISMATCH")
        if row["raw_classification"] not in spec.raw_classes or type(row["assessments"]) is not dict:
            raise ProviderOutputError("INVALID_CLASSIFICATION_OR_ASSESSMENTS")
        for code, assessment in row["assessments"].items():
            if code not in capability.strengths or not isinstance(assessment, dict) or set(assessment) != {"state", "strength"}:
                raise ProviderOutputError("UNDECLARED_CRITERION_OR_SCHEMA")
            if assessment["state"] not in ("MET", "NOT_MET", "NOT_EVALUATED", "INAPPLICABLE"):
                raise ProviderOutputError("UNKNOWN_ASSESSMENT_STATE")
            try:
                strength = Strength(assessment["strength"])
            except (TypeError, ValueError):
                raise ProviderOutputError("UNKNOWN_STRENGTH") from None
            if assessment["state"] == "MET":
                if strength not in capability.strengths[code]:
                    raise ProviderOutputError("UNDECLARED_STRENGTH")
            elif strength != Strength.NONE:
                raise ProviderOutputError("NONMET_WITH_STRENGTH")
    if seen != set(expected):
        raise ProviderOutputError("PARTIAL_OUTPUT")
    return data["results"]


def _request(alleles: Sequence[Allele], contexts: Sequence[InterpretationContext]):
    if not alleles or not contexts or len(alleles) > 1000 or len(contexts) > 1000:
        raise ContractError("Explicit batch of 1-1000 alleles/contexts required")
    if any(not isinstance(a, Allele) for a in alleles) or any(not isinstance(c, InterpretationContext) for c in contexts):
        raise ContractError("Typed alleles and contexts required")
    ordered_alleles = sorted(alleles, key=lambda a: a.allele_id)
    ordered_contexts = sorted(contexts, key=lambda c: c.context_id)
    by_id = {a.allele_id: ("a" + str(i), a) for i, a in enumerate(ordered_alleles)}
    if len(by_id) != len(alleles) or len({c.context_id for c in contexts}) != len(contexts):
        raise ContractError("Duplicate allele/context input")
    if {c.allele_id for c in contexts} != set(by_id):
        raise ContractError("Allele/context inputs do not reconcile")
    request = {"schema_version": "provider-json-v1", "alleles": [], "contexts": []}
    expected = {}
    for token, allele in by_id.values():
        request["alleles"].append({"allele_token": token, "assembly": allele.reference.assembly,
                                  "contig": allele.contig, "position": allele.position,
                                  "ref": allele.ref, "alt": allele.alt})
    for i, context in enumerate(ordered_contexts):
        token = "c" + str(i)
        allele_token = by_id[context.allele_id][0]
        expected[token] = {"context_id": context.context_id, "allele_token": allele_token}
        # Do not send scope/sample/family identifiers, PED, HPO or local context IDs.
        request["contexts"].append({"context_token": token, "allele_token": allele_token,
                                    "gene": context.gene, "transcript": context.transcript,
                                    "transcript_version": context.transcript_version, "disease": context.disease})
    encoded = canonical_json(request).encode("utf-8")
    if len(encoded) > 1024 * 1024:
        raise ContractError("Provider request exceeds 1 MiB")
    return encoded, expected


def _execute(spec: ProviderSpec, request: bytes):
    """Trusted direct child only; retained output is bounded, not an OS sandbox."""
    with tempfile.TemporaryDirectory(prefix="acmg-provider-") as work:
        environment = {"TEMP": work, "TMP": work, "HOME": work, "USERPROFILE": work,
                       "PYTHONNOUSERSITE": "1", "PYTHONIOENCODING": "utf-8"}
        if os.name == "nt" and "SystemRoot" in os.environ:
            environment["SystemRoot"] = os.environ["SystemRoot"]
        with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            stdin.write(request)
            stdin.seek(0)
            started = time.monotonic()
            process = subprocess.Popen(list(spec.argv), stdin=stdin, stdout=stdout, stderr=stderr,
                                       cwd=work, env=environment, shell=False,
                                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            reason = None
            try:
                while process.poll() is None:
                    if time.monotonic() - started > spec.timeout_seconds:
                        reason = "TIMEOUT"
                        break
                    if max(os.fstat(stdout.fileno()).st_size, os.fstat(stderr.fileno()).st_size) > spec.max_output_bytes:
                        reason = "OUTPUT_LIMIT"
                        break
                    time.sleep(0.01)
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
            sizes = (os.fstat(stdout.fileno()).st_size, os.fstat(stderr.fileno()).st_size)
            if reason is None and max(sizes) > spec.max_output_bytes:
                reason = "OUTPUT_LIMIT"
            if reason is None and process.returncode:
                reason = "PROCESS_FAILED"
            stdout.seek(0)
            body = stdout.read(spec.max_output_bytes) if reason is None else None
            return reason, process.returncode, sizes, body


class SubprocessProvider:
    def __init__(self, repository, spec: ProviderSpec):
        if not isinstance(spec, ProviderSpec):
            raise ContractError("ProviderSpec required")
        self.repository, self.spec = repository, spec

    def capabilities(self) -> CapabilityManifest:
        return self.spec.capabilities

    def healthcheck(self) -> str:
        # Real-provider activation cannot be enabled by a boolean or a renamed tool.
        worker = str(Path(__file__).with_name("fake_worker.py").resolve())
        if (self.spec.capabilities.component_id != "project-fake" or self.spec.capabilities.version != "1"
                or len(self.spec.argv) != 4 or self.spec.argv[:3] != (sys.executable, "-I", worker)
                or set(self.spec.file_sha256) != {sys.executable, worker}):
            return "PROVISIONING_REQUIRED"
        try:
            for path, checksum in self.spec.file_sha256.items():
                if _file_hash(path) != checksum:
                    return "PIN_MISMATCH"
        except OSError:
            return "INSTALLATION_UNAVAILABLE"
        return "READY"

    def run(self, alleles: Sequence[Allele], contexts: Sequence[InterpretationContext]):
        if self.repository.conn.in_transaction:
            raise ContractError("Run providers outside database write transactions")
        request, expected = _request(alleles, contexts)
        # Fail before launching if the local context/allele association is unavailable.
        for model in (*alleles, *contexts):
            key = model.allele_id if isinstance(model, Allele) else model.context_id
            if canonical_json(self.repository.get(key)) != canonical_json(model):
                raise ContractError("Provider input differs from stored contract")
        status = self.healthcheck()
        reason, returncode, sizes, body = (None, None, (0, 0), None)
        rows = []
        if status == "READY":
            try:
                reason, returncode, sizes, body = _execute(self.spec, request)
            except OSError:
                reason = "LAUNCH_FAILED"
            status = reason or "SUCCESS"
            if status == "SUCCESS":
                try:
                    rows = parse_output(body, self.spec, expected)
                except ProviderOutputError as exc:
                    status, reason = "INVALID_OUTPUT", str(exc)
                    body = None
        else:
            reason = status
        manifest = canonical_json(self.spec).encode("utf-8")
        artifacts = (_sha(request), _sha(manifest)) + ((_sha(body),) if body is not None else ())
        results = []
        for row in rows:
            context_id = expected[row["context_token"]]["context_id"]
            key = stable_id("source-result-v1", [context_id, artifacts, row])
            results.append(SourceResult(key, context_id, self.spec.capabilities.component_id,
                                        row["raw_classification"], row["assessments"], artifacts))
        receipt = {"adapter_version": "external-adapter-v1", "provider_id": self.spec.capabilities.component_id,
                   "status": status, "reason": reason, "returncode": returncode,
                   "stdout_bytes": sizes[0], "stderr_bytes": sizes[1], "stdout_retained": body is not None,
                   "stderr_retained": False, "context_map": expected}
        attempt = "provider-attempt:" + uuid4().hex
        self.repository.save_provider_attempt(attempt, request, manifest, receipt, body, results)
        return self.repository.provider_attempt(attempt)

    def evaluate(self, alleles: Sequence[Allele], contexts: Sequence[InterpretationContext]) -> Sequence[SourceResult]:
        outcome = self.run(alleles, contexts)
        if outcome["receipt"]["status"] != "SUCCESS":
            raise ProviderOutputError(outcome["attempt_id"] + ": " + outcome["receipt"]["status"])
        return tuple(SourceResult(**self.repository.get(key)) for key in outcome["result_ids"])


class FakeProvider(SubprocessProvider):
    """Deterministic synthetic output; NOT_EVALUATED is not a scientific conclusion."""
    def __init__(self, repository, mode="success", timeout_seconds=5.0, max_output_bytes=1024 * 1024):
        if mode not in ("success", "timeout", "nonzero", "oversized", "malformed", "partial", "duplicate",
                        "wrong-context", "wrong-allele", "bad-strength", "prohibited-raw"):
            raise ContractError("Unknown synthetic provider mode")
        worker = str(Path(__file__).with_name("fake_worker.py").resolve())
        capability = CapabilityManifest("project-fake", "1", {"PS1": (Strength.STRONG,),
                                        "PP5": (Strength.SUPPORTING,)}, ("prepared_alleles",),
                                        "many_contexts_per_allele", {"purpose": "synthetic contract tests only"})
        spec = ProviderSpec(capability, (sys.executable, "-I", worker),
                            {sys.executable: _file_hash(sys.executable), worker: _file_hash(worker)},
                            "project-owned synthetic fixture; not real-provider permission", ("FAKE_UNCLASSIFIED",),
                            timeout_seconds, max_output_bytes)
        # The immutable command includes only a fixed, validated test-mode argument.
        from dataclasses import replace
        super().__init__(repository, replace(spec, argv=spec.argv + (mode,)))
