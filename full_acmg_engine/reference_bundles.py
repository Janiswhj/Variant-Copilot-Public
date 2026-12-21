"""Bounded local reference bundles; no scientific adoption or workflow execution."""
from contextlib import contextmanager
from dataclasses import dataclass
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import zlib
from typing import Mapping, Tuple
from uuid import uuid4

from .errors import ContractError
from .models import ReferenceIdentity
from .serialization import canonical_json

SCHEMA = "local-reference-bundle-v1"
MAX_MANIFEST = 1024 * 1024
MAX_PLAIN_FASTA = 256 * 1024 * 1024
MAX_BUNDLE = 512 * 1024 * 1024
MAX_LINE = 1024 * 1024
CHUNK = 1024 * 1024
ROLES = frozenset(("plain_fasta", "original_compressed_fasta", "annotation_gff",
                   "alignment_bam", "alignment_bai", "source_metadata", "adoption_evidence"))


class BundleError(ContractError):
    """Invalid, unavailable or changed local reference bundle."""
    code = "INVALID_REFERENCE_BUNDLE"


@dataclass(frozen=True)
class BundleObject:
    role: str
    bytes: int
    sha256: str


@dataclass(frozen=True)
class BundleManifest:
    body: bytes
    bundle_id: str
    reference: ReferenceIdentity
    contig: str
    contig_length: int
    objects: Tuple[BundleObject, ...]

    def object_for(self, role: str) -> BundleObject:
        for item in self.objects:
            if item.role == role:
                return item
        raise BundleError("Unknown object role")


@dataclass(frozen=True)
class ResolvedBundle:
    """Verified at resolution time, not a lifetime file lock or approval token."""
    manifest: BundleManifest
    directory: Path

    def path_for(self, role: str) -> Path:
        return self.directory / "objects" / self.manifest.object_for(role).sha256


def _require(condition, reason: str) -> None:
    if not condition:
        raise BundleError(reason)


def _digest(value) -> None:
    _require(type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None,
             "Lowercase SHA-256 required")


def _text(value) -> None:
    _require(type(value) is str and 0 < len(value) <= 128 and value.strip() == value
             and all(32 < ord(c) < 127 for c in value), "Bounded explicit identifier required")


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, "Duplicate JSON key")
        result[key] = value
    return result


def parse_manifest(body: bytes) -> BundleManifest:
    """Require canonical bytes and complete bounded roles; labels are assertions."""
    _require(type(body) is bytes and 0 < len(body) <= MAX_MANIFEST, "Manifest byte limit")
    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_pairs)
        _require(type(data) is dict and set(data) == {
            "schema", "reference_identity", "transcript", "annotation_alignment_release",
            "objects", "adoption_evidence_sha256", "source_derivations"}, "Exact manifest contract required")
        _require(data["schema"] == SCHEMA, "Unsupported bundle schema")
        _require(canonical_json(data).encode("utf-8") == body, "Canonical JSON bytes required")
        identity = data["reference_identity"]
        _require(type(identity) is dict and set(identity) == {
            "assembly", "assembly_accession", "contig", "contig_length", "fasta_sha256"},
            "Exact reference identity required")
        _require(identity["assembly"] == "GRCh38", "Only explicit GRCh38 supported")
        for key in ("assembly_accession", "contig"):
            _text(identity[key])
        _digest(identity["fasta_sha256"])
        _require(type(identity["contig_length"]) is int and
                 0 < identity["contig_length"] <= MAX_PLAIN_FASTA, "Invalid contig length")
        _text(data["transcript"])
        _text(data["annotation_alignment_release"])
        _require(type(data["objects"]) is list and len(data["objects"]) == len(ROLES),
                 "Seven distinct resource roles required")
        objects = []
        for item in data["objects"]:
            _require(type(item) is dict and set(item) == {"role", "bytes", "sha256"}, "Exact object contract required")
            _require(type(item["role"]) is str and item["role"] in ROLES, "Unsupported object role")
            _require(type(item["bytes"]) is int and 0 < item["bytes"] <= MAX_BUNDLE, "Invalid object byte count")
            _digest(item["sha256"])
            objects.append(BundleObject(**item))
        _require({o.role for o in objects} == ROLES, "Duplicate or missing role")
        _require(len({o.sha256 for o in objects}) == len(objects), "Distinct retained objects required")
        _require([o.role for o in objects] == sorted(ROLES), "Objects must be sorted by role")
        _require(sum(o.bytes for o in objects) <= MAX_BUNDLE, "Total bundle byte limit")
        by_role = {o.role: o for o in objects}
        plain = by_role["plain_fasta"]
        _require(plain.bytes <= MAX_PLAIN_FASTA, "Plain FASTA byte limit")
        _require(plain.sha256 == identity["fasta_sha256"], "FASTA identity mismatch")
        _require(data["adoption_evidence_sha256"] == by_role["adoption_evidence"].sha256,
                 "Adoption evidence object mismatch")
        _require(data["source_derivations"] == [{
            "source_sha256": by_role["original_compressed_fasta"].sha256,
            "target_sha256": plain.sha256, "method": "gzip-decompress-v1"}],
            "Exact gzip derivation required")
        reference = ReferenceIdentity(identity["assembly"], identity["assembly_accession"], plain.sha256)
        return BundleManifest(body, hashlib.sha256(body).hexdigest(), reference,
                              identity["contig"], identity["contig_length"], tuple(objects))
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError) as error:
        if isinstance(error, BundleError):
            raise
        raise BundleError("Malformed bundle manifest") from error


