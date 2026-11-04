"""Modes semantics, snapshot safety and bounded agent presentation."""
import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from rdkit import Chem, DataStructs
from rdkit.Chem import rdFingerprintGenerator

from conftest import add_seed, add_candidate
from crem_agent.errors import ConfigurationError, StateError
from crem_agent.modes import (FingerprintCache, ModesSnapshot, MAX_RESPONSE_BYTES,
                              _encoded, group_modes)
from crem_agent.repository import RunRepository
from crem_agent.schema import connect
from crem_agent.tool_api import dispatch_tool, tool_mutates, validate_tool_params


CHEMISTRY = ['CCO', 'CCN', 'CCCO', 'CCCCO', 'CCCCCO', 'c1ccccc1', 'Cc1ccccc1',
             'Oc1ccccc1', 'c1ccncc1', 'C1CCCCC1', 'C1CCNCC1', 'CC(=O)O', 'CC(=O)N',
             'CCOC(=O)C', 'C[C@H](O)CC', 'C[C@@H](O)CC']


def row(i, smiles='CCCO', score=-8, iteration=1, parent='seed', status='SUCCESS', stereo=0):
    return dict(id=str(i), stereo_id=stereo, smi=smiles, docking_score=score,
                iteration=iteration, parent_id=parent, docking_status=status)


def snapshot(rows, direction='minimize', cache=None, actions=(), iterations=None):
    return ModesSnapshot(rows, list(actions), ['seed'],
        iterations if iterations is not None else [dict(iteration_id=1, status='DOCKING')],
        direction, cache or FingerprintCache(), '2026-11-03T00:00:00Z', 'run-start')


def seed():
    return row('seed', 'CO', -20, iteration=0, parent=None)


def test_offline_representative_equivalence_and_exact_smiles_deduplication():
    # Independent transcription of offline modes(): score/smi sort, exact-SMILES
    # deduplication, greedy taken-mask and BulkTanimoto >=0.5.
    rows = [row(i, smi, -10 + i / 10) for i, smi in enumerate(CHEMISTRY)]
    rows += [row('duplicate', CHEMISTRY[0], -9)]
    s = snapshot([seed(), *reversed(rows)])
    ordered = sorted(rows, key=lambda r: (r['docking_score'], r['smi'], r['id'], r['stereo_id']))
    unique = list({r['smi']: r for r in reversed(ordered)}.values())
    unique.sort(key=lambda r: (r['docking_score'], r['smi'], r['id'], r['stereo_id']))
    generator = rdFingerprintGenerator.GetMorganGenerator(radius=3, fpSize=2048)
    fps = [generator.GetFingerprint(Chem.MolFromSmiles(r['smi'])) for r in unique]
    taken = [False] * len(unique)
    expected = []
    for i, fp in enumerate(fps):
        if taken[i]:
            continue
        expected.append(unique[i]['id'])
        taken[i] = True
        for j, other in enumerate(fps):
            if not taken[j] and DataStructs.TanimotoSimilarity(fp, other) >= 0.5:
                taken[j] = True
    assert [s.population[i]['id'] for i in s.representatives] == expected
    assert s.status()['exact_smiles_duplicates_collapsed'] == 1
    assert len(s.members) == len(expected)
    assert sum(map(len, s.members.values())) == len(unique)
    # Chirality stays disabled exactly as in the reference; distinct isomeric
    # SMILES survive deduplication and retain their full record identities.
    assert s.cache.get(CHEMISTRY[-1]) == s.cache.get(CHEMISTRY[-2])
    assert {r['smi'] for r in s.population} >= set(CHEMISTRY[-2:])


