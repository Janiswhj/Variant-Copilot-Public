"""UTF-8 ranking exports with escaped cells and exact-byte manifests."""
import csv
import hashlib
import html
import io
import re

from ..errors import ContractError
from ..serialization import canonical_json, freeze


def render_linked(report, format: str = "json"):
    combined = report["schema_version"] == "combined-report-v1"
    fields = (("record", "kind", "links", "details") if combined else
              ("record", "score", "phase", "unknown_components", "classification_overlap", "project_results"))
    if not combined and any("inheritance_construction" in row for row in report["rows"]):
        fields += ("inheritance_construction",)
    if report["privacy"] == "local-identifiers-included":
        fields += ("local_id",) if combined else ("candidate",)

    def cell(value):
        return value if isinstance(value, str) else canonical_json(value)

    if format == "json":
        body = canonical_json(report)
    elif format == "tsv":
        stream = io.StringIO(newline="")
        writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
        writer.writerow(fields)
        for row in report["rows"]:
            values = [cell(row[field]) for field in fields]
            writer.writerow(["'" + v if v.lstrip().startswith(("=", "+", "-", "@")) or
                             v.startswith(("\t", "\r", "\n")) else v for v in values])
        body = stream.getvalue()
    elif format == "html":
        if combined:
            refs = {row["record"] for row in report["rows"]}
            if (len(refs) != len(report["rows"]) or any(not re.fullmatch(r"r[1-9][0-9]*", ref) for ref in refs)
                    or any(link not in refs for row in report["rows"] for link in row["links"])):
                raise ContractError("Invalid report-local links")
        body = ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>Research ranking report</title><style>'
                'body{font:14px system-ui;margin:24px;color:#222}table{border-collapse:collapse;width:100%}'
                'th,td{border:1px solid #ccc;padding:8px;text-align:left;vertical-align:top;overflow-wrap:anywhere}'
                'th{background:#eee}a{color:#075c42}tr:target{background:#edf7ee}'
                '</style></head><body><h1>Research only</h1>'
                '<p>Clinical validity not established. Ranking does not change classification.</p>')
        body += '<p>Scope: ' + ('Retained ranking and interpretation ancestors' if combined else 'Retained ranking') + '</p>'
        body += '<table><thead><tr>' + ''.join('<th>' + html.escape(f) + '</th>' for f in fields) + '</tr></thead><tbody>'
        for row in report["rows"]:
            body += '<tr' + (' id="' + row["record"] + '"' if combined else '') + '>'
            for field in fields:
                value = (' '.join('<a href="#' + ref + '">' + ref + '</a>' for ref in row[field])
                         if combined and field == "links" else html.escape(cell(row[field])))
                body += '<td>' + value + '</td>'
            body += '</tr>'
        body += '</tbody></table></body></html>'
    else:
        raise ContractError("Unsupported report format")
    data = body.encode("utf-8")
    return data, freeze(dict(format=format, sha256=hashlib.sha256(data).hexdigest(), bytes=len(data),
                             rows=report["output_rows"],
                             report_sha256=hashlib.sha256(canonical_json(report).encode("utf-8")).hexdigest()))
