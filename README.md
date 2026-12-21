# Variant Copilot

Run an offline, prepared-evidence workflow and replay each decision from SQLite.
The installed command keeps a disposition for every input, including rejected
rows and records that need review.

[![Open synthetic trial in Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/Janiswhj/Variant-Copilot-Public/blob/main/notebooks/synthetic_vcf_trial.ipynb)

**For non-commercial research and education only.** Clinical diagnosis, reporting
and patient management are excluded. Read the [license](LICENSE) and
[third-party notices](THIRD_PARTY_NOTICES.md) before use.

## Try it with synthetic data

| Trial | What to do | Expected result |
| --- | --- | --- |
| [Browser notebook](notebooks/synthetic_vcf_trial.ipynb) | Open in Colab and choose **Runtime > Run all** | Two prepared VCF variants, one VUS and one Benign. Both print `replay MATCH`. |
| [Local CLI walkthrough](docs/guided-synthetic-trial.md) | Run the paired CSV and JSON request | Four rows accounted for, one classified, two for review and one rejected. Replay returns `MATCH`. |

The notebook downloads a [pinned ZIP](https://github.com/Janiswhj/Variant-Copilot-Public/blob/848cd822388c61103c3d9aa0dadc17227fea039e/notebooks/variant-copilot-colab-source.zip)
and checks the size, SHA-256 and seven filenames before extraction. If the
download fails, select the [matching local ZIP](notebooks/variant-copilot-colab-source.zip)
when prompted. A verification mismatch stops setup. Installation uses the
network. Classification uses offline evidence. Use only fictional inputs in
Colab and never supply credentials.

## Install the command

In a fresh virtual environment, choose one installation. For the published
[PyPI release](https://pypi.org/project/variant-copilot/0.1.0/) use

```sh
python -m pip install variant-copilot==0.1.0
variant-copilot --help
```

For the development checkout (`0.1.0.dev0`), run `python -m pip install .`
from this directory instead. Add the VCF parser with
`python -m pip install ".[vcf]"` for the checkout or
`python -m pip install "variant-copilot[vcf]==0.1.0"` for the published version.
Use the same implementation for creation and replay.

The supported commands are `init`, `run-prepared`, `status`, `report` and
`replay`. The [example request](examples/workflow_request.json) links the
[CSV](examples/workflow_input.csv) to fictional contexts, QC and decisions.
The installed package also provides these two files together under
`share/variant-copilot/examples` in the environment's data directory.

## Before using your own inputs

1. [Prepare evidence](docs/prepared-workflow.md) in CSV, TSV, read-only SQLite
   or VCF/VCF.gz. Supply the genome build and allele associations. Select
   transcripts, normalize variants and assess population frequencies upstream.
   BAM ingestion and automatic annotation are outside this workflow.
2. [Check the combining rules](docs/combining.md). The project implements
   ACMG/AMP 2015 Table 5 using supplied evidence. Missing and assessed-unmet
   criteria remain distinct. Examine conflicts, review cases and rejections.
3. [Preserve the database and replay](docs/recovery-replay.md). Protect the
   database, inputs and temporary files. A reproducible result does not
   establish clinical validity.

The public package scope is the single-context prepared workflow. Other
internal modules are retained for implementation identity. This distribution
does not supply gene-specific profiles, external provider databases, disease
annotation models or approval for automated screening.

## Run the offline tests

The CI matrix targets Windows and Ubuntu with Python 3.8 and 3.12. Install the
test dependencies first. The tests use synthetic inputs and simulate notebook
downloads locally.

```sh
python -m pip install --require-hashes -r requirements-validation.txt
python -m unittest discover -s tests -v
```

This distribution adapts the setup instructions, packaging, notices,
notebook and verification workflow while preserving the 0.1.0 runtime code.
