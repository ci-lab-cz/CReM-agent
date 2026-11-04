"""Read-only, current-snapshot representative coverage; no persistent Mode identities."""
import base64
import hashlib
import json
from collections import Counter, defaultdict
from functools import lru_cache

from rdkit import Chem, DataStructs, rdBase
from rdkit.Chem import rdFingerprintGenerator

from .cli_support import render_json
from .errors import ConfigurationError, StateError
from .progress import finite_score
from .util import utcnow

MAX_RESPONSE_BYTES = 8192
SIMILARITY_THRESHOLD = 0.5
COMPETITIVE_BAND = 1.0
RECENT_EVALUATIONS = 30


def _encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def _response_size(value):
    return len(render_json({'ok': True, 'result': value}).encode('utf-8'))


def _bounded_result(value):
    if _response_size(value) > MAX_RESPONSE_BYTES:
        raise StateError('Modes response metadata exceeds the 8 KiB response ceiling')
    return value


def _digest(value):
    return hashlib.sha256(_encoded(value)).hexdigest()


def identity(row):
    # The tool/socket supplies run identity; within it the full key includes stereo_id.
    return {'mol_id': row['id'], 'stereo_id': row['stereo_id']}


def validate_membership_params(representative, limit=25, cursor=None):
    if (not isinstance(representative, dict) or set(representative) != {'mol_id', 'stereo_id'}
            or not isinstance(representative['mol_id'], str) or not representative['mol_id']
            or isinstance(representative['stereo_id'], bool)
            or not isinstance(representative['stereo_id'], int) or representative['stereo_id'] < 0):
        raise ConfigurationError('representative requires exactly mol_id (nonempty string) and stereo_id (nonnegative integer)')
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ConfigurationError('limit must be an integer from 1 to 100')
    if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 2048):
        raise ConfigurationError('cursor must be null or a bounded membership cursor')


class FingerprintCache:
    """Owned by one run repository, never shared across runs or persisted to disk."""
    def __init__(self):
        self.generator = rdFingerprintGenerator.GetMorganGenerator(radius=3, fpSize=2048)
        # ToJSON describes all generator defaults, atom/bond invariants and options.
        self.configuration = {'rdkit_version': rdBase.rdkitVersion,
                              'generator': json.loads(self.generator.ToJSON())}
        self.configuration_key = _digest(self.configuration)
        self.fingerprint = lru_cache(maxsize=4096)(self._fingerprint)

    def _fingerprint(self, configuration_key, smiles):
        if configuration_key != self.configuration_key:
            raise StateError('fingerprint cache configuration mismatch')
        mol = Chem.MolFromSmiles(smiles)
        if mol is None:
            raise StateError('Modes unavailable: an eligible generated molecule has invalid SMILES')
        return self.generator.GetFingerprint(mol)

    def get(self, smiles):
        return self.fingerprint(self.configuration_key, smiles)


def group_modes(ordered, cache):
    """Return representatives and first-cover assignment of already deduplicated rows."""
    fps = [cache.get(row['smi']) for row in ordered]
    assignment = [None] * len(ordered)
    representatives = []
    for index, fp in enumerate(fps):
        if assignment[index] is not None:
            continue
        representatives.append(index)
        assignment[index] = index
        remaining = [i for i, assigned in enumerate(assignment) if assigned is None]
        similarities = DataStructs.BulkTanimotoSimilarity(fp, [fps[i] for i in remaining])
        for other, similarity in zip(remaining, similarities):
            if similarity >= SIMILARITY_THRESHOLD:
                assignment[other] = index
    return representatives, assignment


def load_snapshot(conn, cache):
    """Caller owns a read-only transaction, also usable by docking feedback."""
    metadata = conn.execute('SELECT run_start,docking_score_direction FROM run_metadata WHERE id=1').fetchone()
    observed = utcnow()  # The metadata read above establishes the SQLite snapshot.
    rows = [dict(r) for r in conn.execute('''SELECT id,stereo_id,smi,iteration,parent_id,
        docking_status,docking_score FROM mols ORDER BY id,stereo_id''')]
    actions = [dict(r) for r in conn.execute('''SELECT action_id,final_mol_id,primary_parent_mol_id
        FROM agent_actions ORDER BY action_id''')]
    seeds = [r[0] for r in conn.execute('SELECT mol_id FROM agent_seed_selection ORDER BY mol_id')]
    iterations = [dict(r) for r in conn.execute('SELECT iteration_id,status FROM agent_iterations ORDER BY iteration_id')]
    return ModesSnapshot(rows, actions, seeds, iterations, metadata['docking_score_direction'],
                         cache, observed, metadata['run_start'])