def test_live_offline_function_equivalence_when_reference_is_available():
    path = Path('/home/sany/Workspace/Projects/articles/crem-agent/scripts/analyze_tool_settings.py')
    if not path.exists():
        pytest.skip('external offline reference is not installed')
    np = pytest.importorskip('numpy')
    pd = pytest.importorskip('pandas')
    from functools import lru_cache
    tree = ast.parse(path.read_text())
    nodes = [node for node in tree.body if
             isinstance(node, ast.FunctionDef) and node.name in {'fingerprint', 'modes'} or
             isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'FP' for t in node.targets)]
    namespace = dict(np=np, pd=pd, lru_cache=lru_cache, Chem=Chem,
                     DataStructs=DataStructs, rdFingerprintGenerator=rdFingerprintGenerator)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), 'exec'), namespace)
    rows = [row(i, smi, -10 + i / 10) for i, smi in enumerate(CHEMISTRY)]
    rows.append(row('duplicate', CHEMISTRY[0], -5))
    expected = namespace['modes'](pd.DataFrame(rows))['id'].tolist()
    s = snapshot([seed(), *rows])
    assert [s.population[i]['id'] for i in s.representatives] == expected


@pytest.mark.parametrize('direction,sign', [('minimize', -1), ('maximize', 1)])
def test_competitive_boundary_subset_equivalence_and_ranked_top_ten(direction, sign):
    rows = [row(i, smi, sign * (10 - i / 10)) for i, smi in enumerate(CHEMISTRY)]
    s = snapshot([seed(), *rows], direction)
    assert s.cutoff == sign * 9
    assert 10 in s.competitive and 11 not in s.competitive
    subset = [r for r in s.population if s.in_band(r['docking_score'])]
    reps, assigned = group_modes(subset, s.cache)
    assert [subset[i]['id'] for i in reps] == [s.population[i]['id'] for i in s.competitive_reps]
    assert [subset[assigned[i]]['id'] for i in range(len(subset))] == [
        s.population[s.assignment[i]]['id'] for i in sorted(s.competitive)]
    result = s.status()
    returned = result['top_generated_returned']
    assert 0 < returned <= 10
    assert [r['identity']['mol_id'] for r in result['top_generated']] == [str(i) for i in range(returned)]
    assert result['top_generated_omitted'] == len(rows) - returned
    assert result['details_truncated'] is (returned < 10)
    assert result['top_generated'][0]['gap_from_best'] == 0
    assert result['top_generated'][1]['gap_from_best'] == pytest.approx(.1)
    assert result['best_seed']['identity']['mol_id'] == 'seed'
    assert result['eligible_generated_count'] == len(rows)


def test_tanimoto_boundary_first_cover_and_not_connected_components():
    # A-B=0.5, B-C=0.5, A-C<0.5: C remains a second representative.
    fps = []
    for bits in ([0, 1, 2], [1, 2, 3], [2, 3, 4]):
        fp = DataStructs.ExplicitBitVect(8)
        for bit in bits:
            fp.SetBit(bit)
        fps.append(fp)
    cache = SimpleNamespace(get=lambda smi: fps[int(smi)])
    reps, assigned = group_modes([{'smi': str(i)} for i in range(3)], cache)
    assert reps == [0, 2] and assigned == [0, 0, 2]
    reps, assigned = group_modes([{'smi': str(i)} for i in [0, 2, 1]], cache)
    assert reps == [0, 1] and assigned == [0, 1, 0]  # B belongs to first covering A.
    reps, assigned = group_modes([{'smi': str(i)} for i in [1, 0, 2]], cache)
    assert reps == [0] and assigned == [0, 0, 0]  # Better B can reduce two Modes to one.


def test_ties_use_smiles_then_full_identity_and_empty_exclusions():
    rows = [seed(), row('b', 'CCCO'), row('a', 'CCCO', stereo=2),
            row('z', 'CCN'), row('failed', 'CCC', None, status='FAILED'),
            row('pending', 'CC', None, status='PENDING'),
            row('not-docked', 'C', None, status='NOT_DOCKED'),
            row('invalid', 'N', float('inf'))]
    s = snapshot(rows)
    assert [r['id'] for r in s.population] == ['a', 'z']
    result = s.status()
    assert result['exclusions'] == dict(failed=1, pending=1, not_docked=1, invalid_success_score=1)
    assert result['seed_count'] == 1 and result['valid_scored_seed_count'] == 1
    assert result['successful_generated_evaluations'] == 3
    assert result['top_generated'][0]['identity'] == dict(mol_id='a', stereo_id=2)
    empty = snapshot([]).status()
    assert empty['total_modes'] == 0 and empty['best_generated'] is None and empty['competitive_cutoff'] is None
    assert empty['best_seed'] is None and empty['recent_window']['actual_evaluations'] == 0


