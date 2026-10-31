import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from rdkit import Chem
from rdkit.Chem import AllChem

from crem_agent.analysis import inspect_pose, get_pose_atoms, ligand_atom_mapping_with_preparation
from crem_agent.boundary import RunStore
from crem_agent.chemistry import canonical_smiles, pose_heavy_atom_matches
from crem_agent.cli import build_parser
from crem_agent.cli_config import parse_run_args
from crem_agent.config import RunConfig
from crem_agent.errors import ConfigurationError
from crem_agent.schema import connect
from crem_agent.service import AgentService, initialize_run


@pytest.fixture
def config(tmp_path, monkeypatch):
    crem = tmp_path / 'crem.db'
    crem.write_bytes(b'fixture')
    monkeypatch.setattr('crem_agent.service.CReMDatabase', lambda *a, **kw:
                        SimpleNamespace(info={'version': 2}, fragment_set='chembl33_sa25_noalerts'))
    return RunConfig(output_db=tmp_path / 'run.sqlite', crem_db=crem, n_seeds=2,
                     input_seed_smiles=tmp_path / 'search.smi')


def inputs(tmp_path, pairs=None):
    pairs = pairs or [('amine', 'CN', 'C[NH3+]', -7.7), ('acid', 'CC(=O)O', 'CC(=O)[O-]', -6.5)]
    smiles = tmp_path / 'search.smi'
    # Deliberately reverse file ordering: identity must never come from row position.
    smiles.write_text(''.join(f'{smi} {name}\n' for name, smi, _, _ in reversed(pairs)))
    poses = tmp_path / 'poses.sdf'
    blocks = []
    with Chem.SDWriter(str(poses)) as writer:
        for name, _, form, score in pairs:
            mol = Chem.AddHs(Chem.MolFromSmiles(form))
            assert AllChem.EmbedMolecule(mol, randomSeed=42) == 0
            # Pose atom ordering need not match canonical search SMILES ordering.
            mol = Chem.RenumberAtoms(mol, list(reversed(range(mol.GetNumAtoms()))))
            mol.SetProp('_Name', name)
            mol.SetDoubleProp('docking_score', score)
            writer.write(mol)
            blocks.append(Chem.MolToMolBlock(mol))
    return smiles, poses, blocks


def test_paired_seed_inputs_keep_search_form_separate_from_pose(config, tmp_path):
    _, poses, blocks = inputs(tmp_path)
    initialize_run(config, poses)
    service = AgentService.resume(config.output_db, expected=config)
    with connect(config.output_db, readonly=True) as conn:
        rows = conn.execute('SELECT smi,smi_input,smi_protonated,mol_block,docking_score FROM mols ORDER BY id').fetchall()
    assert [(r[0], r[1], r[2], r[4]) for r in rows] == [
        ('CN', 'C[NH3+]', 'C[NH3+]', -7.7), ('CC(=O)O', 'CC(=O)[O-]', 'CC(=O)[O-]', -6.5)]
    assert [r[3] for r in rows] == blocks
    assert service.repo.generated_success_count() == 0
    for index in (1, 2):
        pose = inspect_pose(service.repo, f'seed-0{index}')
        assert pose['crem_atom_mapping']['status'] in ('exact', 'symmetry_equivalent')
        atoms = get_pose_atoms(service.repo, f'seed-0{index}')['atoms']
        mapped = [a for a in atoms if a['crem_atom_id'] is not None]
        assert len(mapped) == Chem.MolFromSmiles(rows[index - 1][0]).GetNumHeavyAtoms()
    with connect(config.output_db, readonly=True) as conn:
        metrics = [json.loads(r[0]) for r in conn.execute('SELECT metrics_json FROM agent_seed_selection ORDER BY mol_id')]
    assert [m['input_id'] for m in metrics] == ['amine', 'acid']
    assert all('search_smiles_sha256' in m for m in metrics)
    assert service.dock_seeds()['already_complete'] is True


def test_paired_seed_search_is_used_for_crem_generation(config, tmp_path):
    _, poses, _ = inputs(tmp_path)
    initialize_run(config, poses)
    service = AgentService(config.output_db)
    service.start_iteration()
    observed = []

    def generation(smiles, *args):
        observed.append(smiles)
        raise RuntimeError('observed CReM parent')

    service.crem.apply_path = generation
    with pytest.raises(RuntimeError, match='observed CReM parent'):
        service.apply_path(primary_parent_id='seed-01', source_mol_ids=['seed-01'],
                           steps=[{'operation': 'grow'}], event_key='parent-check')
    assert observed == ['CN']


@pytest.mark.parametrize('problem', ['missing', 'extra', 'duplicate', 'missing_id', 'connectivity', 'stereo',
                                   'duplicate_sdf_id', 'missing_sdf_id'])