class ModesSnapshot:
    def __init__(self, rows, actions, seed_ids, iterations, direction, cache, observed_at, run_start):
        self.direction = direction
        self.cache = cache
        self.observed_at = observed_at
        self.rows = rows
        self.by_id = defaultdict(list)
        self.actions = defaultdict(list)
        for row in rows:
            self.by_id[row['id']].append(row)
        for action in actions:
            self.actions[action['final_mol_id']].append(action)
        seed_ids = set(seed_ids)
        self.is_seed = lambda r: r['id'] in seed_ids or (
            r['iteration'] == 0 and r['parent_id'] is None and not self.actions[r['id']])
        self.seeds = [r for r in rows if self.is_seed(r)]
        generated = [r for r in rows if not self.is_seed(r)]
        scored = lambda r: r['docking_status'] == 'SUCCESS' and finite_score(r['docking_score'])
        self.evaluations = [r for r in generated if scored(r)]
        self.seed_scored = [r for r in self.seeds if scored(r)]
        # Score, lexical exact SMILES, then full identity. No SMILES normalization here.
        self.rank = lambda r: ((-1 if direction == 'maximize' else 1) * r['docking_score'],
                               r['smi'], r['id'], r['stereo_id'])
        self.population = []
        seen = set()
        for row in sorted(self.evaluations, key=self.rank):
            if row['smi'] not in seen:
                self.population.append(row)
                seen.add(row['smi'])
        self.representatives, self.assignment = group_modes(self.population, cache)
        self.members = defaultdict(list)
        self.by_smiles = {}
        for index, representative in enumerate(self.assignment):
            self.members[representative].append(index)
            self.by_smiles[self.population[index]['smi']] = representative
        self.cutoff = (self.population[0]['docking_score'] +
                       (-COMPETITIVE_BAND if direction == 'maximize' else COMPETITIVE_BAND)) if self.population else None
        self.competitive = {i for i, r in enumerate(self.population) if self.in_band(r['docking_score'])}
        self.competitive_reps = [i for i in self.representatives if i in self.competitive]
        # Include whole generation groups, including trailing failure/pending-only groups.
        groups = defaultdict(list)
        for row in generated:
            groups[row['iteration']].append(row)
        included, actual = [], 0
        for iteration in sorted(set(groups) | {i['iteration_id'] for i in iterations if i['iteration_id'] > 0}, reverse=True):
            included.append(iteration)
            actual += sum(scored(r) for r in groups[iteration])
            if actual >= RECENT_EVALUATIONS:
                break
        self.recent_iterations = set(included)
        recent = [r for r in generated if r['iteration'] in self.recent_iterations]
        self.recent_counts = Counter(self.by_smiles[r['smi']] for r in self.evaluations
                                     if r['iteration'] in self.recent_iterations)
        self.window = {'requested_evaluations': RECENT_EVALUATIONS, 'actual_evaluations': actual,
                       'iteration_min': min(included) if included else None,
                       'iteration_max': max(included) if included else None,
                       'overshoot': max(0, actual - RECENT_EVALUATIONS),
                       'fewer_than_requested': actual < RECENT_EVALUATIONS,
                       'exclusions': self.exclusions(recent)}
        self.excluded = self.exclusions(generated)
        self.latest_iteration = iterations[-1] if iterations else None
        self.roots = {}
        # Encode nonfinite scores safely for the snapshot identity without losing changes.
        snapshot_rows = [{**r, 'docking_score': repr(r['docking_score'])} for r in rows]
        self.snapshot_id = _digest([run_start, direction, snapshot_rows, actions, sorted(seed_ids),
                                    iterations, cache.configuration, SIMILARITY_THRESHOLD, COMPETITIVE_BAND])

    @staticmethod
    def exclusions(rows):
        counts = Counter(r['docking_status'] for r in rows)
        return {'failed': counts['FAILED'], 'pending': counts['PENDING'], 'not_docked': counts['NOT_DOCKED'],
                'invalid_success_score': sum(r['docking_status'] == 'SUCCESS' and not finite_score(r['docking_score']) for r in rows)}

    def in_band(self, score):
        return self.cutoff is not None and (score >= self.cutoff if self.direction == 'maximize' else score <= self.cutoff)

    def primary_root(self, row):
        key = (row['id'], row['stereo_id'])
        chain, visiting = [], set()
        current = row
        while (current['id'], current['stereo_id']) not in self.roots:
            current_key = (current['id'], current['stereo_id'])
            if current_key in visiting:
                result = (None, 'cycle')
                break
            visiting.add(current_key)
            chain.append(current_key)
            if len(self.by_id[current['id']]) != 1 or len(self.actions[current['id']]) > 1:
                result = (None, 'ambiguous_ancestry')
                break
            matching = self.actions[current['id']]
            parent = matching[0]['primary_parent_mol_id'] if matching else current['parent_id']
            if matching and parent != current['parent_id']:
                result = (None, 'conflicting_primary_parent')
                break
            if self.is_seed(current) and parent is None:
                result = (identity(current), None)
                break
            matches = self.by_id.get(parent, [])
            if len(matches) != 1:
                result = (None, 'missing_parent' if not matches else 'ambiguous_parent')
                break
            current = matches[0]
        else:
            result = self.roots[(current['id'], current['stereo_id'])]
        for member in chain:
            self.roots[member] = result
        root, limitation = self.roots[key]
        return {'primary_root': root, 'provenance_limitation': limitation}

    def record(self, row):
        return {'identity': identity(row), 'raw_docking_score': row['docking_score']}

    def aggregate(self):
        return {'eligible_generated_count': len(self.population), 'total_modes': len(self.representatives),
                'competitive_count': len(self.competitive), 'competitive_modes': len(self.competitive_reps),
                'best_generated': self.record(self.population[0]) if self.population else None,
                'score_direction': self.direction, 'competitive_band_width': COMPETITIVE_BAND,
                'competitive_cutoff': self.cutoff, 'scope': 'current_run_snapshot',
                'snapshot_id': self.snapshot_id}

    def member_record(self, index):
        row = self.population[index]
        return {**self.record(row),
                'gap_from_best': abs(row['docking_score'] - self.population[0]['docking_score']),
                'representative': identity(self.population[self.assignment[index]]),
                **self.primary_root(row), 'competitive': index in self.competitive}

    def representative_record(self, index):
        roots, limitations = {}, Counter()
        for member in self.members[index]:
            provenance = self.primary_root(self.population[member])
            root = provenance['primary_root']
            if root is not None:
                roots[(root['mol_id'], root['stereo_id'])] = root
            else:
                limitations[provenance['provenance_limitation']] += 1
        ordered_roots = [roots[key] for key in sorted(roots)]
        return {**self.record(self.population[index]), 'total_members': len(self.members[index]),
                'competitive_members': sum(i in self.competitive for i in self.members[index]),
                'recent_assigned_evaluations': self.recent_counts[index],
                'primary_roots': ordered_roots[:5], 'primary_roots_total': len(ordered_roots),
                'primary_roots_returned': min(5, len(ordered_roots)),
                'primary_roots_omitted': max(0, len(ordered_roots) - 5),
                'unresolved_root_members': dict(sorted(limitations.items()))}

    def status(self):
        result = {**self.aggregate(), 'snapshot_observed_at': self.observed_at,
                  'latest_iteration': self.latest_iteration,
                  'latest_iteration_unfinished': bool(self.latest_iteration and self.latest_iteration['status'] not in {'COMPLETE', 'FAILED', 'ABORTED'}),
                  'seed_count': len(self.seeds), 'valid_scored_seed_count': len(self.seed_scored),
                  'best_seed': self.record(min(self.seed_scored, key=self.rank)) if self.seed_scored else None,
                  'successful_generated_evaluations': len(self.evaluations),
                  'exact_smiles_duplicates_collapsed': len(self.evaluations) - len(self.population),
                  'exclusions': self.excluded, 'recent_window': self.window,
                  'definitions': {'grouping': 'best-first representatives; first cover with Tanimoto >= 0.5',
                      'fingerprint': 'Morgan radius=3, 2048 bits, RDKit defaults including chirality=false',
                      'fingerprint_configuration_sha256': self.cache.configuration_key,
                      'population': 'SUCCESS finite-scored generated, best row per exact SMILES; seeds excluded',
                      'ordering': 'score direction, lexical SMILES, mol_id, stereo_id',
                      'competitive_band': 'fixed inclusive 1.0 score unit; heuristic, not equivalent activity',
                      'recent': 'whole generation iterations; current grouping, not arrival chronology or persistent Mode history',
                      'limitations': 'representative-based, not natural clusters; regrouping can decrease Mode count'},
                  'competitive_representatives': [self.representative_record(i) for i in self.competitive_reps[:5]],
                  'top_generated': [self.member_record(i) for i in range(min(10, len(self.population)))],
                  'details_truncated': False}
        def counts():
            for name, total in [('competitive_representatives', len(self.competitive_reps)), ('top_generated', len(self.population))]:
                result[name + '_total'] = total
                result[name + '_returned'] = len(result[name])
                result[name + '_omitted'] = total - len(result[name])
        counts()
        while _response_size(result) > MAX_RESPONSE_BYTES:
            # Aggregates/definitions survive; lower ranked optional details are removed whole.
            name = 'top_generated' if result['top_generated'] else 'competitive_representatives'
            if not result[name]:
                raise StateError('Modes summary metadata exceeds the 8 KiB response ceiling')
            result[name].pop()
            result['details_truncated'] = True
            counts()
        return result

    def membership(self, representative, limit=25, cursor=None):
        validate_membership_params(representative, limit, cursor)
        index = next((i for i in self.representatives if identity(self.population[i]) == representative), None)
        if index is None:
            return _bounded_result({'status': 'stale_reference', 'requested_representative': representative,
                    'snapshot_id': self.snapshot_id, 'snapshot_observed_at': self.observed_at,
                    'refresh_tool': 'get_modes_status'})
        scope = _digest([self.snapshot_id, representative])
        offset = 0
        if cursor is not None:
            try:
                decoded = json.loads(base64.b64decode(cursor, altchars=b'-_', validate=True))
                if (not isinstance(decoded, dict) or set(decoded) != {'scope', 'offset'}
                        or isinstance(decoded['offset'], bool) or not isinstance(decoded['offset'], int)
                        or decoded['offset'] < 0):
                    raise ValueError()
                if decoded['scope'] != scope:
                    return _bounded_result({'status': 'stale_snapshot_or_reference', 'snapshot_id': self.snapshot_id,
                            'snapshot_observed_at': self.observed_at, 'refresh_tool': 'get_modes_status'})
                offset = decoded['offset']
            except (ValueError, TypeError, UnicodeError) as exc:
                raise ConfigurationError('invalid Modes membership cursor') from exc
        indices = self.members[index]
        if offset > len(indices):
            raise ConfigurationError('Modes membership cursor offset exceeds member count')
        result = {'status': 'ok', 'representative': representative, 'snapshot_id': self.snapshot_id,
                  'snapshot_observed_at': self.observed_at, 'score_direction': self.direction,
                  'ordering': 'score direction, lexical SMILES, mol_id, stereo_id',
                  'total': len(indices), 'offset': offset, 'members': [], 'returned': 0,
                  'omitted': len(indices) - offset, 'next_cursor': None, 'has_more': False}
        def pagination():
            following = offset + len(result['members'])
            result.update(returned=len(result['members']), omitted=len(indices) - len(result['members']),
                          has_more=following < len(indices),
                          next_cursor=base64.urlsafe_b64encode(_encoded({'scope': scope, 'offset': following})).decode()
                          if following < len(indices) else None)
        for member in indices[offset:offset + limit]:
            result['members'].append(self.member_record(member))
            pagination()
            if _response_size(result) > MAX_RESPONSE_BYTES:
                result['members'].pop()
                pagination()
                if not result['members']:
                    raise StateError('one Modes membership record exceeds the 8 KiB response ceiling')
                break
        pagination()
        return _bounded_result(result)
