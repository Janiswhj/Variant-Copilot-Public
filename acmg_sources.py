"""Read-only public evidence clients and durable response provenance.

No client assigns ACMG criteria. Network access is opt-in at lookup time.
"""

import csv
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import io
import json
import math
import os
from pathlib import Path
import random
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
import xml.etree.ElementTree as ET


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def sha256(body):
    return hashlib.sha256(body).hexdigest()


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def transport(spec, timeout):
    """Fixed provider endpoints only; do not forward credentials through redirects."""
    url = spec["url"]
    if spec.get("params"):
        url += "?" + urlencode(spec["params"])
    body = canonical(spec["json"]).encode() if "json" in spec else None
    headers = {"User-Agent": "LocalACMGCuration/2.1", "Accept": "application/json, application/xml, text/csv"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, data=body, headers=headers, method=spec["method"])
    try:
        response = build_opener(NoRedirect()).open(req, timeout=timeout)
    except HTTPError as exc:
        response = exc
    with response:
        payload = response.read(10 * 1024 * 1024 + 1)
        if len(payload) > 10 * 1024 * 1024:
            raise ValueError("Provider response exceeds 10 MiB limit")
        return response.code, {key.lower(): val for key, val in response.headers.items()}, payload


def require_keys(query, keys):
    if not isinstance(query, dict) or set(query) != set(keys):
        raise ValueError("Query must contain exactly: " + ", ".join(keys))


class ClinVarClient:
    name = "clinvar"
    parser_version = "clinvar-vcv-v1"
    min_interval = 0.35

    def request(self, query):
        require_keys(query, ["variation_id"])
        if not isinstance(query["variation_id"], str) or not re.fullmatch(r"[1-9][0-9]{0,11}", query["variation_id"]):
            raise ValueError("ClinVar variation_id must be a numeric identifier string")
        return {"method": "GET", "url": "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi",
                "params": {"db": "clinvar", "rettype": "vcv", "retmode": "xml",
                           "is_variationid": "true", "id": query["variation_id"]}}

    def parse(self, body, query):
        if b"<!ENTITY" in body.upper():
            raise ValueError("XML entity declarations are not accepted")
        root = ET.fromstring(body)
        if any(node.tag.lower() == "error" for node in root.iter()):
            raise ValueError("ClinVar returned an error")
        records = list(root.iter("VariationArchive"))
        if not records:
            raise ValueError("ClinVar response contains no VCV record; absence is not established")
        matches = [r for r in records if r.get("VariationID") == query["variation_id"]]
        if len(matches) != 1:
            raise ValueError("ClinVar response does not match requested Variation ID")
        record = matches[0]
        accession, version = record.get("Accession"), record.get("Version")
        if not accession or not version:
            raise ValueError("ClinVar record lacks accession/version")
        # Retain condition/submission distinctions in raw XML; summaries remain observations.
        observation = {"variation_id": query["variation_id"], "accession": accession,
                       "version": version, "record_name": record.get("VariationName"),
                       "review_statuses": [n.text for n in record.iter("ReviewStatus")],
                       "germline_classifications": [n.text for n in record.findall(".//GermlineClassification/Description")],
                       "legacy_classifications": [n.text for n in record.findall(".//ClinicalSignificance/Description")],
                       "conditions": [n.text for n in record.iter("ElementValue") if n.get("Type") == "Preferred"]}
        return "FOUND", [observation], accession + "." + version