def test_bad_pairing_rejects_initialization_atomically(config, tmp_path, problem):
    pairs = None
    if problem == 'connectivity':
        pairs = [('amine', 'CO', 'C[NH3+]', -7.7)]
    elif problem == 'stereo':
        pairs = [('amine', 'C[C@H](O)CN', 'C[C@@H](O)C[NH3+]', -7.7)]
    smiles, poses, _ = inputs(tmp_path, pairs)
    if problem == 'missing':
        smiles.write_text('CN wrong-name\nCC(=O)O acid\n')
    elif problem == 'extra':
        smiles.write_text(smiles.read_text() + 'CC extra\n')
    elif problem == 'duplicate':
        smiles.write_text(smiles.read_text() + 'CN amine\n')
    elif problem == 'missing_id':
        smiles.write_text('CN\n')
    elif problem in ('duplicate_sdf_id', 'missing_sdf_id'):
        molecules = list(Chem.SDMolSupplier(str(poses), removeHs=False))
        molecules[1].SetProp('_Name', 'amine' if problem == 'duplicate_sdf_id' else '')
        with Chem.SDWriter(str(poses)) as writer:
            for molecule in molecules:
                writer.write(molecule)
    with pytest.raises(ConfigurationError):
        initialize_run(config, poses)
    assert not config.output_db.exists()
    assert not list(tmp_path.glob('.run.sqlite.init-*'))


@pytest.mark.parametrize('search,pose,match', [
    ('CN', 'C[NH3+]', True), ('CC(=O)O', 'CC(=O)[O-]', True),
    ('c1ccncc1', 'c1cc[nH+]cc1', True), ('C[N+](C)(C)C', 'C[N+](C)(C)C', True),
    ('C[C@H](O)CN', 'C[C@H](O)C[NH3+]', True),
    ('C[C@H](O)CN', 'C[C@@H](O)C[NH3+]', False),
    ('F/C=C/F', 'F/C=C\\F', False), ('CC(=O)O', 'C=C(O)O', False),
    ('CCO', '[13CH3]CO', False), ('CCO', 'CCN', False),
])
def test_pose_correspondence_allows_only_charge_and_hydrogen_differences(search, pose, match):
    mol = Chem.AddHs(Chem.MolFromSmiles(pose))
    mol = Chem.RenumberAtoms(mol, list(reversed(range(mol.GetNumAtoms()))))
    assert bool(pose_heavy_atom_matches(search, mol)) is match
    if match:
        block = Chem.MolToMolBlock(mol)
        mapping = ligand_atom_mapping_with_preparation(search, mol, block, None,
                                                       input_pose_smiles=canonical_smiles(pose))
        assert mapping['status'] in ('exact', 'symmetry_equivalent')
        assert len(mapping['atoms']) == Chem.MolFromSmiles(search).GetNumHeavyAtoms()


def test_search_smiles_is_archived_and_resume_rejects_replacement(config, tmp_path):
    smiles, poses, _ = inputs(tmp_path)
    store = RunStore(tmp_path / 'state', tmp_path / 'exports', strict_external_inputs=False,
                     manage_permissions=False)
    store.initialize('paired', config, poses)
    db = store.db_path('paired')
    archived = db.parent / 'inputs/input-seed-smiles.smi'
    assert archived.read_bytes() == smiles.read_bytes()
    with connect(db, readonly=True) as conn:
        stored = json.loads(conn.execute('SELECT config_json FROM run_metadata').fetchone()[0])
        assert stored['input_seed_smiles'] == 'inputs/input-seed-smiles.smi'
    AgentService.resume(db, expected=config)
    smiles.write_text('CO amine\nCC(=O)O acid\n')
    with pytest.raises(ConfigurationError, match='input_seed_smiles differs'):
        AgentService.resume(db, expected=config)
    smiles.unlink()
    # A genuine resume can omit the original external sidecar and use frozen inputs.
    AgentService.resume(db, expected=replace(config, input_seed_smiles=None))
    assert archived.exists()


def test_input_seed_smiles_cli_yaml_and_automatic_pose_reuse(config, tmp_path):
    inputs(tmp_path)
    yaml = tmp_path / 'settings.yml'
    yaml.write_text('run: paired\nworkspace_root: scratch\ncrem_db: crem.db\nmodel: sonnet\n'
                    'seed_poses: poses.sdf\ninput_seed_smiles: search.smi\n')
    args = parse_run_args(build_parser(), ['isolated-run', '--config', str(yaml)])
    assert args.input_seed_smiles == tmp_path / 'search.smi'
    initialize_run(replace(config, seed_poses=tmp_path / 'poses.sdf'))
    with connect(config.output_db, readonly=True) as conn:
        rows = [tuple(row) for row in conn.execute('SELECT smi,docking_status,mol_block FROM mols ORDER BY id')]
    assert [(r[0], r[1]) for r in rows] == [('CN', 'SUCCESS'), ('CC(=O)O', 'SUCCESS')]
    assert all(r[2] for r in rows)


