"""Live read-only diagnostics, grouped by generation iteration, not arrival time."""
import json
from collections import Counter, defaultdict

from .errors import ConfigurationError, StateError
from .progress import SCORE_TOLERANCE, endpoint_evidence, finite_score, gain_class, score_gain
from .schema import connect
from .util import utcnow

MAX_RESPONSE_BYTES = 8192
TERMINAL_ITERATIONS = {'COMPLETE', 'FAILED', 'ABORTED'}


def search_diagnostics(path, window_evaluations=30, limit=5):
    for name, value, maximum in [('window_evaluations', window_evaluations, 200), ('limit', limit, 10)]:
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
            raise ConfigurationError(f'{name} must be an integer from 1 to {maximum}')
    with connect(path, readonly=True) as conn:
        conn.execute('BEGIN')
        direction = conn.execute('SELECT docking_score_direction FROM run_metadata WHERE id=1').fetchone()[0]
        timestamp = utcnow()
        introduced = {r[0] for r in conn.execute('SELECT mol_id FROM agent_seed_introductions')}
        iterations = {r['iteration_id']: dict(r) for r in conn.execute(
            'SELECT iteration_id,status,best_score_before FROM agent_iterations ORDER BY iteration_id')}
        rows = [dict(r) for r in conn.execute('''SELECT m.id,m.smi,m.iteration,m.parent_id,m.scaffold,
            m.docking_status,m.docking_score,
            CASE WHEN p.docking_status='SUCCESS' THEN p.docking_score END AS parent_score,
            a.action_id,a.primary_parent_mol_id,a.source_mol_ids_json,a.transformation_path_json
            FROM mols m LEFT JOIN agent_actions a ON a.final_mol_id=m.id
            LEFT JOIN mols p ON p.id=COALESCE(a.primary_parent_mol_id,m.parent_id) ORDER BY m.iteration,m.id''')]
    by_id = {r['id']: r for r in rows}
    scored = lambda r: r['docking_status'] == 'SUCCESS' and finite_score(r['docking_score'])
    generated = [r for r in rows if r['iteration'] > 0 and r['id'] not in introduced]
    successful = [r for r in rows if scored(r)]
    scores = {r['id']: r['docking_score'] for r in successful}
    groups = defaultdict(list)
    for row in generated:
        groups[row['iteration']].append(row)
    included = []
    actual = 0
    for iteration in sorted(set(iterations) | set(groups), reverse=True):
        included.append(iteration)
        actual += sum(scored(r) for r in groups[iteration])
        if actual >= window_evaluations:
            break
    window_ids = set(included)
    recent = [r for r in generated if r['iteration'] in window_ids]
    recent_scored = [r for r in recent if scored(r)]
    first = min(included) if included else None
    latest = max(iterations) if iterations else None

    def best_record(items):
        items = [r for r in items if scored(r)]
        if not items:
            return None
        row = min(items, key=lambda r: ((-1 if direction == 'maximize' else 1) * r['docking_score'], r['smi'], r['id']))
        return {'mol_id': row['id'], 'raw_docking_score': row['docking_score']}

    best_seed = best_record(r for r in rows if r['iteration'] == 0 or r['id'] in introduced)
    best_generated = best_record(generated)
    overall = best_record(rows)
    evidence = {}
    improving_iterations = set()
    missing_baselines = set()
    invalid_success = sum(r['docking_status'] == 'SUCCESS' and not finite_score(r['docking_score']) for r in rows)
    for row in [*generated, *(r for r in rows if r['id'] in introduced)]:
        baseline = iterations.get(row['iteration'], {}).get('best_score_before')
        item = endpoint_evidence(row, scores, baseline, direction)
        evidence[row['id']] = item
        if scored(row):
            if not finite_score(baseline):
                missing_baselines.add(row['iteration'])
            if item['beat_best_before_iteration'] is True:
                improving_iterations.add(row['iteration'])
    last_improving = max(improving_iterations) if improving_iterations else None
    tail = [r for r in generated if scored(r) and (last_improving is None or r['iteration'] > last_improving)]
    missing_tail = {i for i in missing_baselines if last_improving is None or i > last_improving}
    plateau_available = not missing_tail and (last_improving is not None or best_seed is not None or not tail)
    if invalid_success:
        plateau_available = False

    def outcomes(items):
        counts = Counter(r['docking_status'] for r in items)
        return {'successful_scored': sum(scored(r) for r in items),
                'failed': counts['FAILED'], 'pending': counts['PENDING'], 'not_docked': counts['NOT_DOCKED'],
                'invalid_success': sum(r['docking_status'] == 'SUCCESS' and not finite_score(r['docking_score']) for r in items)}

    parent_counts = Counter(gain_class(evidence[r['id']]['gain_over_parent']) for r in recent_scored)
    earlier_scaffolds = {r['scaffold'] for r in generated if scored(r) and first is not None
                         and r['iteration'] < first and r['scaffold']}
    scaffolds = {r['scaffold'] for r in recent_scored if r['scaffold']}

    # Resolve each primary-parent chain once. Invalid chains never acquire a guessed root.
    roots = {}
    def root_of(mol_id):
        chain, visiting = [], set()
        current = mol_id
        while current not in roots:
            if current in visiting:
                result = (None, 'cycle')
                break
            visiting.add(current)
            chain.append(current)
            row = by_id.get(current)
            if row is None:
                result = (None, 'missing_parent')
                break
            if (row['iteration'] == 0 or row['id'] in introduced) and row['parent_id'] is None:
                result = (current, None)
                break
            if row['parent_id'] is None:
                result = (None, 'missing_parent')
                break
            if row['action_id'] is not None and row['primary_parent_mol_id'] != row['parent_id']:
                result = (None, 'ambiguous_primary_parent')
                break
            current = row['parent_id']
        else:
            result = roots[current]
        for member in chain:
            roots[member] = result
        return result

    historical = defaultdict(list)
    recent_roots = defaultdict(list)
    ancestry_errors = Counter()
    for row in generated:
        root, error = root_of(row['id'])
        if error:
            ancestry_errors[error] += 1
        elif scored(row):
            historical[root].append(row)
        if row['iteration'] in window_ids and root is not None:
            recent_roots[root].append(row)
    lineages = []
    for root in sorted(set(historical) | set(recent_roots)):
        activity = outcomes(recent_roots[root])
        descendant = best_record(historical[root])
        seed_score = scores.get(root)
        lineages.append({'root_id': root, 'recent_outcomes': activity,
            'recent_evaluation_share': activity['successful_scored'] / actual if actual else None,
            'seed_raw_score': seed_score, 'historical_best_generated_descendant': descendant,
            'historical_descendant_gain_over_seed': score_gain(
                descendant['raw_docking_score'] if descendant else None, seed_score, direction)})
    lineages.sort(key=lambda item: (-item['recent_outcomes']['successful_scored'], item['root_id']))

    directions = {}
    missing_actions = 0
    for row in recent:
        if row['action_id'] is None:
            missing_actions += 1
            continue
        steps = json.loads(row['transformation_path_json'])
        first_step = steps[0] if steps else {}
        grouping = {'primary_parent_id': row['primary_parent_mol_id'],
                    'operations': [step['operation'] for step in steps],
                    'first_site': sorted(first_step.get('replace_ids', first_step.get('site', {}).get('replace_ids')) or []),
                    'first_site_2': sorted(first_step.get('replace_ids_2', first_step.get('site', {}).get('replace_ids_2')) or []),
                    'first_radius': first_step.get('radius'),
                    'source_ids': sorted(set(json.loads(row['source_mol_ids_json'])))}
        key = json.dumps(grouping, sort_keys=True, separators=(',', ':'))
        if key not in directions:
            directions[key] = {'grouping': grouping, 'rows': [], 'examples': []}
        group = directions[key]
        group['rows'].append(row)
        group['examples'].append(row['action_id'])
    direction_details = []
    for key, group in directions.items():
        evaluated = [r for r in group['rows'] if scored(r)]
        gains = [evidence[r['id']]['gain_over_parent'] for r in evaluated]
        comparable = [g for g in gains if g is not None]
        classifications = Counter(gain_class(g) for g in gains)
        direction_details.append((key, {'grouping': group['grouping'], 'outcomes': outcomes(group['rows']),
            'repeated': len(group['rows']) > 1,
            'parent_comparisons': {k: classifications[k] for k in ('improved', 'unchanged', 'worsened', 'uncomparable')},
            'mean_endpoint_gain': sum(comparable) / len(comparable) if comparable else None,
            'best_endpoint_gain': max(comparable) if comparable else None,
            'example_action_ids': sorted(group['examples'])[:3]}))
    direction_details.sort(key=lambda item: (-item[1]['outcomes']['successful_scored'], item[0]))
    boundary = iterations.get(first, {}).get('best_score_before')
    seed_unbeaten = (None if best_seed is None else best_generated is None or
                     score_gain(best_generated['raw_docking_score'], best_seed['raw_docking_score'], direction) <= SCORE_TOLERANCE)
    result = {
        'snapshot_timestamp': timestamp, 'score_direction': direction, 'tie_tolerance': SCORE_TOLERANCE,
        'positive_gain_means': 'improvement',
        'latest_iteration': {'iteration': latest, 'status': iterations[latest]['status']} if latest is not None else None,
        'latest_iteration_unfinished': latest is not None and iterations[latest]['status'] not in TERMINAL_ITERATIONS,
        'snapshot_partial': (latest is not None and iterations[latest]['status'] not in TERMINAL_ITERATIONS)
                            or any(r['docking_status'] == 'PENDING' for r in rows),
        'window': {'requested_evaluations': window_evaluations, 'actual_evaluations': actual,
                   'overshoot': max(actual - window_evaluations, 0), 'history_shorter_than_requested': actual < window_evaluations,
                   'first_iteration': first, 'last_iteration': max(included) if included else None,
                   'iteration_groups': len(included)},
        'definitions': {'ordering': 'generation iteration groups; no docking-arrival chronology',
            'evaluations': 'generated SUCCESS with finite score; seeds excluded; introduced seeds can improve the incumbent',
            'scaffolds': 'successful scored generated molecules only; new means absent from earlier generation groups, not chemical novelty',
            'lineage': 'primary-parent ancestry; historical best through current snapshot, recent counts in window',
            'direction': 'same primary parent, ordered operations, first site/radius and recorded source IDs; one endpoint per action'},
        'best_seed': best_seed, 'best_generated': best_generated, 'best_overall': overall,
        'recent_outcomes': outcomes(recent),
        'recent_parent_comparisons': {k: parent_counts[k] for k in ('improved', 'unchanged', 'worsened', 'uncomparable')},
        'recent_beating_frozen_incumbent': sum(evidence[r['id']]['beat_best_before_iteration'] is True for r in recent_scored),
        'window_start_frozen_incumbent': boundary if finite_score(boundary) else None,
        'incumbent_gain_since_window_boundary': score_gain(overall['raw_docking_score'] if overall else None, boundary, direction),
        'iteration_grouped_no_improvement': {
            'available': plateau_available, 'last_incumbent_improving_iteration': last_improving,
            'successful_evaluations_in_strictly_later_iterations': len(tail) if plateau_available else None,
            'no_current_generated_score_beats_best_seed': seed_unbeaten,
            'missing_baseline_iteration_count': len(missing_baselines),
            'reference': 'frozen iteration incumbent' if last_improving is not None else 'seed baseline' if best_seed else 'unavailable',
            'limitations': 'snapshot statistic, not chronological evaluations since improvement or a guaranteed lower bound; later-arriving results and unknown baselines can change it'},
        'scaffold_discovery': {'evaluations': len(recent_scored), 'distinct_nonempty': len(scaffolds),
            'absent_from_earlier_generation_groups': len(scaffolds - earlier_scaffolds),
            'ringless_evaluations': sum(r['scaffold'] == '' for r in recent_scored),
            'missing_scaffold_evaluations': sum(r['scaffold'] is None for r in recent_scored)},
        'integrity': {'invalid_success_records': invalid_success, 'ancestry_errors': dict(sorted(ancestry_errors.items())),
                      'recent_missing_action_records': missing_actions,
                      'generated_records_missing_iteration': sum(r['iteration'] not in iterations for r in generated)},
        'primary_root_lineages': {'total': len(lineages), 'groups': lineages[:limit]},
        'repeated_direction_outcomes': {'total': len(direction_details), 'groups': [g for _, g in direction_details[:limit]]},
        'limitations': ['Current incumbent gain may include later-arriving results from outside the window.',
                        'Plateaus and concentration are observations, not proof of a local minimum or mandatory actions.'],
    }
    def encode_size():
        return len(json.dumps(result, ensure_ascii=True, allow_nan=False, separators=(',', ':')).encode())
    sections = [result['primary_root_lineages'], result['repeated_direction_outcomes']]
    def counts():
        for section in sections:
            section['returned'] = len(section['groups'])
            section['omitted'] = section['total'] - section['returned']
    counts()
    while encode_size() > MAX_RESPONSE_BYTES and any(section['groups'] for section in sections):
        section = max(sections, key=lambda s: len(json.dumps(s['groups'], ensure_ascii=True)))
        section['groups'].pop()
        counts()
    if encode_size() > MAX_RESPONSE_BYTES:
        raise StateError('search diagnostic aggregate exceeds the response safety limit')
    return result
