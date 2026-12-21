"""Private operation-local reference snapshots and bounded SNV batch checking."""
from contextlib import ExitStack, contextmanager
import hashlib
import os
from pathlib import Path
import shutil
import stat
import tempfile
from typing import Callable, Optional, Tuple

from .models import Allele
from .normalize import ReferenceResult
from .reference_bundles import (BundleError, BundleManifest, CHUNK, MAX_LINE,
                                _no_links, _read_file, _require, _root, resolve_bundle)

VERSION = "reference-validation-v3"
MAX_RECORDS = 64
_TOKEN = object()


class ReferenceBatch:
    """Live operation access; extracted result values may be retained separately."""
    __slots__ = ("_bundle_id", "_results", "_active")

    def __init__(self, token, bundle_id: str, results: Tuple[ReferenceResult, ...]):
        _require(token is _TOKEN, "A verified reference operation is required")
        self._bundle_id, self._results, self._active = bundle_id, results, True

    @property
    def bundle_id(self) -> str:
        _require(self._active, "Reference operation is closed")
        return self._bundle_id

    @property
    def results(self) -> Tuple[ReferenceResult, ...]:
        _require(self._active, "Reference operation is closed")
        return self._results


def _cancelled(callback) -> None:
    if callback is not None:
        decision = callback()
        _require(type(decision) is bool, "Cancellation callback must return a Boolean")
        _require(not decision, "Reference operation cancelled")


def _windows_private(path: Path, directory: bool) -> None:
    """Set and read back a protected current-user-only DACL on a new temp path."""
    import ctypes as c
    from ctypes import wintypes as w
    adv, kernel = c.WinDLL("advapi32", use_last_error=True), c.WinDLL("kernel32", use_last_error=True)
    ptr = c.c_void_p
    adv.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, c.POINTER(w.HANDLE)]
    adv.OpenProcessToken.restype = w.BOOL
    adv.GetTokenInformation.argtypes = [w.HANDLE, c.c_int, ptr, w.DWORD, c.POINTER(w.DWORD)]
    adv.GetTokenInformation.restype = w.BOOL
    adv.ConvertSidToStringSidW.argtypes = [ptr, c.POINTER(w.LPWSTR)]
    adv.ConvertSidToStringSidW.restype = w.BOOL
    kernel.GetCurrentProcess.argtypes, kernel.GetCurrentProcess.restype = [], w.HANDLE
    kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [w.HANDLE], w.BOOL
    kernel.LocalFree.argtypes, kernel.LocalFree.restype = [ptr], ptr
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [w.LPCWSTR, w.DWORD, c.POINTER(ptr), c.POINTER(w.DWORD)]
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = w.BOOL
    adv.GetSecurityDescriptorDacl.argtypes = [ptr, c.POINTER(w.BOOL), c.POINTER(ptr), c.POINTER(w.BOOL)]
    adv.GetSecurityDescriptorDacl.restype = w.BOOL
    adv.SetNamedSecurityInfoW.argtypes = [w.LPWSTR, c.c_int, w.DWORD, ptr, ptr, ptr, ptr]
    adv.SetNamedSecurityInfoW.restype = w.DWORD
    adv.GetNamedSecurityInfoW.argtypes = [w.LPWSTR, c.c_int, w.DWORD, ptr, ptr, ptr, ptr, c.POINTER(ptr)]
    adv.GetNamedSecurityInfoW.restype = w.DWORD
    adv.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [ptr, w.DWORD, w.DWORD, c.POINTER(w.LPWSTR), c.POINTER(w.DWORD)]
    adv.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = w.BOOL

    def sddl(descriptor):
        result = w.LPWSTR()
        _require(bool(adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(descriptor, 1, 4, c.byref(result), None)),
                 "Cannot inspect private snapshot permissions")
        try:
            return result.value
        finally:
            kernel.LocalFree(c.cast(result, ptr))

    token, sid_string = w.HANDLE(), w.LPWSTR()
    _require(bool(adv.OpenProcessToken(kernel.GetCurrentProcess(), 8, c.byref(token))), "Cannot identify snapshot owner")
    try:
        needed = w.DWORD()
        adv.GetTokenInformation(token, 1, None, 0, c.byref(needed))
        _require(0 < needed.value <= 65536, "Cannot identify snapshot owner")
        buffer = c.create_string_buffer(needed.value)
        _require(bool(adv.GetTokenInformation(token, 1, buffer, needed.value, c.byref(needed))), "Cannot identify snapshot owner")
        sid = c.cast(buffer, c.POINTER(ptr))[0]
        _require(bool(adv.ConvertSidToStringSidW(sid, c.byref(sid_string))), "Cannot identify snapshot owner")
        owner = sid_string.value
    finally:
        if sid_string:
            kernel.LocalFree(c.cast(sid_string, ptr))
        kernel.CloseHandle(token)
    descriptor, actual = ptr(), ptr()
    flags = "OICI" if directory else ""
    _require(bool(adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        "D:P(A;" + flags + ";FA;;;" + owner + ")", 1, c.byref(descriptor), None)), "Cannot protect snapshot")
    try:
        present, defaulted, dacl = w.BOOL(), w.BOOL(), ptr()
        _require(bool(adv.GetSecurityDescriptorDacl(descriptor, c.byref(present), c.byref(dacl), c.byref(defaulted)))
                 and bool(present) and bool(dacl), "Snapshot DACL required")
        _require(adv.SetNamedSecurityInfoW(str(path), 1, 4 | 0x80000000, None, None, dacl, None) == 0,
                 "Cannot protect snapshot")
        _require(adv.GetNamedSecurityInfoW(str(path), 1, 4, None, None, None, None, c.byref(actual)) == 0,
                 "Cannot inspect snapshot protection")
        actual_flags, actual_aces = sddl(actual).split("(", 1)
        expected_aces = sddl(descriptor).split("(", 1)[1]
        _require(actual_flags.startswith("D:P") and actual_aces == expected_aces, "Snapshot is not owner-only")
    finally:
        if actual:
            kernel.LocalFree(actual)
        kernel.LocalFree(descriptor)


