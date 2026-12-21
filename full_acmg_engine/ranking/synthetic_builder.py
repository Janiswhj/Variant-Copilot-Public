"""Synthetic R03/R04 engineering only; never a real-resource permission gate."""
import base64
from collections import Counter
from fractions import Fraction
import hashlib
import heapq
from pathlib import Path, PurePosixPath
import re
from typing import Dict

from ..errors import ContractError
from ..serialization import canonical_json, freeze
from .semantic import document, score_phenotype

VERSION = 'pah-synthetic-builder-v1'
ROOT_TERM = 'HP:0000118'
TARGET = 'MONDO:0009861'
FIELDS = ('database_id', 'disease_name', 'qualifier', 'hpo_id', 'reference', 'evidence',
          'onset', 'frequency', 'sex', 'modifier', 'aspect', 'biocuration')
HEADER = b'# synthetic-annotation-fixture-v1\n' + '\t'.join(FIELDS).encode() + b'\n'
POLICIES = {
    'annotation_policy': ('docs/reviews/c13-pah-r03-review-v2/annotation-policy.json',
        '0deed18b5f7438421874868d12f2ae3044b76a3ffe84941d2b1a2aca0eff07eb'),
    'ic_policy': ('docs/reviews/c13-pah-r04-review-v2/corpus-ic-specification.json',
        '03b606565e5232349d335addb553c0466519c9181df63f6b340ad6122df3b92d'),
    'background_policy': ('docs/reviews/c13-background-r03-review-v2/background-annotation-policy.json',
        'fd4b868c8052ebbf636d3ce8fe8f0087f14130f1490ef73d42c576fb739d3d50'),
    'unit_policy': ('docs/reviews/c13-background-r03-review-v2/corpus-unit-eligibility.json',
        'aac7c014399416f61b5da43d2054cd0aed95b92c21360a424c3d82a260f88ca9')}
GATES = {'identity', 'grouping', 'granularity', 'rights', 'background_policy', 'membership', 'partial_coverage'}
MAX_ROWS, MAX_TERMS, MAX_UNITS = 10000, 1024, 128


def _require(condition, message):
    if not condition:
        raise ContractError(message)


def _exact(value, fields, label):
    _require(type(value) is dict and set(value) == set(fields), 'Explicit ' + label + ' fields required')


def _hash(value):
    return hashlib.sha256(value).hexdigest()


def _json_hash(value):
    return _hash(canonical_json(value).encode('utf-8'))


def _strings(value):
    return (type(value) is list and all(type(v) is str and bool(v) for v in value)
            and len(value) == len(set(value)))


def safe_path(value: str) -> bool:
    return (type(value) is str and bool(value) and '\\' not in value and ':' not in value
            and not PurePosixPath(value).is_absolute()
            and all(p not in ('', '.', '..') for p in value.split('/')))


def quantized_ic(N: int, n: int) -> int:
    """Exact nearest integer of normalized IC; equality rounds upward."""
    _require(type(N) is int and type(n) is int and 2 <= N <= 50000 and 1 <= n <= N,
             'IC requires exact integers: 2<=N<=50000 and 1<=n<=N')
    if n == N:
        return 0
    if n == 1:
        return 10000
    left = pow(n, 20000)
    lo, hi = 0, 10000
    while lo < hi:
        k = (lo + hi) // 2
        if left <= pow(N, 19999 - 2 * k):
            lo = k + 1
        else:
            hi = k
    return lo