class ClinGenClient:
    """ClinGen's official gene-disease validity CSV; filter locally by HGNC symbol.

    This is a gene-level source, not an ERepo variant assertion or dosage score.
    """
    name = "clingen"
    parser_version = "clingen-gene-validity-csv-v1"
    min_interval = 1.0

    def request(self, query):
        require_keys(query, ["gene"])
        if not isinstance(query["gene"], str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,50}", query["gene"]):
            raise ValueError("ClinGen query requires a gene symbol")
        return {"method": "GET", "url": "https://search.clinicalgenome.org/kb/gene-validity/download"}

    def parse(self, body, query):
        rows = csv.reader(io.StringIO(body.decode("utf-8-sig")))
        header, version, observations = None, None, []
        for row in rows:
            if not row:
                continue
            if row[0].startswith("FILE CREATED:"):
                version = row[0].split(":", 1)[1].strip()
            if row[0] == "GENE SYMBOL":
                header = row
                if not {"DISEASE ID (MONDO)", "CLASSIFICATION", "MOI"}.issubset(header):
                    raise ValueError("Unrecognized ClinGen CSV columns")
                continue
            if header is not None and row[0] == query["gene"]:
                if len(row) != len(header):
                    raise ValueError("Malformed ClinGen data row")
                observations.append(dict(zip(header, row)))
        if header is None or version is None:
            raise ValueError("ClinGen response lacks CSV header/release date")
        return "FOUND" if observations else "NOT_FOUND", observations, version


class GnomadClient:
    name = "gnomad"
    parser_version = "gnomad-variant-v1"
    min_interval = 6.1
    DATASETS = {"gnomad_r4": "GRCh38", "gnomad_r3": "GRCh38", "gnomad_r2_1": "GRCh37"}
    QUERY = """query Variant($variantId: String!, $datasetId: DatasetId!) {
      variant(variantId: $variantId, dataset: $datasetId) {
        variant_id reference_genome
        exome { ac an filters populations { id ac an } }
        genome { ac an filters populations { id ac an } }
      }
    }"""

    def request(self, query):
        require_keys(query, ["variant_id", "dataset", "genome_build"])
        if not isinstance(query["variant_id"], str) or not re.fullmatch(r"(?:[1-9]|1[0-9]|2[0-2]|X|Y|MT)-[1-9][0-9]*-[ACGTN]+-[ACGTN]+", query["variant_id"]):
            raise ValueError("gnomAD requires normalized CHROM-POS-REF-ALT")
        if self.DATASETS.get(query["dataset"]) != query["genome_build"] or query["dataset"] not in self.DATASETS:
            raise ValueError("gnomAD dataset and genome build do not match")
        return {"method": "POST", "url": "https://gnomad.broadinstitute.org/api",
                "json": {"query": self.QUERY, "variables": {"variantId": query["variant_id"], "datasetId": query["dataset"]}}}

    def parse(self, body, query):
        data = json.loads(body)
        if not isinstance(data, dict) or data.get("errors") or not isinstance(data.get("data"), dict) or "variant" not in data["data"]:
            raise ValueError("Invalid gnomAD GraphQL response")
        variant = data["data"]["variant"]
        if variant is None:
            return "NOT_FOUND", [], query["dataset"] + ":release-unspecified"
        if not isinstance(variant, dict) or variant.get("variant_id") != query["variant_id"] or variant.get("reference_genome") != query["genome_build"]:
            raise ValueError("gnomAD returned a different allele or genome build")
        observations = []
        for kind in ("exome", "genome"):
            if kind not in variant:
                raise ValueError("gnomAD response lacks requested fields")
            values = variant[kind]
            if values is None:
                continue
            if not isinstance(values, dict) or not {"ac", "an", "filters", "populations"}.issubset(values):
                raise ValueError("gnomAD response lacks frequency fields")
            def frequency(ac, an):
                if ac is None or an is None:
                    return None
                if type(ac) is not int or type(an) is not int or not 0 <= ac <= an:
                    raise ValueError("Invalid gnomAD allele counts")
                return ac / an if an else None
            observation = {"variant_id": query["variant_id"], "sequencing": kind,
                           "ac": values["ac"], "an": values["an"],
                           "af": frequency(values["ac"], values["an"]), "filters": values["filters"],
                           "populations": []}
            for pop in values["populations"] or []:
                observation["populations"].append(dict(pop, af=frequency(pop["ac"], pop["an"])))
            observations.append(observation)
        return "FOUND", observations, query["dataset"] + ":release-unspecified"


