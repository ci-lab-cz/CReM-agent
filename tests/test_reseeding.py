import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest

from conftest import add_seed, issue_candidate_token
from crem_agent.cli import main as cli_main
from crem_agent.config import RunConfig
from crem_agent.docking import FakeDockingAdapter, dock_pending
from crem_agent.errors import BudgetError, ConfigurationError, DuplicateMoleculeError, StateError
from crem_agent.repository import RunRepository
from crem_agent.schema import SCHEMA_VERSION, connect, schema_version
from crem_agent.service import AgentService
from crem_agent.tool_api import dispatch_tool, tool_mutates, validate_tool_params
from crem_agent.transformation_export import transformation_records


@pytest.fixture
def service(repo,monkeypatch):
    with connect(repo.path) as conn:
        conn.execute('UPDATE run_metadata SET config_json=?,max_dock_batch=5,max_successful_dockings=3',
                     (json.dumps(dict(seed_allowance=4,initial_seed_target=2)),))
    service=AgentService(repo.path)
    fragments={1:'CCO',2:'CCN',3:'CCC',4:'CCCO',5:'CCCN'}
    monkeypatch.setattr(service.crem,'seed_fragment',lambda fragment_id,membership_row_id:
        {'capped_smiles':fragments[fragment_id],'core_smi':fragments[fragment_id]})
    return service


def select(service,ids):
    return service.select_crem_seeds([dict(fragment_id=i,membership_row_id=i*10,rationale='pocket hypothesis') for i in ids])


def start(service):
    select(service,[1,2])
    service.finalize_initial_seeds()
    service.dock_seeds(fake=True)
    return service.start_iteration()['iteration_id']


def introduce(service,iteration=1,key='new-root',fragment=3):
    return service.introduce_seed(iteration=iteration,event_key=key,fragment_id=fragment,
        membership_row_id=fragment*10,rationale='complementary pocket motif')


def finish(service,iteration):
    return service.finish_iteration(iteration,observation='fixture',conclusion='fixture',
        ranking_method=None,state={'current_strategy':{},'next_step_priorities':[]})


def candidate(repo,iteration,smiles,parent='seed-01'):
    path=[dict(operation='grow',radius=3,parameters={},product_smiles=smiles)]
    token=issue_candidate_token(repo,parent=parent,source_mol_ids=[parent],path=path,
        final_smiles=smiles,iteration=iteration)
    return repo._insert_candidate_action(iteration=iteration,hypothesis_id=None,primary_parent_id=parent,
        source_mol_ids=[parent],final_smiles=smiles,path=path,rationale='test',expected_effect='test',
        deterministic_seed=1,candidate_token=token)


def test_optional_initial_selection_is_recommended_not_exact_and_explicit(service):
    assert service.seed_status()['recommended_initial_seeds']==2
    with pytest.raises(StateError): service.finalize_initial_seeds()
    select(service,[1])
    with pytest.raises(StateError,match='finalize'): service.start_iteration()
    with pytest.raises(StateError): service.dock_seeds(fake=True)
    first=service.finalize_initial_seeds()
    assert first==service.finalize_initial_seeds()
    assert first['initial_seeds']==1 and first['remaining_seed_allowance']==3
    with pytest.raises(StateError,match='closed'): select(service,[2])
    service.dock_seeds(fake=True)
    assert service.start_iteration()['iteration_id']==1


