import json
import multiprocessing
import sqlite3
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from crem_agent import seed_queries
from crem_agent.chemistry import canonical_smiles, properties
from crem_agent.config import RunConfig
from crem_agent.crem_adapter import CReMDatabase
from crem_agent.errors import ConfigurationError, QueryTooBroadError
from crem_agent.tool_api import dispatch_tool, tool_mutates, validate_tool_params


@pytest.fixture
def database(tmp_path):
    path=tmp_path/'fragment ?# ü.db'
    with sqlite3.connect(path) as conn:
        conn.executescript('''PRAGMA user_version=2;
            CREATE TABLE frags_h(core_smi_h_id INTEGER PRIMARY KEY,smi TEXT);
            CREATE TABLE frags(core_smi_id INTEGER PRIMARY KEY,core_smi TEXT,core_smi_h_id INTEGER,
                mw REAL,logp REAL,rtb INTEGER,tpsa REAL,fcsp3 REAL);
            CREATE TABLE envs(env_id INTEGER PRIMARY KEY,env TEXT);
            CREATE TABLE radius3(env_id INTEGER,core_smi_id INTEGER,core_num_atoms INTEGER,dist2 INTEGER,test_set INTEGER);''')
        for i,smiles in enumerate(['CCO','OCC','CCN','CCC','c1ccccc1','C1CCCCC1','CCCO','CCCN'],1):
            conn.execute('INSERT INTO frags_h VALUES (?,?)',(i,smiles))
            conn.execute('INSERT INTO frags VALUES (?,?,?,?,?,?,?,?)',(i,'*'+smiles,i,100+i,0.1*i,i,10*i,0.5))
            conn.execute('INSERT INTO radius3 VALUES (1,?,3,0,?)',(i,i))
    return CReMDatabase(path,'test_set',3,3)


def request(database,mode='browse',**kwargs):
    query=dict(limit=3,min_frequency=1,filters=None,smarts=None)
    query.update(dict(offset=0) if mode=='browse' else dict(sampling_seed=42))
    query.update(kwargs)
    return dict(path=str(database.path),fragment_set=database.fragment_set,radius=3,
        mode=mode,query=query,timeout_seconds=30,memory_mb=8192,max_rows=20000,max_offset=1000)


def legacy_rows(database):
    with database._connect() as conn:
        rows=conn.execute('''SELECT r.rowid AS membership_row_id,3 AS membership_radius,
            f.core_smi_id AS fragment_id,f.core_smi,h.smi AS capped_smiles,r.test_set AS frequency,
            f.mw,f.logp,f.rtb,f.tpsa,f.fcsp3 FROM radius3 r JOIN frags f ON f.core_smi_id=r.core_smi_id
            JOIN frags_h h ON h.core_smi_h_id=f.core_smi_h_id WHERE r.test_set>=1 ORDER BY r.rowid''')
        result=[]; seen=set()
        for row in rows:
            row=dict(row); smi=canonical_smiles(row['capped_smiles'])
            if smi not in seen:
                seen.add(smi)
                result.append({**row,'capped_smiles':smi,'properties':properties(smi).to_dict()})
        return result


def test_shallow_results_preserve_legacy_order_identities_and_properties(database):
    expected=legacy_rows(database)
    for offset,limit in [(0,3),(2,3),(5,10)]:
        assert database.seed_fragments(limit=limit,offset=offset)==expected[offset:offset+limit]
    with database._connect() as conn:
        before='\n'.join(conn.iterdump())
    for row in database.seed_fragments(limit=5):
        verified=database.seed_fragment(row['fragment_id'],row['membership_row_id'])
        assert verified['fragment_id']==row['fragment_id']
    with database._connect() as conn:
        assert '\n'.join(conn.iterdump())==before


@pytest.mark.parametrize('kwargs',[{'offset':5000000},{'offset':80497},{'offset':True},
    {'offset':-1},{'limit':False},{'limit':0},{'limit':501},{'limit':1.2},
    {'min_frequency':True},{'min_frequency':0},{'min_frequency':2**70},
    {'filters':{'mw; DROP TABLE frags':{'max':3}}},{'filters':{'mw':{'min':5,'max':1}}},
    {'filters':{'mw':{'max':True}}},{'filters':{'mw':{'max':float('inf')}}},
    {'filters':{'mw':{'max':10**1000}}},{'filters':{'mw':{}}},
    {'smarts':''},{'smarts':'C'*513}])
def test_invalid_requests_fail_before_worker_or_database_scan(database,monkeypatch,kwargs):
    def fail(*args,**kw):
        pytest.fail('invalid request started expensive work')
    monkeypatch.setattr(seed_queries.multiprocessing,'get_context',fail)
    with pytest.raises(ConfigurationError): database.seed_fragments(**kwargs)