def test_recent_whole_iterations_partial_failed_and_failure_only_tail():
    rows = [seed()]
    rows += [row(i, 'C' * (i + 2) + 'O', -8, iteration=1) for i in range(20)]
    rows += [row(i, 'C' * (i + 2) + 'O', -8, iteration=2) for i in range(20, 40)]
    rows += [row('pending', 'N', None, iteration=3, status='PENDING')]
    s = snapshot(rows, iterations=[dict(iteration_id=1, status='FAILED'),
                 dict(iteration_id=2, status='DOCKING'), dict(iteration_id=3, status='GENERATING')])
    result = s.status()
    assert result['recent_window']['actual_evaluations'] == 40
    assert result['recent_window']['overshoot'] == 10
    assert result['recent_window']['iteration_min'] == 1 and result['recent_window']['iteration_max'] == 3
    assert result['recent_window']['exclusions']['pending'] == 1
    assert sum(s.recent_counts.values()) == 40
    failed = snapshot([row('failed', status='FAILED', score=None)]).status()
    assert failed['recent_window']['actual_evaluations'] == 0 and failed['exclusions']['failed'] == 1


def test_roots_missing_ambiguous_cycles_and_link_primary_parent():
    rows = [seed(), row('other-seed', 'N', -6, iteration=0, parent=None),
            row('a', parent='seed'), row('b', 'CCCCO', parent='a'),
            row('missing', 'CCN', parent='absent'), row('cycle1', 'CCC', parent='cycle2'),
            row('cycle2', 'CCCC', parent='cycle1'), row('amb', 'CC', parent='dup'),
            row('dup', 'C', stereo=1), row('dup', 'O', stereo=2)]
    s = snapshot(rows, actions=[dict(action_id=1, final_mol_id='b', primary_parent_mol_id='a')])
    by_id = {r['id']: r for r in rows}
    assert s.primary_root(by_id['b'])['primary_root']['mol_id'] == 'seed'
    assert s.primary_root(by_id['missing'])['provenance_limitation'] == 'missing_parent'
    assert s.primary_root(by_id['cycle1'])['provenance_limitation'] == 'cycle'
    assert s.primary_root(by_id['amb'])['provenance_limitation'] == 'ambiguous_parent'
    # Additional sources do not participate in primary ancestry.
    assert s.primary_root(by_id['b'])['primary_root']['mol_id'] != 'other-seed'


def test_membership_pages_stale_representative_and_snapshot_changes():
    cache = FingerprintCache()
    rows = [seed(), *[row(i, 'C' * (i + 4) + 'O', -8 + i / 100) for i in range(12)]]
    s = snapshot(rows, cache=cache)
    rep = s.record(s.population[s.representatives[0]])['identity']
    pages, cursor = [], None
    while True:
        page = s.membership(rep, limit=2, cursor=cursor)
        assert len(_encoded(page)) <= MAX_RESPONSE_BYTES
        pages.extend(page['members'])
        if not page['has_more']:
            break
        cursor = page['next_cursor']
    expected = s.members[s.representatives[0]]
    assert [p['identity'] for p in pages] == [s.member_record(i)['identity'] for i in expected]
    assert s.membership(dict(mol_id='absent', stereo_id=0))['status'] == 'stale_reference'
    cursor = s.membership(rep, limit=1)['next_cursor']
    assert cursor is not None
    rows[1]['docking_score'] = -9
    changed = snapshot(rows, cache=cache)
    assert changed.membership(rep, cursor=cursor)['status'] == 'stale_snapshot_or_reference'
    # A new, better near-identical molecule can replace a representative.
    replaced = snapshot([*rows, row('better', rows[1]['smi'], -11)], cache=cache)
    assert replaced.membership(rep)['status'] == 'stale_reference'
    assert cache.fingerprint.cache_info().hits > 0
    assert cache.fingerprint.cache_info().maxsize == 4096