def _private_path(path: Path, directory: bool) -> None:
    _no_links(path)
    if os.name == "nt":
        _windows_private(path, directory)
    else:
        mode = 0o700 if directory else 0o600
        os.chmod(path, mode)
        info = path.stat()
        _require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == mode, "Private snapshot permissions required")


@contextmanager
def _workspace(work_root):
    base = _root(work_root if work_root is not None else tempfile.gettempdir())
    _require(base.is_dir(), "Existing private workspace parent required")
    intended = base.resolve()
    directory = Path(tempfile.mkdtemp(prefix="acmg-reference-", dir=str(base)))
    try:
        _private_path(directory, True)
        yield directory
    finally:
        # Refuse recursive cleanup if the newly created directory escaped/reparsed.
        _no_links(directory)
        try:
            directory.resolve().relative_to(intended)
        except ValueError as error:
            raise BundleError("Snapshot cleanup escaped workspace") from error
        _require(directory.resolve() != intended, "Cannot remove workspace parent")
        try:
            shutil.rmtree(str(directory))
        except OSError as error:
            raise BundleError("Cannot remove private snapshot") from error


def _copy_plain(source: Path, target: Path, manifest: BundleManifest, cancelled) -> None:
    item = manifest.object_for("plain_fasta")
    count, digest = 0, hashlib.sha256()
    with _read_file(source) as original, target.open("xb") as copy:
        while True:
            _cancelled(cancelled)
            block = original.read(CHUNK)
            if not block:
                break
            count += len(block)
            _require(count <= item.bytes, "Snapshot source grew")
            digest.update(block)
            copy.write(block)
        _require(count == item.bytes and digest.hexdigest() == item.sha256, "Snapshot source changed")
        copy.flush()
        os.fsync(copy.fileno())