@pytest.mark.parametrize('suffix', ['.sdf', '.SDF', '.mol'])
def test_structure_seed_input_requires_explicit_search_smiles(config, tmp_path, suffix):
    _, poses, _ = inputs(tmp_path)
    structure = tmp_path / ('input' + suffix)
    structure.write_bytes(poses.read_bytes())
    missing = replace(config, input_seed_smiles=None)
    with pytest.raises(ConfigurationError, match='require --input-seed-smiles'):
        initialize_run(missing, structure)
    assert not config.output_db.exists()
    store = RunStore(tmp_path / 'state', tmp_path / 'exports', strict_external_inputs=False,
                     manage_permissions=False)
    with pytest.raises(ConfigurationError, match='require --input-seed-smiles'):
        store.initialize('missing-search', missing, structure)
    assert not (store.root / 'missing-search').exists()


def test_search_smiles_without_structure_input_is_docked_normally(config, tmp_path):
    inputs(tmp_path)
    initialize_run(config)
    with connect(config.output_db, readonly=True) as conn:
        assert [tuple(r) for r in conn.execute('SELECT smi,docking_status FROM mols ORDER BY smi')] == [
            ('CC(=O)O', 'PENDING'), ('CN', 'PENDING')]


def test_smiles_only_seeds_still_work_without_sidecar(config, tmp_path):
    smiles = tmp_path / 'seeds.smi'
    smiles.write_text('CN amine\nCC(=O)O acid\n')
    normal = replace(config, input_seed_smiles=None)
    initialize_run(normal, smiles)
    with connect(config.output_db, readonly=True) as conn:
        assert [tuple(r) for r in conn.execute('SELECT smi,docking_status FROM mols ORDER BY id')] == [
            ('CN', 'PENDING'), ('CC(=O)O', 'PENDING')]


def test_smiles_only_run_store_archives_one_input_and_docks_normally(config, tmp_path):
    inputs(tmp_path)
    store = RunStore(tmp_path / 'state', tmp_path / 'exports', strict_external_inputs=False,
                     manage_permissions=False)
    store.initialize('smiles-only', config)
    db = store.db_path('smiles-only')
    with connect(db, readonly=True) as conn:
        stored = json.loads(conn.execute('SELECT config_json FROM run_metadata').fetchone()[0])
        assert stored['seed_poses'] is None
        assert stored['input_seed_smiles'] == 'inputs/input-seeds.smi'
        assert [r[0] for r in conn.execute('SELECT docking_status FROM mols')] == ['PENDING', 'PENDING']
    AgentService.resume(db, expected=config)
    assert len(list((db.parent / 'inputs').glob('*.smi'))) == 1


def test_explicit_pose_replacement_is_rejected_on_resume(config, tmp_path):
    _, poses, _ = inputs(tmp_path)
    config = replace(config, seed_poses=poses)
    store = RunStore(tmp_path / 'state', tmp_path / 'exports', strict_external_inputs=False,
                     manage_permissions=False)
    store.initialize('scored', config)
    db = store.db_path('scored')
    AgentService.resume(db, expected=config)
    poses.write_text(poses.read_text() + '\n')
    with pytest.raises(ConfigurationError, match='seed_poses differs'):
        AgentService.resume(db, expected=config)
    poses.unlink()
    AgentService.resume(db, expected=replace(config, seed_poses=None))


@pytest.mark.parametrize('option', ['--input-seeds', '--no-redock', '--no_redock'])
def test_removed_seed_options_fail_clearly(option):
    from crem_agent.cli_support import CLIError
    with pytest.raises(CLIError, match='unrecognized arguments'):
        build_parser().parse_args(['initialize_run', '--output', 'run.sqlite', '--crem-db', 'v2.db', option])


@pytest.mark.parametrize('key,value', [('no_redock', 'true'), ('input_seeds', 'poses.sdf')])
def test_removed_seed_yaml_settings_are_rejected(tmp_path, key, value):
    from crem_agent.cli_support import CLIError
    settings = tmp_path / 'old.yml'
    settings.write_text(f'run: test\nworkspace_root: scratch\ncrem_db: v2.db\nmodel: sonnet\n{key}: {value}\n')
    with pytest.raises(CLIError, match=f'unknown YAML run setting: {key}'):
        parse_run_args(build_parser(), ['isolated-run', '--config', str(settings)])