def test_filters_use_stored_columns_and_smarts_uses_capped_structure(database):
    result=database.seed_fragments(filters={'mw':{'min':104,'max':106}},smarts='c1ccccc1',limit=1)
    assert result[0]['fragment_id']==5
    assert result[0]['mw']==105
    assert result[0]['properties']['mw']!=105  # Stored filtering and final capped properties are distinct.
    with pytest.raises(ConfigurationError,match='SMARTS'):
        database.seed_fragments(smarts='[broken')
    assert database.seed_fragments(min_frequency=8,limit=1)[0]['fragment_id']==8


def test_sampling_reproducibility_metadata_and_direct_lookup(database):
    first=database.sample_seed_fragments(sampling_seed=42,limit=3)
    again=database.sample_seed_fragments(sampling_seed=42,limit=3)
    assert first['fragments']==again['fragments']
    assert len({r['capped_smiles'] for r in first['fragments']})==3
    assert first['query']['sampling_seed']==42 and first['uniform_sampling'] is False
    assert first['metrics']['memory_limit_enforced'] is True
    assert first['metrics']['rows_examined']<=database.seed_query_max_rows
    row=first['fragments'][0]
    lookup=database.get_seed_fragment(row['fragment_id'],row['membership_row_id'])
    assert lookup['fragment']['capped_smiles']==row['capped_smiles']
    assert lookup['membership_verified'] is True
    assert lookup['metrics']['rows_examined']==1
    with pytest.raises(ConfigurationError): database.get_seed_fragment(1,999)
    with pytest.raises(ConfigurationError): database.get_seed_fragment(True,1)


@pytest.mark.parametrize('mode',['browse','sample'])
def test_processing_bound_never_presents_incomplete_results_as_empty(database,mode):
    database.seed_query_max_rows=3
    call=database.seed_fragments if mode=='browse' else database.sample_seed_fragments
    with pytest.raises(QueryTooBroadError) as error:
        call(smarts='[#79]',limit=1)
    assert error.value.details['complete'] is False
    assert error.value.details['rows_examined']==3


def _sleeping_worker(pipe,request):
    time.sleep(5)


def test_timeout_terminates_worker_and_releases_resources(database,monkeypatch):
    monkeypatch.setattr(seed_queries,'_worker',_sleeping_worker)
    database.seed_query_timeout_seconds=0.05
    before={p.pid for p in multiprocessing.active_children()}
    started=time.monotonic()
    with pytest.raises(QueryTooBroadError) as error: database.seed_fragments(limit=1)
    assert error.value.details['termination_reason']=='timeout'
    assert time.monotonic()-started<2
    assert {p.pid for p in multiprocessing.active_children()}<=before


def test_sql_work_bound_is_explicit(database,monkeypatch):
    monkeypatch.setattr(seed_queries,'MAX_SQL_STEPS',1)
    # Make even a single chunk exceed the SQLite instruction budget.
    with sqlite3.connect(database.path) as conn:
        conn.executemany('INSERT INTO radius3 VALUES (1,1,3,0,1)',[()]*1000)
    data=request(database,smarts='[#79]')
    with pytest.raises(QueryTooBroadError) as error: seed_queries._evaluate(data)
    assert error.value.details['termination_reason']=='sqlite_work_limit'


def test_response_bound_and_no_cross_call_cache(database,monkeypatch):
    before={p.pid for p in multiprocessing.active_children()}
    for _ in range(3):
        result=database.sample_seed_fragments(sampling_seed=5,limit=2)
        assert len(json.dumps(result).encode())<seed_queries.MAX_RESPONSE_BYTES
    assert {p.pid for p in multiprocessing.active_children()}<=before
    # Parent-side ceiling also covers query/provenance metadata added after worker return.
    monkeypatch.setattr(seed_queries,'MAX_RESPONSE_BYTES',10)
    with pytest.raises(QueryTooBroadError) as error: database.sample_seed_fragments(limit=1)
    assert error.value.details['termination_reason']=='response_size'


def test_memory_error_is_reported_and_pipe_closed(database,monkeypatch):
    import crem_agent.crem_adapter as adapter
    messages=[]
    pipe=SimpleNamespace(send=messages.append,close=lambda:messages.append('closed'))
    monkeypatch.setattr(adapter,'_set_address_space_limit',lambda size:True)
    def fail(*args,**kwargs): raise MemoryError
    monkeypatch.setattr(seed_queries,'_evaluate',fail)
    seed_queries._worker(pipe,request(database))
    assert messages[0]['details']['termination_reason']=='memory_limit'
    assert messages[-1]=='closed'