def test_seed_only_iteration_resume_budget_export_and_new_root_descendants(service):
    iteration=start(service)
    old=service.repo.known_smiles()
    before=service.repo.budget_status()
    event=introduce(service)
    assert event==introduce(service)
    assert service.repo.known_smiles()>old
    state=service.inspect_run_state()
    assert state['introduced_seeds']==1 and state['initial_seeds']==2
    assert state['pending_seed_introductions'][0]['mol_id']==event['mol_id']
    assert service.repo.budget_status()['remaining']==before['remaining']==3
    with pytest.raises(StateError): finish(service,iteration)
    # A new service process discovers the same pending molecule; it does not reinsert it.
    resumed=AgentService(service.db_path)
    assert resumed.inspect_run_state()['pending_seed_introductions']==state['pending_seed_introductions']
    docking=resumed.dock_pending(iteration,fake=True)
    assert docking['progress']['seed_outcomes']['successful']==1
    assert docking['progress']['modes']['eligible_generated_count']==0
    seed_modes=resumed.repo.modes_status()
    assert seed_modes['seed_count']==3 and seed_modes['valid_scored_seed_count']==3
    assert seed_modes['recent_window']['actual_evaluations']==0
    assert resumed.repo.generated_success_count()==0
    assert resumed.seed_status()['introduced_seed_backend_invocations']==1
    diag=resumed.repo.search_diagnostics()
    assert diag['recent_outcomes']['successful_scored']==0
    finish(resumed,iteration)
    second=resumed.start_iteration()['iteration_id']
    child=candidate(resumed.repo,second,'CCCC',parent=event['mol_id'])
    resumed.dock_pending(second,fake=True)
    assert resumed.repo.generated_success_count()==1
    modes=resumed.repo.modes_status()
    assert modes['eligible_generated_count']==1 and modes['seed_count']==3
    assert modes['recent_window']['actual_evaluations']==1
    assert modes['top_generated'][0]['primary_root']=={'mol_id':event['mol_id'],'stereo_id':0}
    members=resumed.repo.mode_members(modes['top_generated'][0]['representative'])
    assert members['total']==1 and members['members'][0]['identity']['mol_id']==child
    rows={r['identity']['mol_id']:r for r in transformation_records(resumed.db_path,'test')['molecules']}
    assert rows[event['mol_id']]['origin']=='introduced_seed'
    assert rows[event['mol_id']]['iteration']==1
    assert rows[event['mol_id']]['seed_introduction']['event_key']=='new-root'
    source=json.loads(rows[event['mol_id']]['seed_introduction']['source_json'])
    assert source['metrics']['membership_row_id']==30 and source['metrics']['seed_radius']==3
    assert rows[child]['primary_root']['identity']['mol_id']==event['mol_id']
    assert rows[child]['root_origin']['initial_vs_later_seed']=='introduced'
    assert rows[child]['lineage_depth']==1 and rows[child]['cumulative_transformation_steps']==1
    assert resumed.repo.search_diagnostics()['primary_root_lineages']['groups'][0]['root_id']==event['mol_id']


def test_safe_point_idempotency_conflicts_duplicates_and_lifetime_limit(service):
    start(service); event=introduce(service)
    with pytest.raises(ConfigurationError,match='different content'):
        introduce(service,key='new-root',fragment=4)
    with pytest.raises(StateError,match='before any molecules'):
        introduce(service,key='other',fragment=4)
    service.dock_pending(1,fake=True); finish(service,1)
    service.start_iteration()
    with pytest.raises(DuplicateMoleculeError): introduce(service,iteration=2,key='duplicate',fragment=1)
    assert service.seed_status()['lifetime_seeds']==3
    introduce(service,iteration=2,key='fourth',fragment=4)
    service.dock_pending(2,fake=True); finish(service,2)
    service.start_iteration()
    assert introduce(service)=={**event,'docking_status':'SUCCESS','docking_score':
        service.repo.molecule(event['mol_id'])['molecule']['docking_score']}
    with pytest.raises(StateError,match='allowance exhausted'):
        introduce(service,iteration=3,key='fifth',fragment=5)
    assert service.seed_status()['lifetime_seeds']==4


def test_transient_terminal_failure_and_interruption_reuse_logical_seed(service):
    start(service); event=introduce(service); mol_id=event['mol_id']
    dock_pending(service.repo,1,1,'qvina',FakeDockingAdapter(transient_failures={mol_id}))
    assert service.seed_status()['introduced_seed_outcomes']=={'PENDING':1}
    class Interrupt:
        def dock(self,*args):
            raise KeyboardInterrupt
            yield
    with pytest.raises(KeyboardInterrupt): dock_pending(service.repo,1,1,'qvina',Interrupt())
    assert introduce(service)['mol_id']==mol_id
    dock_pending(service.repo,1,1,'qvina',FakeDockingAdapter(failures={mol_id}))
    assert service.seed_status()['introduced_seed_outcomes']=={'FAILED':1}
    assert service.seed_status()['introduced_seed_backend_invocations']==3
    assert service.seed_status()['lifetime_seeds']==3
    assert service.repo.budget_status()['remaining']==3
    assert introduce(service)['docking_status']=='FAILED'


def test_pending_generated_outputs_reserve_capacity_failure_releases_it(service):
    start(service)
    with connect(service.db_path) as conn:
        conn.execute('UPDATE run_metadata SET max_successful_dockings=1')
    first=candidate(service.repo,1,'CCCC')
    assert service.repo.budget_status()['available_generated_outputs']==0
    assert service.repo.budget_status()['remaining']==1
    with pytest.raises(BudgetError,match='reserved'): candidate(service.repo,1,'CCCCC')
    service.repo.set_docking_result(first,None,'failed')
    second=candidate(service.repo,1,'CCCCC')
    service.repo.set_docking_result(second,{'docking_score':-8})
    assert service.repo.budget_status()['remaining']==0
    with pytest.raises(BudgetError): candidate(service.repo,1,'CCCCCC')


