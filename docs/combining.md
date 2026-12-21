# How a tier is assigned

The versioned policy `local-table5` uses
`ACMG-AMP-2015/table-5/project-implementation-v1`. It applies the existing
project implementation of the ACMG/AMP 2015 Table 5 rules to supported,
accepted evidence. The [notices](../THIRD_PARTY_NOTICES.md) identify the
publication. The combiner does not infer biological evidence from a variant.

## Interpreting the report

| Observation | What to check |
| --- | --- |
| Classified | Inspect the tier, accepted criteria, strengths, evidence links and review trace. |
| Insufficient qualifying evidence | A completed combination may give Uncertain Significance (VUS). Missing data do not count as benign evidence. |
| Opposing qualifying combinations | The default policy returns VUS and records both directions. Inspect the conflict before drawing conclusions. |
| Unsupported strength or unresolved review | The prepared workflow can withhold the tier. Unsupported strengths are never silently weakened. |
| Incomplete execution | Investigate the failure separately. Do not interpret it as VUS. |

Pending, suppressed and rejected evidence adds no weight. Check the workflow
disposition before reading any intermediate combination. A strict review policy
can withhold a result when opposing conclusions remain. The retained trace
links counts, direction, criteria, assessment identities and policy versions.

The [classifier tests](../tests/test_engine.py) and
[combiner tests](../tests/test_combining.py) check the five tiers, conflict
handling, strength adjustments and duplicate evidence. These tests establish
software behavior on supplied inputs. They do not establish clinical accuracy.