def _graph(ontology):
    _exact(ontology, ('version', 'nodes'), 'synthetic ontology')
    _require(type(ontology['version']) is str and ontology['version'].startswith('SYN:'),
             'Synthetic ontology version required')
    nodes = ontology['nodes']
    _require(type(nodes) is dict and 1 <= len(nodes) <= MAX_TERMS and ROOT_TERM in nodes,
             'Synthetic ontology term limit or root')
    children, degree = {t: [] for t in nodes}, {}
    edges = 0
    for term, node in nodes.items():
        _require(re.fullmatch(r'HP:[0-9]{7}', term) is not None, 'Invalid ontology term')
        _exact(node, ('parents', 'active', 'aspect'), 'ontology node')
        _require(_strings(node['parents']) and set(node['parents']) <= set(nodes)
                 and type(node['active']) is bool and node['aspect'] in ('P', 'C', 'I', 'H', 'M', 'O'),
                 'Invalid node, duplicate or dangling parent')
        degree[term] = len(node['parents'])
        edges += degree[term]
        for parent in node['parents']:
            children[parent].append(term)
    _require(edges <= 4096 and nodes[ROOT_TERM]['active'] and not nodes[ROOT_TERM]['parents']
             and nodes[ROOT_TERM]['aspect'] == 'P', 'Invalid root or synthetic edge limit')
    ready = [t for t in nodes if degree[t] == 0]
    heapq.heapify(ready)
    closures, entries = {}, 0
    while ready:
        term = heapq.heappop(ready)
        closure = {term}
        for parent in nodes[term]['parents']:
            closure.update(closures[parent])
        entries += len(closure)
        _require(entries <= 20000, 'Synthetic closure limit')
        closures[term] = closure
        for child in children[term]:
            degree[child] -= 1
            if degree[child] == 0:
                heapq.heappush(ready, child)
    _require(len(closures) == len(nodes), 'Cyclic source graph')
    selected = {t for t in nodes if nodes[t]['active'] and ROOT_TERM in closures[t]}
    _require(all(nodes[t]['aspect'] == 'P' for t in selected), 'Inconsistent synthetic phenotype branch')
    parents = {t: sorted(p for p in nodes[t]['parents'] if p in selected) for t in sorted(selected)}
    boundary = sorted([t, p] for t in selected for p in nodes[t]['parents'] if p not in selected)
    projected = {}
    for t in closures:  # Original deterministic topological order.
        if t in selected:
            projected[t] = {t}.union(*(projected[p] for p in parents[t]))
            _require(ROOT_TERM in projected[t], 'Active projection loses root; no graph repair')
    return parents, projected, boundary


def _frequency(raw):
    if len(raw) > 128:
        return 'INVALID_OR_UNSUPPORTED_FREQUENCY', 'INVALID'
    if not raw:
        return 'MISSING', None
    if raw == 'HP:0040285':
        return 'ZERO_CATEGORY', 'ZERO'
    if raw in {'HP:0040280', 'HP:0040281', 'HP:0040282', 'HP:0040283', 'HP:0040284'}:
        return 'POSITIVE_CATEGORY', 'POSITIVE'
    if re.fullmatch(r'[0-9]+/[0-9]+', raw):
        n, d = map(int, raw.split('/'))
        if d > 0 and 0 <= n <= d:
            return 'ZERO_COUNT' if n == 0 else 'POSITIVE_COUNT', 'ZERO' if n == 0 else 'POSITIVE'
    elif re.fullmatch(r'[0-9]+(?:\.[0-9]+)?%', raw):
        value = Fraction(raw[:-1])
        if 0 <= value <= 100:
            return 'ZERO_PERCENT' if value == 0 else 'POSITIVE_PERCENT', 'ZERO' if value == 0 else 'POSITIVE'
    return 'INVALID_OR_UNSUPPORTED_FREQUENCY', 'INVALID'