def _memory_probe_worker(pipe,request):
    import mmap
    from crem_agent.crem_adapter import _set_address_space_limit
    assert _set_address_space_limit(request['memory_mb'])
    try:
        mapping=mmap.mmap(-1,(request['memory_mb']+1)*1024*1024)
    except (OSError,MemoryError):
        pipe.send({'kind':'limited','details':{'termination_reason':'memory_limit','complete':False}})
    else:
        mapping.close()
        pipe.send({'kind':'internal_error','category':'MemoryLimitNotEnforced'})
    finally:
        pipe.close()


def test_real_worker_address_space_ceiling_and_cleanup(database,monkeypatch):
    # Mapping virtual space tests the OS limit without allocating physical gigabytes.
    monkeypatch.setattr(seed_queries,'_worker',_memory_probe_worker)
    before={p.pid for p in multiprocessing.active_children()}
    with pytest.raises(QueryTooBroadError) as error: database.seed_fragments(limit=1)
    assert error.value.details['termination_reason']=='memory_limit'
    assert {p.pid for p in multiprocessing.active_children()}<=before


def test_new_tools_use_readonly_dispatch_and_run_seed_default(database):
    service=SimpleNamespace(crem=database,metadata={'random_seed':123})
    result=dispatch_tool(service,'sample_seed_fragments',{'limit':1})
    assert result['query']['sampling_seed']==123
    for name in ('sample_seed_fragments','get_seed_fragment','query_seed_fragments'):
        assert not tool_mutates(name,{})
    for params in ({'sampling_seed':True},{'filters':[]},{'smarts':True}):
        with pytest.raises(ConfigurationError): validate_tool_params('sample_seed_fragments',params)


def test_configuration_limits_are_separate_and_validated(database,tmp_path):
    config=RunConfig(output_db=tmp_path/'run.sqlite',crem_db=database.path)
    for kwargs in ({'seed_query_timeout_seconds':0},{'seed_query_timeout_seconds':float('nan')},
                   {'seed_query_memory_mb':512},{'seed_query_max_rows':False},{'seed_query_max_offset':-1}):
        with pytest.raises(ConfigurationError): replace(config,**kwargs).validate()


def test_seed_query_limits_persist_and_are_immutable_on_resume(run_db,monkeypatch):
    from crem_agent.service import AgentService
    from crem_agent.schema import connect
    monkeypatch.setattr(AgentService,'_verify_current_inputs',lambda self:None)
    with connect(run_db) as conn:
        values=json.loads(conn.execute('SELECT config_json FROM run_metadata').fetchone()[0])
        values.update(seed_query_timeout_seconds=12,seed_query_memory_mb=2048,
                      seed_query_max_rows=5000,seed_query_max_offset=200)
        conn.execute('UPDATE run_metadata SET config_json=?',(json.dumps(values),))
    service=AgentService(run_db)
    assert service.crem.inspect()['seed_query_limits']==dict(timeout_seconds=12,memory_mb=2048,max_rows=5000,max_offset=200)
    expected=RunConfig(output_db=run_db,crem_db=service.crem.path,max_successful_dockings=3,max_dock_batch=2)
    with pytest.raises(ConfigurationError,match='seed_query_timeout_seconds'):
        AgentService.resume(run_db,expected=expected)


@pytest.mark.parametrize('master_seed',[-7,-(2**63)])
def test_negative_run_seed_is_a_valid_reproducible_sampling_default(database,tmp_path,master_seed):
    RunConfig(output_db=tmp_path/'run.sqlite',crem_db=database.path,seed=master_seed).validate()
    service=SimpleNamespace(crem=database,metadata={'random_seed':master_seed})
    first=dispatch_tool(service,'sample_seed_fragments',{'limit':2})
    second=dispatch_tool(service,'sample_seed_fragments',{'limit':2})
    assert first['query']['sampling_seed']==master_seed
    assert first['fragments']==second['fragments']


def test_browse_does_not_claim_exhaustion_after_stopping_inside_final_batch(database):
    result=seed_queries._evaluate(request(database,limit=1))
    assert len(result['fragments'])==1
    assert result['database_exhausted'] is False
    full=seed_queries._evaluate(request(database,limit=100))
    assert len(full['fragments'])==7
    assert full['database_exhausted'] is True


@pytest.mark.parametrize('seed',[True,-(2**63)-1,2**63])
def test_sampling_seed_still_rejects_invalid_integer_domain(database,seed):
    with pytest.raises(ConfigurationError): database.sample_seed_fragments(sampling_seed=seed)