class EvidenceSources:
    """Use with an initialized SQLite connection, outside classification transactions."""
    def __init__(self, conn, clients=None, http=transport, timeout=20, retries=2,
                 ttl_seconds=86400, sleep=time.sleep, clock=time.monotonic):
        if not 0 < timeout <= 60 or type(retries) is not int or not 0 <= retries <= 5 or not math.isfinite(ttl_seconds) or ttl_seconds < 0:
            raise ValueError("Invalid timeout, retry count, or cache lifetime")
        self.conn = conn
        self.clients = clients if clients is not None else {
            c.name: c for c in (ClinVarClient(), ClinGenClient(), GnomadClient())}
        self.http, self.timeout, self.retries, self.ttl = http, timeout, retries, ttl_seconds
        self.sleep, self.clock, self.last = sleep, clock, {}

    def _identity(self, provider, query):
        if not isinstance(provider, str) or provider not in self.clients:
            raise ValueError("Unsupported evidence provider")
        client = self.clients[provider]
        spec = client.request(query)
        key = sha256(canonical([provider, client.parser_version, query, spec]).encode())
        return client, spec, key

    def get(self, retrieval_id):
        row = self.conn.execute("SELECT * FROM source_retrievals WHERE retrieval_id=?", (retrieval_id,)).fetchone()
        if row is None:
            raise ValueError("Source retrieval does not exist")
        result = dict(row)
        if row["payload_sha256"]:
            payload = self.conn.execute("SELECT body FROM source_payloads WHERE sha256=?", (row["payload_sha256"],)).fetchone()
            if payload is None or sha256(bytes(payload[0])) != row["payload_sha256"]:
                raise ValueError("Source response checksum mismatch")
        result["observations"] = [json.loads(r[0]) for r in self.conn.execute(
            "SELECT observation_json FROM source_observations WHERE retrieval_id=? ORDER BY observation_id", (retrieval_id,))]
        return result

    def lookup(self, provider, query, mode="offline", retrieval_id=None):
        if self.conn.in_transaction:
            raise ValueError("Fetch evidence outside a write transaction")
        if mode not in ("offline", "cached", "refresh", "reproduce"):
            raise ValueError("Unknown lookup mode")
        client, spec, key = self._identity(provider, query)
        if mode == "reproduce":
            result = self.get(retrieval_id)
            if result["cache_key"] != key:
                raise ValueError("Pinned source does not match query/parser version")
            return result
        if mode != "refresh":
            cached = self.conn.execute(
                "SELECT retrieval_id FROM source_retrievals WHERE cache_key=? "
                "AND status IN ('FOUND','NOT_FOUND') AND expires_at>? "
                "ORDER BY CASE origin WHEN 'LOCAL' THEN 0 ELSE 1 END, retrieval_id DESC LIMIT 1", (key, time.time()),
            ).fetchone()
            if cached:
                return self.get(cached[0])
        # An official complete ClinGen CSV can be reused across gene queries.
        if provider == "clingen" and mode in ("cached", "offline"):
            shared = self.conn.execute(
                "SELECT r.*, p.body FROM source_retrievals r JOIN source_payloads p ON p.sha256=r.payload_sha256 "
                "WHERE provider='clingen' AND parser_version=? AND status IN ('FOUND','NOT_FOUND') "
                "AND expires_at>? ORDER BY retrieval_id DESC LIMIT 1", (client.parser_version, time.time()),
            ).fetchone()
            if shared:
                if sha256(bytes(shared["body"])) != shared["payload_sha256"]:
                    raise ValueError("Source response checksum mismatch")
                return self._save(client, query, spec, key, shared["http_status"], json.loads(shared["headers_json"]),
                                  bytes(shared["body"]), shared["origin"], 0,
                                  fetched_at=shared["fetched_at"], expires_at=shared["expires_at"])
        if mode == "offline":
            return self._save(client, query, spec, key, None, {}, None, "OFFLINE_MISS", 0,
                              error="No unexpired local response", status="UNAVAILABLE")
        network_spec = json.loads(canonical(spec))
        secret = os.environ.get("NCBI_API_KEY", "") if provider == "clinvar" else ""
        if secret:
            network_spec["params"]["api_key"] = secret
        status_code, headers, body, error = None, {}, None, None
        for attempt in range(self.retries + 1):
            interval = client.min_interval
            delay = max(0, self.last.get(provider, -interval) + interval - self.clock())
            if delay:
                self.sleep(delay)
            self.last[provider] = self.clock()
            try:
                status_code, headers, body = self.http(network_spec, self.timeout)
                headers = {k.lower(): v for k, v in headers.items()}
                if body is not None and len(body) > 10 * 1024 * 1024:
                    raise ValueError("Provider response exceeds 10 MiB limit")
                if status_code not in (429, 500, 502, 503, 504):
                    break
                error = "Transient provider HTTP failure"
            except (URLError, TimeoutError, OSError, ValueError) as exc:
                status_code, headers, body = None, {}, None
                error = "Transport failure: " + type(exc).__name__
            if attempt < self.retries:
                wait = 2 ** attempt + random.uniform(0, 0.25)
                retry_after = headers.get("retry-after")
                if retry_after:
                    try:
                        wait = max(wait, float(retry_after))
                    except ValueError:
                        try:
                            wait = max(wait, parsedate_to_datetime(retry_after).timestamp() - time.time())
                        except (ValueError, TypeError, OverflowError):
                            pass
                if not math.isfinite(wait) or wait > 60:
                    break  # Defer rather than retry sooner than the provider requested.
                self.sleep(wait)
        if secret and body:
            body = body.replace(secret.encode(), b"[REDACTED]")
        return self._save(client, query, spec, key, status_code, headers, body, "NETWORK", attempt + 1,
                          error=error if status_code != 200 else None)

    def import_response(self, provider, query, path):
        """Pin an existing provider-format response for offline use."""
        if self.conn.in_transaction:
            raise ValueError("Import sources outside a write transaction")
        client, spec, key = self._identity(provider, query)
        with Path(path).open("rb") as handle:
            body = handle.read(10 * 1024 * 1024 + 1)
        if len(body) > 10 * 1024 * 1024:
            raise ValueError("Source response exceeds 10 MiB limit")
        return self._save(client, query, spec, key, 200, {}, body, "LOCAL", 0, expires_at=253402300799)

    def _save(self, client, query, spec, key, http_status, headers, body, origin, attempts,
              error=None, status=None, fetched_at=None, expires_at=None):
        observations, version = [], None
        if status is None:
            status = "UNAVAILABLE"
            if http_status == 200 and body is not None:
                try:
                    status, observations, version = client.parse(body, query)
                    canonical(observations)
                except (ValueError, TypeError, KeyError, AttributeError, ET.ParseError, UnicodeError):
                    status, observations = "INVALID_RESPONSE", []
                    error = "Provider response failed schema or identity validation"
            else:
                error = error or "Provider HTTP request unsuccessful"
        payload_hash = sha256(body) if body is not None else None
        safe_headers = {k: v for k, v in headers.items() if k in ("content-type", "etag", "last-modified", "retry-after")}
        with self.conn:
            if body is not None:
                self.conn.execute("INSERT OR IGNORE INTO source_payloads(sha256,body) VALUES (?,?)", (payload_hash, body))
            cursor = self.conn.execute(
                "INSERT INTO source_retrievals(provider,cache_key,query_json,request_json,fetched_at,expires_at,status,"
                "http_status,headers_json,payload_sha256,parser_version,dataset_version,attempts,origin,error) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (client.name, key, canonical(query), canonical(spec), fetched_at or datetime.now(timezone.utc).isoformat(),
                 expires_at if expires_at is not None else time.time() + self.ttl, status, http_status,
                 canonical(safe_headers), payload_hash, client.parser_version, version, attempts, origin, error),
            )
            retrieval_id = cursor.lastrowid
            self.conn.executemany("INSERT INTO source_observations(retrieval_id,observation_json) VALUES (?,?)",
                                  [(retrieval_id, canonical(obs)) for obs in observations])
        return self.get(retrieval_id)