def test_response_and_nested_root_bounds_are_explicit():
    rows = [row(f'root-{i}', 'N' + 'C' * (i + 1), -7, iteration=0, parent=None) for i in range(20)]
    rows += [row(f'child-{i}', 'O' + 'C' * (i + 8), -8, parent=f'root-{i}') for i in range(20)]
    s = snapshot(rows)
    result = s.status()
    assert len(_encoded(result)) <= MAX_RESPONSE_BYTES
    for rep in result['competitive_representatives']:
        assert len(rep['primary_roots']) <= 5
        assert rep['primary_roots_total'] == rep['primary_roots_returned'] + rep['primary_roots_omitted']
    for name in ['competitive_representatives', 'top_generated']:
        assert result[name + '_total'] == result[name + '_returned'] + result[name + '_omitted']
    # Large identities are omitted whole, never truncated to fit.
    s = snapshot([row('long' * 2000)])
    with pytest.raises(StateError, match='ceiling'):
        s.status()


@pytest.mark.parametrize('params', [dict(representative={}), dict(representative={'mol_id': 'a'}),
    dict(representative={'mol_id': 'a', 'stereo_id': True}),
    dict(representative={'mol_id': 'a', 'stereo_id': 0}, limit=True),
    dict(representative={'mol_id': 'a', 'stereo_id': 0}, limit=101),
    dict(representative={'mol_id': 'a', 'stereo_id': 0}, cursor=3)])
def test_strict_parameters(params):
    with pytest.raises(ConfigurationError):
        validate_tool_params('get_mode_members', params)


def test_readonly_tools_shared_batch_snapshot_and_cache_lifecycle(repo):
    add_seed(repo)
    repo.start_iteration()
    mol_id = add_candidate(repo, 1, 'CCCCO')
    repo.set_docking_result(mol_id, {'docking_score': -8})
    with connect(repo.path, readonly=True) as conn:
        before = list(conn.iterdump())
    service = SimpleNamespace(repo=repo)
    result = dispatch_tool(service, 'get_modes_status', {})
    rep = result['competitive_representatives'][0]['identity']
    assert dispatch_tool(service, 'get_mode_members', {'representative': rep})['total'] == 1
    progress = repo.docking_progress(1, [mol_id])
    assert progress['modes']['snapshot_id'] == result['snapshot_id']
    assert progress['scope'] == 'batch' and progress['total_candidates'] == 1
    assert not tool_mutates('get_modes_status', {}) and not tool_mutates('get_mode_members', {})
    with connect(repo.path, readonly=True) as conn:
        assert list(conn.iterdump()) == before
    another = RunRepository(repo.path)
    another.modes_status()
    assert another._modes_cache is not repo._modes_cache
    with connect(repo.path) as conn:
        conn.execute('UPDATE mols SET docking_score=-9 WHERE id=?', (mol_id,))
    updated = repo.modes_status()
    assert updated['snapshot_id'] != result['snapshot_id']
    assert updated['best_generated']['raw_docking_score'] == -9
    assert repo._modes_cache.fingerprint.cache_info().hits > 0