def _scan(stream, manifest: BundleManifest, requests: Tuple[Allele, ...], cancelled) -> Tuple[ReferenceResult, ...]:
    """One complete hash/syntax scan for every position; no early usable result."""
    pending = sorted({a.position for a in requests if a.reference == manifest.reference and a.contig == manifest.contig})
    plain = manifest.object_for("plain_fasta")
    cursor, count, length, headers = 0, 0, 0, 0
    observed, digest = {}, hashlib.sha256()
    while True:
        _cancelled(cancelled)
        raw = stream.readline(MAX_LINE + 1)
        if not raw:
            break
        _require(len(raw) <= MAX_LINE, "Snapshot FASTA line limit")
        count += len(raw)
        _require(count <= plain.bytes, "Snapshot exceeds declared bytes")
        digest.update(raw)
        line = raw.rstrip(b"\r\n")
        if line.startswith(b">"):
            headers += 1
            tokens = line[1:].split()
            _require(headers == 1 and bool(tokens) and tokens[0].decode("ascii") == manifest.contig,
                     "Snapshot contig mismatch")
        else:
            _require(headers == 1 and bool(line) and
                     all(c in b"ACGTRYSWKMBDHVNacgtryswkmbdhvn" for c in line), "Malformed snapshot FASTA")
            end = length + len(line)
            while cursor < len(pending) and pending[cursor] <= end:
                position = pending[cursor]
                observed[position] = chr(line[position - length - 1]).upper()
                cursor += 1
            length = end
            _require(length <= manifest.contig_length, "Snapshot sequence exceeds declared length")
    _require(headers == 1 and length == manifest.contig_length and count == plain.bytes
             and digest.hexdigest() == plain.sha256, "Snapshot checksum or length mismatch")
    results = []
    for allele in requests:
        base, checksum = None, plain.sha256
        if allele.reference != manifest.reference:
            reason, checksum = "REFERENCE_IDENTITY_MISMATCH", None
        elif allele.contig != manifest.contig:
            reason = "CONTIG_NOT_FOUND"
        elif allele.position > length:
            reason = "REFERENCE_RANGE_ERROR"
        else:
            base = observed[allele.position]
            reason = ("AMBIGUOUS_REFERENCE_BASE" if base not in "ACGT" or allele.ref == "N"
                      else "REF_MATCH" if base == allele.ref else "REF_MISMATCH")
        results.append(ReferenceResult(allele, manifest.reference,
            "VALIDATED" if reason == "REF_MATCH" else "QUARANTINED", reason,
            allele if reason == "REF_MATCH" else None, base, checksum, VERSION))
    return tuple(results)


@contextmanager
def reference_snapshot(store_root, bundle_id: str, alleles, *, work_root=None,
                       cancelled: Optional[Callable[[], bool]] = None):
    """Fresh bundle verification, private locked copy and one <=64-SNV batch scan."""
    _require(type(alleles) in (list, tuple) and 0 < len(alleles) <= MAX_RECORDS, "One to 64 bounded requests required")
    requests = tuple(alleles)
    _require(all(isinstance(a, Allele) and len(a.ref) == len(a.alt) == 1 for a in requests), "Prepared SNVs required")
    _require(cancelled is None or callable(cancelled), "Cancellation callable required")
    _cancelled(cancelled)
    base = _root(work_root if work_root is not None else tempfile.gettempdir())
    store = _root(store_root)
    try:
        base.resolve().relative_to(store.resolve())
    except ValueError:
        pass
    else:
        raise BundleError("Private workspace must be outside the reference store")
    resolved = resolve_bundle(store_root, bundle_id)
    with ExitStack() as stack:
        try:
            directory = stack.enter_context(_workspace(base))
            _cancelled(cancelled)
            path = directory/"reference.fa"
            _copy_plain(resolved.path_for("plain_fasta"), path, resolved.manifest, cancelled)
            _private_path(path, False)
            stream = stack.enter_context(_read_file(path))
            results = _scan(stream, resolved.manifest, requests, cancelled)
        except (OSError, UnicodeError) as error:
            raise BundleError("Private reference operation failed") from error
        batch = ReferenceBatch(_TOKEN, bundle_id, results)
        try:
            yield batch
        finally:
            batch._active = False