def _rows(request, sources):
    descriptors = request['sources']
    _require(type(descriptors) is list and 1 <= len(descriptors) <= 4, '1..4 synthetic sources required')
    ids, hashes, rows = set(), set(), []
    for source in descriptors:
        _exact(source, ('id', 'path', 'sha256'), 'synthetic source')
        _require(type(source['id']) is str and source['id'].startswith('SYN:') and safe_path(source['path']),
                 'Synthetic source ID and contained relative path required')
        _require(source['id'] not in ids and source['id'] in sources, 'Missing or duplicate source ID')
        body = sources[source['id']]
        _require(type(body) is bytes and len(body) <= 1024 * 1024 and body.startswith(HEADER),
                 'Marked synthetic TSV source required; raw HPO resources are unsupported')
        file_sha = _hash(body)
        _require(file_sha == source['sha256'] and file_sha not in hashes, 'Changed or duplicate physical source')
        ids.add(source['id'])
        hashes.add(file_sha)
        lines = body[len(HEADER):].split(b'\n')
        if lines[-1] == b'':
            lines.pop()  # Final line terminator is not a new physical row.
        for line, raw in enumerate(lines, 3):
            _require(len(rows) < MAX_ROWS, 'Synthetic row limit exceeded; no truncation')
            has_lf = line < len(lines) + 2 or body.endswith(b'\n')
            crlf = has_lf and raw.endswith(b'\r')
            payload = raw[:-1] if crlf else raw
            try:
                fields = payload.decode('utf-8').split('\t')
            except UnicodeDecodeError:
                fields = None
            row = dict(row_id=file_sha + ':' + str(line), source_id=source['id'],
                       source_file_sha256=file_sha, physical_line_number=line,
                       raw_row_base64=base64.b64encode(payload).decode('ascii'),
                       line_terminator='CRLF' if crlf else ('LF' if has_lf else 'NONE'),
                       raw_row_sha256=_hash(payload), raw_fields=fields,
                       fields=dict(zip(FIELDS, fields)) if fields is not None and len(fields) == 12 else None,
                       mapping_record_sha256=None, disease=None, scientific_disposition='REVIEW_REQUIRED',
                       reasons=[] if fields is not None and len(fields) == 12 else ['MALFORMED_SOURCE_ROW'],
                       policy_sha256={k: v[1] for k, v in POLICIES.items()},
                       rights_state='BLOCKED_R01', model_use=False, duplicate_of=None,
                       related_row_ids=[], related_group_id=None)
            rows.append(row)
    _require(ids == set(sources), 'Unused source bytes')
    return sorted(rows, key=lambda r: (r['source_file_sha256'], r['physical_line_number']))