def test_introduced_seed_occupies_batch_slot_and_later_submission_blocks_reseeding(service):
    start(service)
    with connect(service.db_path) as conn: conn.execute('UPDATE run_metadata SET max_dock_batch=1')
    introduce(service)
    with pytest.raises(BudgetError,match='batch limit'): candidate(service.repo,1,'CCCC')
    service.dock_pending(1,fake=True); finish(service,1); service.start_iteration()
    candidate(service.repo,2,'CCCC')
    with pytest.raises(StateError,match='STARTED'): introduce(service,iteration=2,key='later',fragment=4)


def test_acceptance_rollback_and_concurrent_idempotent_submissions(service):
    start(service)
    with connect(service.db_path) as conn:
        conn.execute("CREATE TRIGGER fail_intro BEFORE INSERT ON agent_seed_introductions BEGIN SELECT RAISE(ABORT,'injected'); END")
    with pytest.raises(sqlite3.IntegrityError,match='injected'): introduce(service)
    assert service.seed_status()['lifetime_seeds']==2
    with connect(service.db_path) as conn: conn.execute('DROP TRIGGER fail_intro')
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda _:introduce(service),range(2)))
    assert results[0]==results[1]
    assert service.seed_status()['lifetime_seeds']==3


def test_stop_retains_allowance_and_event_provenance(service):
    start(service); event=introduce(service)
    service.stop_run('ERROR','operator stop before evaluation')
    assert service.seed_status()['lifetime_seeds']==3
    with connect(service.db_path,readonly=True) as conn:
        assert conn.execute('SELECT docking_status FROM mols WHERE id=?',(event['mol_id'],)).fetchone()[0]=='NOT_DOCKED'
        assert conn.execute('SELECT COUNT(*) FROM agent_seed_evaluation_attempts').fetchone()[0]==0


def test_disabled_mode_and_migration_keep_legacy_policy(repo,tmp_path,capsys):
    service=AgentService(repo.path)
    assert service.seed_status()['reseeding_enabled'] is False
    with pytest.raises(StateError): service.finalize_initial_seeds()
    with pytest.raises(StateError): introduce(service)
    with connect(repo.path) as conn:
        for table in ('agent_seed_evaluation_attempts','agent_seed_introductions','run_seed_state'):
            conn.execute('DROP TABLE '+table)
        conn.execute('UPDATE schema_migrations SET version=22')
    with pytest.raises(ConfigurationError,match='ordinary resume'): AgentService.resume(repo.path)
    assert cli_main(['migrate-run-schema','--db',str(repo.path)])==0
    capsys.readouterr()
    assert schema_version(repo.path)==SCHEMA_VERSION
    assert AgentService(repo.path).seed_status()['reseeding_enabled'] is False


def test_new_tools_are_mutations_and_strictly_validated():
    for tool in ('introduce_seed','finalize_initial_seeds'):
        assert tool_mutates(tool,{}) is True
    with pytest.raises(ConfigurationError): validate_tool_params('finalize_initial_seeds',{'selections':[]})
    payload=dict(iteration=1,event_key='x',fragment_id=1,membership_row_id=1,rationale='test')
    for field in ('iteration','fragment_id','membership_row_id'):
        with pytest.raises(ConfigurationError): validate_tool_params('introduce_seed',{**payload,field:True})


def test_concurrent_generated_submissions_cannot_oversubscribe(service):
    start(service)
    with connect(service.db_path) as conn:
        conn.execute('UPDATE run_metadata SET max_successful_dockings=1')
    def submit(smiles):
        try:
            return candidate(service.repo,1,smiles)
        except BudgetError:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(submit,['CCCC','CCCCC']))
    assert sum(result is not None for result in results)==1
    assert service.repo.budget_status()['reserved_generated_outputs']==1


def test_different_concurrent_seed_events_cannot_exceed_allowance(service):
    start(service)
    with connect(service.db_path) as conn:
        conn.execute('UPDATE run_metadata SET config_json=?',(json.dumps(dict(seed_allowance=3,initial_seed_target=2)),))
    def submit(fragment):
        try:
            return introduce(service,key=f'event-{fragment}',fragment=fragment)
        except StateError:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(submit,[3,4]))
    assert sum(result is not None for result in results)==1
    assert service.seed_status()['lifetime_seeds']==3


