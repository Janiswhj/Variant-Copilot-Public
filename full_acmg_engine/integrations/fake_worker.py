"""Standalone synthetic fixture: no scientific rules, network or project imports."""

import json
import sys
import time


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "success"
    request = json.load(sys.stdin)
    if mode == "timeout":
        time.sleep(10)
    if mode == "nonzero":
        sys.stderr.write("synthetic diagnostic (not retained as a raw log)")
        return 7
    if mode == "oversized":
        sys.stdout.write("x" * 200000)
        return 0
    if mode == "malformed":
        sys.stdout.write("not-json")
        return 0
    rows = [{"context_token": c["context_token"], "allele_token": c["allele_token"],
             "raw_classification": "FAKE_UNCLASSIFIED",
             "assessments": {"PS1": {"state": "NOT_EVALUATED", "strength": "NONE"}}}
            for c in request["contexts"]]
    if mode == "partial":
        rows = rows[:-1]
    if mode == "duplicate" and rows:
        rows.append(rows[0])
    if mode == "wrong-context" and rows:
        rows[0]["context_token"] = "unrequested"
    if mode == "wrong-allele" and rows:
        rows[0]["allele_token"] = "unrequested"
    if mode == "bad-strength" and rows:
        rows[0]["assessments"]["PS1"] = {"state": "MET", "strength": "VERY_STRONG"}
    if mode == "prohibited-raw" and rows:
        rows[0]["assessments"] = {"PP5": {"state": "MET", "strength": "SUPPORTING"}}
    result = {"schema_version": "provider-json-v1", "provider_id": "project-fake",
              "provider_version": "1", "results": rows}
    json.dump(result, sys.stdout, allow_nan=False, sort_keys=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
