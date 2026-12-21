# First run with fictional data

Use a fresh environment and a new database. All paths below assume the
distribution root. The [CSV](../examples/workflow_input.csv) and
[request](../examples/workflow_request.json) must stay together. The request
identifies the input by relative path and uses CSV line numbers to attach QC,
contexts and decisions. All thresholds, policies and review decisions in this
example are fictional. Keep real data out of the demonstration.

## 1. Install one version

Create an environment with `python -m venv .venv`. In Windows PowerShell use
`.\.venv\Scripts\Activate.ps1`. In a POSIX shell use `. .venv/bin/activate`.

For this development source tree, install from the directory containing
`pyproject.toml`. Use `python -m pip install ".[vcf]"` if you also need VCF.

```sh
python -m pip install .
variant-copilot --help
```

To try the published version instead, use a separate environment with
`python -m pip install variant-copilot==0.1.0` or
`python -m pip install "variant-copilot[vcf]==0.1.0"`. The installation includes
both example files in `share/variant-copilot/examples` under the environment's
data directory. If working without a checkout, replace the request path
below with the installed request path.

## 2. Import four rows

Use a new database filename for each trial. Installation may require internet
access. The prepared workflow runs offline.

```sh
variant-copilot --database trial.sqlite init
variant-copilot --database trial.sqlite run-prepared --request examples/workflow_request.json
```

Copy the returned `workflow_id`. Replace each `WORKFLOW_ID` below with that
exact value, keeping the same database and environment.

```sh
variant-copilot --database trial.sqlite status --workflow-id WORKFLOW_ID
variant-copilot --database trial.sqlite report --workflow-id WORKFLOW_ID
variant-copilot --database trial.sqlite replay --workflow-id WORKFLOW_ID
```

## 3. Check your results

Expect a completed workflow with four dispositions and complete enumeration.

| Record | Disposition | Tier | Reason in this fixture |
| --- | --- | --- | --- |
| 1 | CLASSIFIED | Pathogenic | Two approved Strong criteria |
| 2 | REVIEW_REQUIRED | Unset | Pending evidence review |
| 3 | REJECTED | Unset | Invalid coordinate |
| 4 | REVIEW_REQUIRED | Unset | Synthetic depth check failed |

Replay should return `MATCH`, an empty `differences` array and exit code zero.
If it differs, follow [recovery and replay](recovery-replay.md). Keep the
database and workflow ID private. The separate [Colab trial](../notebooks/synthetic_vcf_trial.ipynb)
uses two prepared VCF variants and a different interface. Its results differ
from this four-row exercise.