def test_introduced_incumbent_updates_diagnostic_without_rewriting_baseline(service):
    start(service)
    with connect(service.db_path,readonly=True) as conn:
        baseline=conn.execute('SELECT best_score_before FROM agent_iterations WHERE iteration_id=1').fetchone()[0]
    event=introduce(service)
    service.repo.set_docking_result(event['mol_id'],{'docking_score':-100})
    diag=service.repo.search_diagnostics()
    assert diag['recent_outcomes']['successful_scored']==0
    assert diag['best_seed']['mol_id']==event['mol_id']
    assert diag['iteration_grouped_no_improvement']['last_incumbent_improving_iteration']==1
    assert diag['window_start_frozen_incumbent']==baseline
    assert diag['iteration_grouped_no_improvement']['successful_evaluations_in_strictly_later_iterations']==0


def test_recover_attempt_after_result_persisted_before_runner_exit(service):
    start(service); event=introduce(service)
    with connect(service.db_path) as conn:
        conn.execute('INSERT INTO agent_seed_evaluation_attempts(mol_id,started_at) VALUES (?,?)',(event['mol_id'],'fixture'))
    service.repo.set_docking_result(event['mol_id'],{'docking_score':-10})
    with connect(service.db_path) as conn:
        conn.execute("UPDATE agent_iterations SET status='DOCKING' WHERE iteration_id=1")
    result=service.dock_pending(1,fake=True)
    assert result['already_complete']
    with connect(service.db_path,readonly=True) as conn:
        row=conn.execute('SELECT ended_at,outcome FROM agent_seed_evaluation_attempts').fetchone()
        assert row['ended_at'] and row['outcome']=='SUCCESS'
        assert conn.execute('SELECT COUNT(*) FROM agent_seed_introductions').fetchone()[0]==1


def test_optional_configuration_cli_yaml_and_validation(service,tmp_path):
    from crem_agent.cli import build_parser
    from crem_agent.cli_config import parse_run_args
    settings=tmp_path/'settings.yml'
    settings.write_text('seed_allowance: 10\ninitial_seed_target: 5\nmax_successful_dockings: 100\n')
    args=parse_run_args(build_parser(),['initialize_run','--config',str(settings),'--output',str(tmp_path/'run.sqlite'),
        '--crem-db',service.metadata['crem_db_path']])
    assert (args.seed_allowance,args.initial_seed_target,args.max_successful_dockings)==(10,5,100)
    config=RunConfig(output_db=tmp_path/'run.sqlite',crem_db=service.crem.path,seed_allowance=10)
    config.validate()
    for changes in ({'seed_allowance':True},{'seed_allowance':0},{'seed_allowance':3,'initial_seed_target':5}):
        with pytest.raises(ConfigurationError): replace(config,**changes).validate()


def test_seed_policy_cannot_change_on_resume(service,monkeypatch,tmp_path):
    monkeypatch.setattr(AgentService,'_verify_current_inputs',lambda self:None)
    expected=RunConfig(output_db=service.db_path,crem_db=service.crem.path,
        max_successful_dockings=3,max_dock_batch=5,seed_allowance=10,initial_seed_target=2)
    with pytest.raises(ConfigurationError,match='seed_allowance'):
        AgentService.resume(service.db_path,expected=expected)


def test_seed_evaluations_do_not_reduce_generated_output_target(service):
    start(service)
    with connect(service.db_path) as conn:
        conn.execute('UPDATE run_metadata SET max_successful_dockings=2')
    event=introduce(service)
    service.dock_pending(1,fake=True); finish(service,1); service.start_iteration()
    candidate(service.repo,2,'CCCC'); candidate(service.repo,2,'CCCCC')
    service.dock_pending(2,fake=True)
    assert service.seed_status()['lifetime_seeds']==3
    assert service.repo.generated_success_count()==2
    assert service.repo.budget_status()['remaining']==0
    assert introduce(service)['mol_id']==event['mol_id']
    assert service.stop_run('BUDGET_EXHAUSTED')['budget_exhausted'] is True


def test_agent_may_use_entire_allowance_initially(service):
    select(service,[1,2,3,4])
    state=service.finalize_initial_seeds()
    assert state['initial_seeds']==4 and state['recommended_initial_seeds']==2
    assert state['remaining_seed_allowance']==0
    service.dock_seeds(fake=True); service.start_iteration()
    with pytest.raises(StateError,match='allowance exhausted'):
        introduce(service,fragment=5)