def test_cache_is_bounded_and_keys_include_complete_configuration():
    cache = FingerprintCache()
    assert cache.configuration['rdkit_version']
    assert cache.configuration['generator']
    calls = []
    # Avoid expensive synthetic chemistry: exercise the real LRU with a dummy generator.
    cache.generator = SimpleNamespace(GetFingerprint=lambda mol: calls.append(mol) or mol)
    from unittest.mock import patch
    with patch('crem_agent.modes.Chem.MolFromSmiles', side_effect=lambda smi: smi):
        for i in range(4100):
            cache.get(f'fixture-{i}')
        assert cache.fingerprint.cache_info().currsize == 4096
        cache.get('fixture-0')
        assert len(calls) == 4101  # oldest entry was evicted
    with pytest.raises(StateError, match='configuration mismatch'):
        cache.fingerprint('different-config', 'CCO')


def test_invalid_eligible_smiles_fail_clearly_instead_of_silent_exclusion():
    with pytest.raises(StateError, match='invalid SMILES'):
        snapshot([row('bad', 'not-a-smiles')])


def test_byte_ceiling_trims_whole_optional_details_and_pages():
    # Enough bounded identities to exceed the limit only through optional details.
    rows = [seed(), *[row(str(i) + 'x' * 180, 'C' * (i + 6) + 'O', -8) for i in range(40)]]
    s = snapshot(rows)
    status = s.status()
    assert len(_encoded(status)) <= MAX_RESPONSE_BYTES
    assert status['details_truncated']
    assert status['top_generated_returned'] < 10
    assert all(len(item['identity']['mol_id']) >= 181 for item in status['top_generated'])
    rep = status['best_generated']['identity']
    page = s.membership(rep, limit=100)
    assert len(_encoded(page)) <= MAX_RESPONSE_BYTES
    assert 0 < page['returned'] < page['total'] and page['has_more']
    assert page['next_cursor']
    assert page['total'] == page['returned'] + page['omitted']


def test_cursor_cannot_switch_representative_and_invalid_cursors_fail():
    rows = [seed(), row('a', 'CCCCCCO', -9), row('b', 'CCCCCCCO', -8.9),
            row('c', 'c1ccccc1', -8.8)]
    s = snapshot(rows)
    first = s.record(s.population[0])['identity']
    page = s.membership(first, limit=1)
    other = s.record(s.population[s.representatives[-1]])['identity']
    assert other != first
    assert s.membership(other, cursor=page['next_cursor'])['status'] == 'stale_snapshot_or_reference'
    with pytest.raises(ConfigurationError, match='cursor'):
        s.membership(first, cursor='malformed!')


def test_conflicting_and_ambiguous_actions_never_guess_roots():
    child = row('child', 'CCCCO')
    conflicting = snapshot([seed(), child], actions=[dict(action_id=1,
        final_mol_id='child', primary_parent_mol_id='other')])
    assert conflicting.primary_root(child)['provenance_limitation'] == 'conflicting_primary_parent'
    ambiguous = snapshot([seed(), child], actions=[dict(action_id=i,
        final_mol_id='child', primary_parent_mol_id='seed') for i in (1, 2)])
    assert ambiguous.primary_root(child)['provenance_limitation'] == 'ambiguous_ancestry'


def test_live_database_snapshot_remains_consistent_after_concurrent_write(repo):
    add_seed(repo)
    repo.start_iteration()
    mol_id = add_candidate(repo, 1, 'CCCCO')
    repo.set_docking_result(mol_id, {'docking_score': -8})
    with connect(repo.path, readonly=True) as reader:
        reader.execute('BEGIN')
        reader.execute('SELECT id FROM run_metadata').fetchone()  # pin snapshot
        with connect(repo.path) as writer:
            writer.execute('UPDATE mols SET docking_score=-9 WHERE id=?', (mol_id,))
        pinned = repo._modes_snapshot(reader).status()
    assert pinned['best_generated']['raw_docking_score'] == -8
    assert repo.modes_status()['best_generated']['raw_docking_score'] == -9


