from pathlib import Path
from types import SimpleNamespace

import pytest
from rdkit import Chem

from crem_agent.crem_adapter import CReMDatabase
from crem_agent.errors import ConfigurationError, QueryTooBroadError
from crem_agent.tool_api import dispatch_tool, validate_tool_params


@pytest.fixture
def database(monkeypatch):
    db=CReMDatabase.__new__(CReMDatabase)
    db.radius_min=3; db.radius_max=5; db.fixed_parameters={}
    records={i:{'fragment_row_id':i,'capped_smiles':smi} for i,smi in enumerate(
        ['CC','CCO','CCC','CO','CCN',None,'not-a-smiles','OCC'],1)}
    def generate(**kwargs):
        assert 'fragment_smarts' not in kwargs['parameters']
        kwargs['filter_func'](list(reversed(records)),None,kwargs['radius'])
        return iter(())
    monkeypatch.setattr(db,'_generate',generate)
    monkeypatch.setattr(db,'_radius_records',lambda radius,ids:[records[i] for i in ids])
    return db


def query(database,**kwargs):
    return database._compatible_fragments_unbounded(operation='grow',smiles='CCO',radius=3,
        replace_ids=[0],**kwargs)


def test_multiple_matches_filtered_before_pagination_without_changing_ids(database):
    all_matches=query(database,fragment_smarts='[#8]',limit=10)
    assert all_matches['total_compatible']==8
    assert all_matches['total_matching']==3
    assert [r['fragment_row_id'] for r in all_matches['fragments']]==[2,4,8]
    assert all_matches['fragment_filter']==dict(smarts='[#8]',representation='capped_smiles',
        use_chirality=True,unmatchable_fragments=2)
    # No canonical deduplication: distinct authoritative memberships remain distinct.
    page=query(database,fragment_smarts='[#8]',offset=1,limit=2)
    assert [r['fragment_row_id'] for r in page['fragments']]==[4,8]
    assert query(database,fragment_smarts='[#8]',offset=3)['fragments']==[]


def test_omitted_or_null_filter_preserves_existing_response(database):
    expected=dict(total_compatible=8,offset=1,limit=2,
                  fragments=[{'fragment_row_id':2,'capped_smiles':'CCO'},
                             {'fragment_row_id':3,'capped_smiles':'CCC'}])
    assert query(database,offset=1,limit=2)==expected
    assert query(database,offset=1,limit=2,fragment_smarts=None)==expected
    empty=query(database,fragment_smarts='[#79]')
    assert empty['total_compatible']==8 and empty['total_matching']==0
    assert empty['fragments']==[]


@pytest.mark.parametrize('smarts',[True,42,'',' ','C'*513,'[broken'])
def test_invalid_filter_rejected_before_chemistry_generation(database,monkeypatch,smarts):
    def fail(**kwargs): pytest.fail('invalid pattern reached CReM generation')
    monkeypatch.setattr(database,'_generate',fail)
    with pytest.raises(ConfigurationError): query(database,fragment_smarts=smarts)


def test_fragment_filter_dispatch_is_separate_from_crem_parameters():
    captured={}
    service=SimpleNamespace(crem=SimpleNamespace(compatible_fragments=lambda **kwargs:captured.update(kwargs) or {}))
    params=dict(operation='grow',smiles='CCO',radius=3,replace_ids=[0],
                parameters={'min_atoms':1},fragment_smarts='[#8]')
    dispatch_tool(service,'query_compatible_fragments',params)
    assert captured==params
    with pytest.raises(ConfigurationError):
        validate_tool_params('query_compatible_fragments',{**params,'fragment_smarts':True})


def test_filter_uses_bounded_record_batches(database,monkeypatch):
    calls=[]
    def generate(**kwargs):
        kwargs['filter_func'](range(1,700),None,3)
        return iter(())
    def records(radius,ids):
        calls.append(len(ids))
        return [{'fragment_row_id':i,'capped_smiles':'CCO'} for i in ids]
    monkeypatch.setattr(database,'_generate',generate)
    monkeypatch.setattr(database,'_radius_records',records)
    result=query(database,fragment_smarts='[#8]',limit=3,offset=600)
    assert result['total_matching']==699
    assert [r['fragment_row_id'] for r in result['fragments']]==[601,602,603]
    assert max(calls)<=256


def test_real_worker_smarts_subset_and_filtered_truncation():
    db=CReMDatabase(Path(__file__).parents[1]/'v2.db','chembl33_sa25_noalerts')
    params=dict(operation='grow',smiles='CCO',radius=3,replace_ids=[0],
                parameters={'min_atoms':1,'max_atoms':2})
    first=db.compatible_fragments(**params,fragment_smarts='[#8]',limit=2)
    assert first['fragments']
    assert first['total_compatible']>=first['total_matching']>=len(first['fragments'])
    pattern=Chem.MolFromSmarts('[#8]')
    assert all(Chem.MolFromSmiles(r['capped_smiles']).HasSubstructMatch(pattern) for r in first['fragments'])
    full=db.compatible_fragments(**params,fragment_smarts='[#8]',limit=500)
    assert not full['query_execution']['truncated']
    assert full['fragments'][:2]==first['fragments']
    assert full['total_matching']==len(full['fragments'])
    # Final generation still independently validates this exact original row/site.
    product=db.apply(**params,fragment_row_id=first['fragments'][0]['fragment_row_id'])
    assert product['products']


def test_smarts_query_timeout_cleans_worker():
    db=CReMDatabase(Path(__file__).parents[1]/'v2.db','chembl33_sa25_noalerts',
                    compatible_query_timeout_seconds=0.001)
    with pytest.raises(QueryTooBroadError) as error:
        db.compatible_fragments(operation='grow',smiles='CCO',radius=3,replace_ids=[0],fragment_smarts='[#8]')
    assert error.value.details['termination_reason']=='timeout'