def _no_links(path: Path) -> None:
    """Reject existing symlinks/junctions/reparse points, including ancestors."""
    for current in (path,) + tuple(path.parents):
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        _require(not stat.S_ISLNK(info.st_mode) and
                 not (getattr(info, "st_file_attributes", 0) & 0x400), "Linked store path not allowed")


def _root(path) -> Path:
    _require(isinstance(path, (str, os.PathLike)), "Explicit local store path required")
    if type(path) is str:
        _require(bool(path) and path.strip() == path, "Explicit nonempty store path required")
    path = Path(path).absolute()
    _require(".." not in path.parts, "Traversal in store root")
    _require(not path.drive.startswith("\\\\"), "UNC reference stores are outside local support")
    _no_links(path)
    return path


@contextmanager
def _read_file(path: Path):
    _no_links(path)
    _require(stat.S_ISREG(path.stat().st_mode), "Regular object file required")
    # On Windows prevent write/delete sharing for this verification handle.
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        import msvcrt
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        create = api.CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                           wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        create.restype = wintypes.HANDLE
        handle = create(str(path), 0x80000000, 1, None, 3, 0x08000000, None)
        if handle == ctypes.c_void_p(-1).value:
            raise BundleError("Cannot open verified object")
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            api.CloseHandle.argtypes = [wintypes.HANDLE]
            api.CloseHandle(handle)
            raise
    else:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        yield stream
        after = os.fstat(stream.fileno())
        _require((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) ==
                 (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns), "Object changed during read")


def _transfer(path: Path, item: BundleObject, target=None) -> None:
    digest, count = hashlib.sha256(), 0
    with _read_file(path) as source:
        while True:
            block = source.read(CHUNK)
            if not block:
                break
            count += len(block)
            _require(count <= item.bytes, "Object exceeds declared size")
            digest.update(block)
            if target is not None:
                target.write(block)
    _require(count == item.bytes and digest.hexdigest() == item.sha256, "Object hash or size mismatch")


def _validate_payloads(directory: Path, manifest: BundleManifest) -> None:
    """Check FASTA syntax/identity and actual gzip derivation, not scientific truth."""
    objects = directory / "objects"
    plain = manifest.object_for("plain_fasta")
    offset, headers = 0, []
    with _read_file(objects/plain.sha256) as stream:
        while True:
            raw = stream.readline(MAX_LINE + 1)
            if not raw:
                break
            _require(len(raw) <= MAX_LINE, "FASTA line limit")
            line = raw.rstrip(b"\r\n")
            if line.startswith(b">"):
                tokens = line[1:].split()
                _require(bool(tokens), "Empty FASTA identifier")
                headers.append(tokens[0].decode("ascii"))
                _require(headers == [manifest.contig], "Expected one exact FASTA contig")
            else:
                _require(bool(headers) and bool(line) and
                         all(c in b"ACGTRYSWKMBDHVNacgtryswkmbdhvn" for c in line), "Malformed FASTA")
                offset += len(line)
                _require(offset <= manifest.contig_length, "Contig length exceeds identity")
    _require(headers == [manifest.contig] and offset == manifest.contig_length, "Incomplete contig")
    compressed = manifest.object_for("original_compressed_fasta")
    digest, count = hashlib.sha256(), 0
    try:
        with _read_file(objects/compressed.sha256) as source, gzip.GzipFile(fileobj=source) as stream:
            while True:
                block = stream.read(CHUNK)
                if not block:
                    break
                count += len(block)
                _require(count <= plain.bytes, "Gzip expansion exceeds declared FASTA")
                digest.update(block)
    except (OSError, EOFError, zlib.error) as error:
        raise BundleError("Invalid compressed reference") from error
    _require(count == plain.bytes and digest.hexdigest() == plain.sha256, "Gzip derivation mismatch")