def _resolve(rows, mappings, units, nodes, projected):
    groups, duplicates = {}, {}
    for row in rows:
        reasons, holds = row['reasons'], []
        f = row['fields']
        if f is None:
            row.update(reasons=['MALFORMED_SOURCE_ROW'], processing_status='MALFORMED_RETAINED')
            continue
        mapping = mappings.get(f['database_id'])
        if mapping is None or mapping['status'] == 'HELD':
            holds.append('MAPPING_UNRESOLVED')
        if mapping is not None:
            row['mapping_record_sha256'] = _json_hash(dict(native_id=f['database_id'], **mapping))
            row['disease'] = mapping['disease'] if mapping['status'] == 'EXACT' else None
        outside = mapping is not None and mapping['status'] == 'OUTSIDE'
        if outside:
            reasons.append('EXPLICIT_SCOPE_EXCLUSION')
        for key in ('database_id', 'disease_name', 'hpo_id', 'reference', 'evidence', 'aspect', 'biocuration'):
            if not f[key]:
                holds.append('MISSING_' + key.upper())
        frequency, assertion = _frequency(f['frequency'])
        reasons.append(frequency)
        if f['qualifier'] not in ('', 'NOT'):
            holds.append('INVALID_QUALIFIER')
        if assertion == 'INVALID' or assertion is None and f['qualifier'] != 'NOT':
            holds.append('FREQUENCY_REVIEW_REQUIRED')
        if f['qualifier'] == 'NOT':
            reasons.append('SOURCE_NEGATION')
            if assertion == 'POSITIVE':
                holds.append('NEGATION_POSITIVE_FREQUENCY_CONFLICT')
        term = nodes.get(f['hpo_id'])
        if term is None:
            holds.append('UNKNOWN_TERM')
        elif not term['active']:
            holds.append('OBSOLETE_TERM')
        aspect = f['aspect']
        if aspect not in ('P', 'C', 'I', 'H', 'M') or term and term['aspect'] != aspect:
            holds.append('ASPECT_TERM_MISMATCH')
        if aspect == 'P' and (f['hpo_id'] not in projected or f['hpo_id'] == ROOT_TERM):
            holds.append('NOT_STRICT_ACTIVE_PHENOTYPE_DESCENDANT')
        if aspect in ('C', 'I', 'H', 'M'):
            unit = units.get(row['disease'])
            if unit is None or aspect not in unit['metadata_aspects']:
                holds.append('ASPECT_COMPATIBILITY_UNRESOLVED')
        if f['evidence'] not in ('PCS', 'TAS'):
            holds.append('IEA_REVIEW_REQUIRED' if f['evidence'] == 'IEA' else 'UNKNOWN_EVIDENCE')
        if f['sex'] not in ('', 'MALE', 'FEMALE'):
            holds.append('INVALID_METADATA_SEX')
        for key, allowed in (('onset', 'C'), ('modifier', 'M')):
            if f[key]:
                for value in (f[key].split(';') if key == 'modifier' else [f[key]]):
                    node = nodes.get(value)
                    if node is None or not node['active'] or node['aspect'] != allowed:
                        holds.append('INVALID_METADATA_' + key.upper())
        for key in ('onset', 'sex', 'modifier'):
            if f[key]:
                holds.append('CONTEXT_APPLICABILITY_' + key.upper())
        if any(not f[k] for k in ('onset', 'sex', 'modifier')):
            reasons.append('OPTIONAL_METADATA_UNKNOWN_NOT_UNRESTRICTED')
        duplicate_key = (row['raw_row_sha256'], row['raw_row_base64'])
        if duplicate_key in duplicates:
            row['duplicate_of'] = duplicates[duplicate_key]
            reasons.append('EXACT_DUPLICATE')
        else:
            duplicates[duplicate_key] = row['row_id']
        row.update(_holds=holds, _outside=outside, _assertion=assertion,
                   processing_status='PROCESSED', frequency_kind=frequency)
        if row['disease'] is not None:
            groups.setdefault((row['disease'], f['hpo_id']), []).append(row)
    group_index = []
    for key, group in sorted(groups.items()):
        group_id = _json_hash(list(key))
        group_index.append(dict(group_id=group_id, disease=key[0], term=key[1],
                                row_ids=sorted(r['row_id'] for r in group)))
        positives = [r for r in group if r['fields']['qualifier'] == '' and r['_assertion'] == 'POSITIVE']
        negated = [r for r in group if r['fields']['qualifier'] == 'NOT']
        zero = [r for r in group if r['_assertion'] == 'ZERO']
        for row in group:
            row['related_group_id'] = group_id
            row['related_row_ids'] = [row['duplicate_of']] if row['duplicate_of'] else []
            if positives and negated:
                row['_holds'].append('GROUP_POSITIVE_NEGATION_CONFLICT')
            if positives and zero:
                row['_holds'].append('GROUP_POSITIVE_ZERO_REQUIRES_COMPARISON')
            if len(positives) > 1:
                row['reasons'].append('NO_INDEPENDENT_SUPPORT_OR_FREQUENCY_POOLING_INFERRED')
    for row in rows:
        if '_holds' not in row:
            continue
        holds = bool(row['_holds'])
        row['reasons'].extend(row.pop('_holds'))
        # Any validation/group hold wins, regardless of duplicate/negation/evidence order.
        f, outside, assertion = row['fields'], row.pop('_outside'), row.pop('_assertion')
        reasons = row['reasons']
        row['scientific_disposition'] = ('OUTSIDE_SELECTED_CORPUS' if outside else
            'REVIEW_REQUIRED' if holds else 'METADATA_ONLY' if f['aspect'] != 'P' else
            'RETAIN_NEGATED' if f['qualifier'] == 'NOT' else
            'RETAIN_ZERO_OBSERVATION' if assertion == 'ZERO' else
            'RETAIN_DUPLICATE' if row['duplicate_of'] else 'POSITIVE_CANDIDATE')
        row['reasons'] = sorted(set(reasons))
    return group_index