def test_conflicting_seed_modes_are_rejected_by_cli(tmp_path,capsys):
    assert cli_main(['initialize_run','--output',str(tmp_path/'run.sqlite'),
        '--crem-db',str(tmp_path/'crem.sqlite'),'--n-seeds','5','--seed-allowance','10'])==2
    assert not (tmp_path/'run.sqlite').exists()
    assert 'not allowed' in capsys.readouterr().out


@pytest.mark.parametrize('reader',['seed_status','inspect_run_state','progress_status','summary','raw'])
def test_seed_reports_keep_one_snapshot_during_concurrent_introduction(service,monkeypatch,reader):
    import crem_agent.service as service_module
    from crem_agent.seed_policy import seed_status
    start(service)
    original_connect=connect
    interleaved=[]
    def traced_connect(*args,**kwargs):
        conn=original_connect(*args,**kwargs)
        def write_between_reads(sql):
            if 'SELECT finalized_at,initial_count' in sql and not interleaved:
                interleaved.append(True)
                introduce(service)
        conn.set_trace_callback(write_between_reads)
        return conn
    monkeypatch.setattr(service_module,'connect',traced_connect)
    if reader=='raw':
        with traced_connect(service.db_path,readonly=True) as conn:
            response=seed_status(conn)
    else:
        response=getattr(service,reader)()
    assert interleaved
    assert response['initial_seeds']==response['lifetime_seeds']==2
    assert response['introduced_seeds']==0
    assert response['remaining_seed_allowance']==2
    if reader=='inspect_run_state':
        assert response['seeds']==response['lifetime_seeds']
        assert response['known_molecules']==response['lifetime_seeds']
    if reader in ('progress_status','summary'):
        assert response['seed_molecules']==response['lifetime_seeds']
    assert service.seed_status()['lifetime_seeds']==3


@pytest.mark.parametrize('outcome',['SUCCESS','FAILED'])
def test_terminal_seed_result_and_attempt_are_persisted_atomically(service,outcome):
    start(service); event=introduce(service)
    with connect(service.db_path) as conn:
        conn.execute('INSERT INTO agent_seed_evaluation_attempts(mol_id,started_at) VALUES (?,?)',
                     (event['mol_id'],'fixture'))
        conn.execute("CREATE TRIGGER fail_attempt BEFORE UPDATE ON agent_seed_evaluation_attempts BEGIN SELECT RAISE(ABORT,'injected'); END")
    result={'docking_score':-8} if outcome=='SUCCESS' else None
    with pytest.raises(sqlite3.IntegrityError,match='injected'):
        service.repo.set_docking_result(event['mol_id'],result)
    with connect(service.db_path) as conn:
        assert conn.execute('SELECT docking_status FROM mols WHERE id=?',(event['mol_id'],)).fetchone()[0]=='PENDING'
        assert conn.execute('SELECT outcome FROM agent_seed_evaluation_attempts').fetchone()[0] is None
        conn.execute('DROP TRIGGER fail_attempt')
    service.repo.set_docking_result(event['mol_id'],result)
    with connect(service.db_path,readonly=True) as conn:
        row=conn.execute('SELECT ended_at,outcome FROM agent_seed_evaluation_attempts').fetchone()
        assert row['ended_at'] and row['outcome']==outcome
    # Restart and terminate without another docking call.
    resumed=AgentService(service.db_path)
    finish(resumed,1)
    resumed.stop_run('NO_VALID_ACTIONS','fixture')
    with connect(service.db_path,readonly=True) as conn:
        assert conn.execute('SELECT outcome FROM agent_seed_evaluation_attempts').fetchone()[0]==outcome


@pytest.mark.parametrize('recovery',['finish','stop'])
def test_recovery_closes_preexisting_terminal_attempt_without_redocking(service,recovery):
    start(service); event=introduce(service)
    with connect(service.db_path) as conn:
        # Reproduce records left by interruption in the previous implementation.
        conn.execute('INSERT INTO agent_seed_evaluation_attempts(mol_id,started_at) VALUES (?,?)',
                     (event['mol_id'],'fixture'))
        conn.execute("UPDATE mols SET docking_status='SUCCESS',docking_score=-8 WHERE id=?",(event['mol_id'],))
    resumed=AgentService(service.db_path)
    if recovery=='finish':
        finish(resumed,1)
    else:
        resumed.stop_run('NO_VALID_ACTIONS','fixture')
    with connect(service.db_path,readonly=True) as conn:
        row=conn.execute('SELECT ended_at,outcome FROM agent_seed_evaluation_attempts').fetchone()
        assert row['ended_at'] and row['outcome']=='SUCCESS'
        assert conn.execute('SELECT COUNT(*) FROM agent_seed_evaluation_attempts').fetchone()[0]==1