def _resolve_directory(directory: Path, bundle_id: str) -> ResolvedBundle:
    _no_links(directory)
    _require(directory.is_dir() and {p.name for p in directory.iterdir()} ==
             {"manifest.json", "READY", "objects"}, "Incomplete or unexpected bundle members")
    with _read_file(directory/"manifest.json") as stream:
        manifest = parse_manifest(stream.read(MAX_MANIFEST + 1))
    _require(manifest.bundle_id == bundle_id, "Bundle identity mismatch")
    with _read_file(directory/"READY") as stream:
        _require(stream.read(66) == (bundle_id + "\n").encode("ascii"), "Invalid publication marker")
    objects = directory/"objects"
    _no_links(objects)
    _require(objects.is_dir() and {p.name for p in objects.iterdir()} ==
             {o.sha256 for o in manifest.objects}, "Exact retained object inventory required")
    for item in manifest.objects:
        _transfer(objects/item.sha256, item)
    _validate_payloads(directory, manifest)
    # Ensure semantic reads did not race an ordinary change after initial hashing.
    for item in manifest.objects:
        _transfer(objects/item.sha256, item)
    return ResolvedBundle(manifest, directory)


def resolve_bundle(store_root, bundle_id: str) -> ResolvedBundle:
    """Read-only full verification on every call; no network or success cache."""
    _digest(bundle_id)
    root = _root(store_root)
    try:
        return _resolve_directory(root/"bundles"/bundle_id, bundle_id)
    except (OSError, UnicodeError) as error:
        raise BundleError("Reference bundle unavailable or malformed") from error


def import_bundle(store_root, body: bytes, sources: Mapping[str, Path]) -> ResolvedBundle:
    """One publisher, bounded staging, atomic READY-directory publication.

    Failed staging is intentionally retained. No automatic deletion or recovery
    of a stale publisher lock is performed. Publishing does not write a database.
    """
    manifest = parse_manifest(body)
    _require(isinstance(sources, Mapping) and set(sources) == ROLES, "Exact role-keyed local sources required")
    _require(all(isinstance(path, (str, os.PathLike)) for path in sources.values()), "Explicit local source paths required")
    root = _root(store_root)
    try:
        root.mkdir(parents=True, exist_ok=True)
        _no_links(root)
        for name in ("bundles", ".staging"):
            _no_links(root/name)
            (root/name).mkdir(exist_ok=True)
    except OSError as error:
        raise BundleError("Local reference store unavailable") from error
    lock = root/".publish.lock"
    try:
        publisher = lock.open("xb")
    except FileExistsError as error:
        raise BundleError("Publisher busy or stale lock; explicit recovery required") from error
    except OSError as error:
        raise BundleError("Cannot acquire publisher lock") from error
    lock_identity = os.fstat(publisher.fileno())
    try:
        with publisher:
            publisher.write(manifest.bundle_id.encode("ascii"))
            publisher.flush()
            os.fsync(publisher.fileno())
            final = root/"bundles"/manifest.bundle_id
            _no_links(final)
            if final.exists():
                return resolve_bundle(root, manifest.bundle_id)
            stage = root/".staging"/uuid4().hex
            stage.mkdir()
            (stage/"objects").mkdir()
            for item in manifest.objects:
                with (stage/"objects"/item.sha256).open("xb") as target:
                    _transfer(Path(sources[item.role]), item, target)
                    target.flush()
                    os.fsync(target.fileno())
            for name, content in (("manifest.json", body), ("READY", (manifest.bundle_id+"\n").encode("ascii"))):
                with (stage/name).open("xb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
            _resolve_directory(stage, manifest.bundle_id)
            _no_links(root/"bundles")
            _no_links(final)
            _require(not final.exists(), "Publication destination already exists")
            intended = root.resolve()
            for path in (stage, final):
                try:
                    path.resolve().relative_to(intended)
                except ValueError as error:
                    raise BundleError("Publication escaped intended store") from error
                _require(path.resolve() != intended, "Cannot move the store root")
            stage.rename(final)
            return resolve_bundle(root, manifest.bundle_id)
    except (OSError, UnicodeError) as error:
        raise BundleError("Bundle import failed; staging retained") from error
    finally:
        # Only the lock acquired by this invocation is removed, never bundle data.
        _no_links(lock)
        try:
            actual = lock.stat()
            _require((actual.st_dev, actual.st_ino) == (lock_identity.st_dev, lock_identity.st_ino),
                     "Publisher lock changed; explicit recovery required")
        except OSError as error:
            raise BundleError("Publisher lock lost; explicit recovery required") from error
        lock.unlink()