def build_synthetic_model(request: dict, sources: Dict[str, bytes]):
    """Build a bounded synthetic artifact; malformed rows and failed preflights remain visible."""
    _exact(request, ('schema', 'synthetic_only', 'sources', 'ontology', 'mappings', 'units'), 'builder request')
    _require(request['schema'] == VERSION and request['synthetic_only'] is True, 'Synthetic-only request required')
    _require(type(sources) is dict and len(canonical_json(request).encode()) <= 2 * 1024 * 1024,
             'Bounded request and source mapping required')
    request = document(canonical_json(request).encode('utf-8'), 2 * 1024 * 1024)
    sources = dict(sources)
    root = Path(__file__).resolve().parents[2]
    for path, digest in POLICIES.values():
        _require(_hash((root / path).read_bytes()) == digest, 'Changed bound planning policy')
    rows = _rows(request, sources)
    result = dict(version=VERSION, status='SYNTHETIC_PREFLIGHT_BLOCKED', synthetic_only=True,
        accepted_N=None, synthetic_N=None, rows=rows, units=[], roster=None, counts=None, ic=None,
        graph_boundary_edges=[], group_index=[], model=None, failures=[], model_use_authorized=False,
        independent_acceptance=False, release_authorized=False, activation_authorized=False,
        applied_strength='NONE', joint_use='NOT_AUTHORIZED',
        provenance=dict(request_sha256=_json_hash(request), sources=request['sources'],
                        request_snapshot=request,
                        converter_sha256=_hash(Path(__file__).read_bytes()),
                        policy_sha256={k: v[1] for k, v in POLICIES.items()}))
    try:
        parents, closures, boundary = _graph(request['ontology'])
    except ContractError as exc:
        result['failures'].append(str(exc))
        for row in rows:
            row.update(processing_status='GRAPH_PREFLIGHT_FAILED',
                       reasons=sorted(set(row['reasons']) | {'GRAPH_PREFLIGHT_FAILED'}))
        result['row_disposition_counts'] = dict(Counter(r['scientific_disposition'] for r in rows))
        return freeze(result)
    result['graph_boundary_edges'] = boundary
    mappings, units = request['mappings'], request['units']
    _require(type(mappings) is dict and len(mappings) <= 512, 'Bounded mappings required')
    for native, mapping in mappings.items():
        _require(type(native) is str and bool(native), 'Native mapping ID required')
        _exact(mapping, ('disease', 'status', 'category'), 'mapping')
        _require(mapping['status'] in ('EXACT', 'HELD', 'OUTSIDE') and type(mapping['category']) is bool,
                 'Explicit mapping status and category flag required')
        _require((mapping['status'] == 'EXACT' and type(mapping['disease']) is str
                  and re.fullmatch(r'MONDO:[0-9]{7}', mapping['disease']) is not None)
                 or mapping['status'] != 'EXACT' and mapping['disease'] is None, 'Exact disease or unresolved null required')
    _require(mappings.get('ORPHA:2209', {}).get('status', 'OUTSIDE') == 'OUTSIDE', 'Maternal PAH context excluded')
    _require(type(units) is list and len(units) <= MAX_UNITS, 'Synthetic unit limit')
    indexed, native_seen = {}, set()
    for unit in units:
        _exact(unit, ('disease', 'native_ids', 'metadata_aspects', 'gates'), 'synthetic unit')
        disease = unit['disease']
        _require(type(disease) is str and re.fullmatch(r'MONDO:[0-9]{7}', disease) is not None
                 and disease not in indexed, 'Unique explicit MONDO unit required')
        _require(_strings(unit['native_ids']) and bool(unit['native_ids'])
                 and not native_seen.intersection(unit['native_ids']) and _strings(unit['metadata_aspects'])
                 and set(unit['metadata_aspects']) <= {'C', 'I', 'H', 'M'}, 'Invalid aliases or metadata aspects')
        _exact(unit['gates'], GATES, 'simulated unit gates')
        _require(all(v in ('SIMULATED_APPROVED', 'SIMULATED_NOT_APPLICABLE', 'SIMULATED_EXCLUDED', 'PENDING')
                     for v in unit['gates'].values()), 'Synthetic gate values only; actual approvals unsupported')
        _require(all(mappings.get(native, {}).get('status') == 'EXACT'
                     and mappings[native]['disease'] == disease for native in unit['native_ids']), 'Unit mapping mismatch')
        indexed[disease] = unit
        native_seen.update(unit['native_ids'])
    _require(native_seen == {n for n, m in mappings.items() if m['status'] == 'EXACT'}, 'Every exact native mapping requires unit accounting')
    result['group_index'] = _resolve(rows, mappings, indexed, request['ontology']['nodes'], closures)
    included = []
    for disease, unit in sorted(indexed.items()):
        members = [r for r in rows if r['disease'] == disease]
        held = [r['row_id'] for r in members if r['scientific_disposition'] == 'REVIEW_REQUIRED']
        direct = sorted({r['fields']['hpo_id'] for r in members if r['scientific_disposition'] == 'POSITIVE_CANDIDATE'})
        reasons = []
        conditional = {'grouping': len(unit['native_ids']) == 1,
                       'granularity': not any(mappings[n]['category'] for n in unit['native_ids']),
                       'partial_coverage': not held}
        excluded = unit['gates']['membership'] == 'SIMULATED_EXCLUDED'
        for gate, value in sorted(unit['gates'].items()):
            if value == 'SIMULATED_APPROVED' or gate == 'membership' and excluded:
                continue
            if value != 'SIMULATED_NOT_APPLICABLE' or not conditional.get(gate, False):
                reasons.append('UNRESOLVED_SIMULATED_' + gate.upper())
        if not direct:
            reasons.append('EMPTY_RESOLVED_POSITIVE_SET')
        eligible = not excluded and not reasons
        result['units'].append(dict(disease=disease, native_ids=sorted(unit['native_ids']),
            direct_terms=direct, direct_terms_sha256=_json_hash(direct), row_ids=sorted(r['row_id'] for r in members),
            held_row_ids=held, excluded_row_ids=sorted(r['row_id'] for r in members
                if r['scientific_disposition'] != 'POSITIVE_CANDIDATE'),
            gates=unit['gates'], simulation_included=eligible, reasons=reasons,
            actual_model_use_authorized=False))
        if any(reason.startswith('UNRESOLVED') for reason in reasons) and not excluded:
            result['failures'].append('UNIT_GATE_PENDING:' + disease)
        if eligible:
            included.append(dict(disease=disease, native_ids=sorted(unit['native_ids']), direct_terms=direct))
    if any(r['fields'] is None or r['disease'] is None and r['scientific_disposition'] != 'OUTSIDE_SELECTED_CORPUS' for r in rows):
        result['failures'].append('UNRESOLVED_ROW_UNIT_ACCOUNTING')
    N = len(included)
    result.update(synthetic_N=N, roster=dict(schema='pah-ic-roster-v1', units=included),
                  row_disposition_counts=dict(sorted(Counter(r['scientific_disposition'] for r in rows).items())))
    if not 2 <= N <= MAX_UNITS:
        result['failures'].append('DEGENERATE_OR_OVERSIZED_SYNTHETIC_CORPUS')
    target = next((u for u in included if u['disease'] == TARGET), None)
    if target is None or set(target['native_ids']) != {'OMIM:261600', 'ORPHA:716'}:
        result['failures'].append('EXACT_PAH_TARGET_REQUIRED')
    if result['failures']:
        return freeze(result)
    counts = dict.fromkeys(parents, 0)
    for unit in included:
        _require(len(unit['direct_terms']) <= 1000, 'Direct-term bound')
        union = set().union(*(closures[t] for t in unit['direct_terms']))
        for term in union:
            counts[term] += 1
    result['counts'] = counts
    if any(n == 0 for n in counts.values()):
        result['failures'].append('ZERO_COUNT_GRAPH_COVERAGE_NO_IC')
        return freeze(result)
    cache = {n: quantized_ic(N, n) for n in sorted(set(counts.values()))}
    ic = {term: cache[counts[term]] for term in sorted(parents)}
    _require(ic[ROOT_TERM] == 0 and all(counts[t] <= counts[p] and ic[t] >= ic[p]
             for t in parents for p in parents[t]), 'Count/IC monotonicity failure')
    model = dict(schema='semantic-model-v1', ontology_version=request['ontology']['version'],
        disease_version='c13-roster-v1:sha256:' + _json_hash(result['roster']),
        ic_version='c13-normalized-ic-v2:sha256:' + POLICIES['ic_policy'][1],
        source_ids=sorted(source['id'] for source in request['sources']),
        parents=parents, ic=ic, diseases={TARGET: target['direct_terms']})
    body = canonical_json(model).encode('utf-8')
    score_phenotype(body, _hash(body), [], 'SYN:PREFLIGHT', TARGET)
    result.update(status='SYNTHETIC_MODEL_BUILT', model=model, model_sha256=_hash(body), ic=ic)
    return freeze(result)
