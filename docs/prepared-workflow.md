# Prepared workflow v1

Use `variant-copilot run-prepared` with a database and a JSON request. See the
[complete command sequence](guided-synthetic-trial.md) and
[example request](../examples/workflow_request.json). The demo contains synthetic
policies, approvals and thresholds. Do not apply them to research participants.

## Prepare the input

Provide prepared CSV, TSV, read-only SQLite, VCF or VCF.gz. The optional VCF
parser reads evidence already present in the file. No BAM, automatic annotation,
left-alignment, liftover, transcript choice or frequency thresholding is supplied.

For coordinate inputs supply an explicit genome build. Use 1-based positions
for prepared chromosome and position fields and VCF POS. Keep the exact contig
name, reference and alternate allele. Verify REF and normalization upstream.
Record the transcript version and why MANE Select or another transcript was
used. If gnomAD filtering frequencies such as FAF95 informed an assessment,
retain the dataset version, allele, population, field and rationale upstream.
An unavailable frequency does not establish absence.

The request resolves `input_path` relative to the request file. Keep the mapping
and source together. `ingestion.context_by_locator` binds each input to its
assay, genotype and context. The CSV example uses line locators starting at
`line:2` after the header. For multiallelic VCF preserve sample identity, ALT
index and genotype. Use per-ALT evidence with the expected cardinality.
Ambiguous records require investigation. Do not broadcast one decision across
different contexts. See the [adapter tests](../tests/test_ingest.py).

## Supply the decisions

- `config`, `profiles` and `qc_profile` must agree on the selected policy and
  reference. These are reviewed configuration, separate from variant data.
- `rows` uses the same locators as ingestion. QC includes alternate count,
  callability, depth, genotype quality and filter status. Unknown values remain
  unknown. Missing or failed prerequisites can prevent a tier.
- `fact_groups` links criteria to observations. A shared row-level fact cannot
  be counted as independent evidence twice. Distinct labels require an
  independent justification.
- `decisions` records reviewer decisions with rationale or explicitly allowed
  policy authorizations. No approval is assumed. Retain `NOT_MET` separately
  from `NOT_EVALUATED`. A met criterion requires an explicit supported strength.

Inspect the entire disposition ledger, including rejections, review cases,
non-carried alleles and operational failures where present. A completed command
does not imply every record received a tier. See [combining](combining.md) and
[replay](recovery-replay.md).