def test_manifest_and_contract_keep_modes_descriptive():
    from crem_agent.autonomous import _load_template, _tool_manifest
    tools = _tool_manifest()['tools']
    assert 'get_modes_status' in tools and 'get_mode_members' in tools
    assert 'stale' in tools['get_mode_members']['notes']
    assert 'not scientific success requirements' in tools['get_top100_status']['notes']
    contract = ' '.join(_load_template('contract').split())
    assert 'Use Modes statistics to assess productive chemical coverage.' in contract
    assert 'Do not generate weak candidates merely to increase the number of Modes.' in contract
    assert 'not scientific success requirements' in contract
    with pytest.raises(ConfigurationError):
        validate_tool_params('get_modes_status', {'limit': 5})


def test_cli_output_ceiling_includes_envelope_indentation_and_newline(monkeypatch, capsys):
    from crem_agent import cli
    s = snapshot([seed(), *[row(i, smi, -10 + i / 10) for i, smi in enumerate(CHEMISTRY)]])
    monkeypatch.setattr(cli, 'rpc_call', lambda *args, **kwargs: s.status())
    assert cli.main(['call', '--run', 'fixture', 'get_modes_status', '--json', '{}']) == 0
    output = capsys.readouterr().out
    assert output.endswith('\n')
    assert len(output.encode('utf-8')) <= MAX_RESPONSE_BYTES
    result = json.loads(output)['result']
    assert result['eligible_generated_count'] == len(CHEMISTRY)
    assert result['details_truncated']
    assert result['top_generated_returned'] + result['top_generated_omitted'] == len(CHEMISTRY)
    assert [r['identity']['mol_id'] for r in result['top_generated']] == [
        str(i) for i in range(result['top_generated_returned'])]


def test_cli_membership_ceiling_preserves_complete_paginated_members(monkeypatch, capsys):
    from crem_agent import cli
    s = snapshot([seed(), *[row(str(i) + 'x' * 180, 'C' * (i + 6) + 'O', -8) for i in range(40)]])
    representative = s.status()['best_generated']['identity']
    monkeypatch.setattr(cli, 'rpc_call', lambda socket, run, tool, params, **kwargs: s.membership(**params))
    members, cursor = [], None
    while True:
        params = dict(representative=representative, limit=100, cursor=cursor)
        assert cli.main(['call', '--run', 'fixture', 'get_mode_members', '--json', json.dumps(params)]) == 0
        output = capsys.readouterr().out
        assert output.endswith('\n')
        assert len(output.encode('utf-8')) <= MAX_RESPONSE_BYTES
        page = json.loads(output)['result']
        assert page['status'] == 'ok' and page['returned'] > 0
        assert page['total'] == page['returned'] + page['omitted']
        members.extend(page['members'])
        if not page['has_more']:
            break
        cursor = page['next_cursor']
    indices = s.members[s.representatives[0]]
    assert [r['identity'] for r in members] == [s.member_record(i)['identity'] for i in indices]
    # Stale-reference responses pass through the same rendering bound.
    params = dict(representative=dict(mol_id='absent', stereo_id=0))
    assert cli.main(['call', '--run', 'fixture', 'get_mode_members', '--json', json.dumps(params)]) == 0
    output = capsys.readouterr().out
    assert len(output.encode('utf-8')) <= MAX_RESPONSE_BYTES
    assert json.loads(output)['result']['status'] == 'stale_reference'


def test_top_ten_still_returned_without_diversity_filtering_when_they_fit():
    rows = [row(i, 'C' * (i + 6) + 'O', -8 + i / 100) for i in range(12)]
    result = snapshot([seed(), *rows]).status()
    assert len(result['top_generated']) == 10
    assert [r['identity']['mol_id'] for r in result['top_generated']] == [str(i) for i in range(10)]
    assert len({json.dumps(r['representative']) for r in result['top_generated']}) < 10


def test_shared_cli_renderer_preserves_existing_output(capsys):
    from crem_agent.cli import _print
    value = {'ok': True, 'result': {'text': 'α', 'values': [1, None]}}
    _print(value)
    assert capsys.readouterr().out == json.dumps(value, indent=2, sort_keys=True, default=str) + '\n'
