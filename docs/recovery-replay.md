# Replaying a prepared workflow

Keep the SQLite database, workflow ID, exact installed code and dependency
versions together. Keep a protected backup using a consistent SQLite snapshot.
Do not copy just the database file during an active write. Preserve the original
before testing recovery or migration.

With the matching environment active, replace `WORKFLOW_ID` with the ID printed
by `run-prepared` and use the original database path.

```sh
variant-copilot --database trial.sqlite status --workflow-id WORKFLOW_ID
variant-copilot --database trial.sqlite report --workflow-id WORKFLOW_ID
variant-copilot --database trial.sqlite replay --workflow-id WORKFLOW_ID
```

Replay reads the retained input, mapping, QC, review decisions and policies.
It reconstructs the prepared workflow in temporary storage and compares the
ledger and deterministic records. The original input path need not be present.
Use a trusted local temporary directory. A crash can leave sensitive files behind.

Expect exit code zero, `status` equal to `MATCH` and an empty `differences` list.
This checks reproducibility under the retained inputs and code. It does not
assess the correctness of the supplied evidence.

If replay fails, preserve the error, the original database and the complete
ledger. Check the workflow ID, code digest, retained artifact availability and
hashes. Restore missing bytes from a verified backup. A hash cannot reconstruct
a file. Do not rewrite the recorded identities or overwrite a past result.
Record reassessments separately with links to prior interpretations.

The code digest includes package Python files and four sibling engine files.
A similarly named checkout or a build with additional modules can have a
different digest even when the version label looks familiar.
