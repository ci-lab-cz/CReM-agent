"""Shared, presentation-only score semantics; never change scientific state."""
import json
import math

from .repository import optimization_score

SCORE_TOLERANCE = 1e-6


def finite_score(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def score_gain(score, reference, direction):
    if not finite_score(score) or not finite_score(reference):
        return None
    return optimization_score(score, direction) - optimization_score(reference, direction)


def gain_class(value):
    if value is None:
        return 'uncomparable'
    return 'improved' if value > SCORE_TOLERANCE else 'worsened' if value < -SCORE_TOLERANCE else 'unchanged'


def beats_reference(score, reference, direction):
    gain = score_gain(score, reference, direction)
    return None if gain is None else gain > SCORE_TOLERANCE


def endpoint_evidence(row, scores, baseline, direction):
    score = row['docking_score'] if row['docking_status'] == 'SUCCESS' and finite_score(row['docking_score']) else None
    parent_gain = score_gain(score, row['parent_score'], direction)
    path = json.loads(row['transformation_path_json']) if row['transformation_path_json'] else []
    sources = set(json.loads(row['source_mol_ids_json'])) if row.get('source_mol_ids_json') else set()
    if row['primary_parent_mol_id']:
        sources.add(row['primary_parent_mol_id'])
    best = max if direction == 'maximize' else min
    scored_sources = [scores[source] for source in sources if source in scores]
    source_best = best(scored_sources) if scored_sources else None
    linked = [step for step in path if step['operation'] == 'link']
    link_best = None
    if linked:
        link_ids = {row['primary_parent_mol_id'], *(step.get('second_source_id') for step in linked)}
        if None not in link_ids and all(source in scores for source in link_ids):
            link_best = best(scores[source] for source in link_ids)
    return {
        'mol_id': row['id'], 'status': row['docking_status'], 'raw_docking_score': score,
        'gain_over_parent': parent_gain,
        'beat_best_before_iteration': beats_reference(score, baseline, direction),
        'gain_over_best_before_iteration': score_gain(score, baseline, direction),
        'best_source_raw_score': source_best, 'gain_over_best_source': score_gain(score, source_best, direction),
        'best_link_source_raw_score': link_best,
        'gain_over_better_link_source': score_gain(score, link_best, direction),
    }
