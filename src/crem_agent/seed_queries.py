"""Bounded seed browsing, random pools and SMARTS search over immutable CReM data."""
import json
import logging
import math
import multiprocessing
import random
import sqlite3
import time

from .errors import ChemistryError, ConfigurationError, QueryTooBroadError

DEFAULT_TIMEOUT = 30.0
DEFAULT_MEMORY_MB = 8192
DEFAULT_MAX_ROWS = 20000
DEFAULT_MAX_OFFSET = 1000
MAX_RESPONSE_BYTES = 512 * 1024
MAX_SQL_STEPS = 10_000_000
FILTER_COLUMNS = frozenset({'mw', 'logp', 'rtb', 'tpsa', 'fcsp3'})
LOGGER = logging.getLogger(__name__)


def _integer(name, value, minimum, maximum=2**63-1):
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ConfigurationError(f'{name} must be an integer from {minimum} to {maximum}')


def _finite(value):
    try:
        return not isinstance(value, bool) and isinstance(value, (int,float)) and math.isfinite(value)
    except OverflowError:
        return False


def validate_limits(timeout, memory_mb, max_rows, max_offset):
    if not _finite(timeout) or timeout <= 0:
        raise ConfigurationError('seed_query_timeout_seconds must be finite and positive')
    _integer('seed_query_memory_mb', memory_mb, 1024)
    _integer('seed_query_max_rows', max_rows, 1)
    _integer('seed_query_max_offset', max_offset, 0)


def validate_query(mode, query, max_offset):
    if mode == 'lookup':
        _integer('fragment_id', query['fragment_id'], 1)
        _integer('membership_row_id', query['membership_row_id'], 1)
        return
    _integer('limit', query['limit'], 1, 500)
    _integer('min_frequency', query['min_frequency'], 1)
    if mode == 'browse':
        if isinstance(query['offset'], int) and query['offset'] > max_offset:
            raise ConfigurationError(f'offset exceeds supported maximum {max_offset}; '
                                     'use sample_seed_fragments for other regions or get_seed_fragment for known identities')
        _integer('offset', query['offset'], 0, max_offset)
    else:
        _integer('sampling_seed', query['sampling_seed'], -(2**63))
    filters = query.get('filters')
    if filters is not None:
        if not isinstance(filters, dict) or filters.keys() - FILTER_COLUMNS:
            raise ConfigurationError('filters must use only mw, logp, rtb, tpsa, fcsp3')
        for name, bounds in filters.items():
            if not isinstance(bounds, dict) or not bounds or bounds.keys() - {'min', 'max'}:
                raise ConfigurationError(f'filters.{name} requires min and/or max')
            if any(not _finite(v) for v in bounds.values()):
                raise ConfigurationError(f'filters.{name} bounds must be finite numbers')
            if 'min' in bounds and 'max' in bounds and bounds['min'] > bounds['max']:
                raise ConfigurationError(f'filters.{name}.min exceeds max')
    smarts = query.get('smarts')
    if smarts is not None and (not isinstance(smarts, str) or not smarts.strip() or len(smarts) > 512):
        raise ConfigurationError('smarts must contain 1-512 characters')


def _limited(reason, stats):
    raise QueryTooBroadError('seed query reached a work limit; reduce offset/limit, refine filters, '
                            'request another bounded random pool, or use get_seed_fragment',
                            details={**stats, 'termination_reason': reason, 'complete': False})


def _evaluate(request, progress=lambda stats: None):
    from rdkit import Chem
    from .chemistry import canonical_smiles, properties
    from .crem_adapter import CReMDatabase, _quote_identifier
    from .crem_sqlite import connect_immutable
    mode, query = request['mode'], request['query']
    validate_query(mode, query, request['max_offset'])
    started = time.monotonic()
    stats = {'rows_examined': 0, 'rows_processed': 0, 'sqlite_vm_steps': 0}
    seen = set()
    pattern = Chem.MolFromSmarts(query['smarts']) if query.get('smarts') else None
    if query.get('smarts') and pattern is None:
        raise ConfigurationError('invalid SMARTS pattern')
    def check():
        if time.monotonic()-started >= request['timeout_seconds']:
            _limited('timeout', stats)
    def ready(row):
        check()
        smi = canonical_smiles(row['capped_smiles'])
        if smi in seen:
            return None
        if pattern is not None and not Chem.MolFromSmiles(smi).HasSubstructMatch(pattern, useChirality=True):
            return None
        return {**row, 'capped_smiles': smi, 'properties': properties(smi).to_dict()}
    if mode == 'lookup':
        database = CReMDatabase(request['path'], request['fragment_set'], request['radius'], request['radius'])
        row = database.seed_fragment(query['fragment_id'], query['membership_row_id'])
        stats.update(rows_examined=1, rows_processed=1)
        return {'fragment': ready(row), 'membership_verified': True, 'metrics': stats}

    radius = request['radius']
    set_col = _quote_identifier(request['fragment_set'])
    conditions = [f'r.{set_col}>=?']
    filter_args = [query['min_frequency']]
    for name, bounds in sorted((query.get('filters') or {}).items()):
        for bound, operator in (('min','>='),('max','<=')):
            if bound in bounds:
                conditions.append(f'f."{name}"{operator}?')
                filter_args.append(float(bounds[bound]))
    with connect_immutable(request['path']) as conn:
        conn.row_factory = sqlite3.Row
        def sql_progress():
            stats['sqlite_vm_steps'] += 1000
            return int(stats['sqlite_vm_steps'] >= MAX_SQL_STEPS or time.monotonic()-started >= request['timeout_seconds'])
        conn.set_progress_handler(sql_progress, 1000)
        output = []
        offset = query.get('offset',0)
        rng = random.Random(query.get('sampling_seed',0))
        low = high = None
        if mode == 'sample':
            low = conn.execute(f'SELECT rowid FROM radius{radius} ORDER BY rowid LIMIT 1').fetchone()
            high = conn.execute(f'SELECT rowid FROM radius{radius} ORDER BY rowid DESC LIMIT 1').fetchone()
            if low is None:
                return {'fragments': [], 'complete': True, 'database_exhausted': True, 'metrics': stats}
            low, high = low[0], high[0]
        last = None
        exhausted = False
        try:
            while len(output) < offset+query['limit']:
                check()
                remaining = request['max_rows']-stats['rows_examined']
                if remaining <= 0:
                    _limited('row_limit', stats)
                size = min(64 if mode == 'sample' else 256, remaining)
                if mode == 'sample':
                    anchor = rng.randint(low, high)
                    raw = conn.execute(f'SELECT rowid FROM radius{radius} WHERE rowid>=? ORDER BY rowid LIMIT ?',
                                       (anchor,size)).fetchall()
                elif last is None:
                    raw = conn.execute(f'SELECT rowid FROM radius{radius} ORDER BY rowid LIMIT ?', (size,)).fetchall()
                else:
                    raw = conn.execute(f'SELECT rowid FROM radius{radius} WHERE rowid>? ORDER BY rowid LIMIT ?',
                                       (last,size)).fetchall()
                if not raw:
                    exhausted = True
                    break
                ids = [r[0] for r in raw]
                last = ids[-1]
                stats['rows_examined'] += len(ids)
                progress(stats)
                placeholders = ','.join('?' for _ in ids)
                records = conn.execute(f'''SELECT r.rowid AS membership_row_id,{radius} AS membership_radius,
                    f.core_smi_id AS fragment_id,f.core_smi,h.smi AS capped_smiles,r.{set_col} AS frequency,
                    f.mw,f.logp,f.rtb,f.tpsa,f.fcsp3 FROM radius{radius} r
                    JOIN frags f ON f.core_smi_id=r.core_smi_id JOIN frags_h h ON h.core_smi_h_id=f.core_smi_h_id
                    WHERE r.rowid IN ({placeholders}) AND {' AND '.join(conditions)} ORDER BY r.rowid''',
                    [*ids,*filter_args])
                for record in records:
                    stats['rows_processed'] += 1
                    try:
                        item = ready(dict(record))
                    except ChemistryError:
                        continue
                    if item is None or item['capped_smiles'] in seen:
                        continue
                    seen.add(item['capped_smiles'])
                    output.append(item)
                    if len(output) == offset+query['limit']:
                        break
                progress(stats)
                if mode == 'browse' and len(raw) < size and len(output) < offset+query['limit']:
                    exhausted = True
                    break
            if mode == 'sample' and len(output) < query['limit']:
                _limited('insufficient_pool_within_work_limit', stats)
        except sqlite3.OperationalError as exc:
            if getattr(exc,'sqlite_errorname',None) == 'SQLITE_INTERRUPT' or str(exc)=='interrupted':
                _limited('timeout' if time.monotonic()-started >= request['timeout_seconds'] else 'sqlite_work_limit',stats)
            raise
    return {'fragments': output[offset:offset+query['limit']], 'complete': True,
            'database_exhausted': exhausted, 'metrics': stats}


def _worker(pipe, request):
    from .crem_adapter import _set_address_space_limit
    try:
        enforced = _set_address_space_limit(request['memory_mb'])
        if not enforced:
            _limited('memory_limit_unavailable', {})
        last_progress = [0.0]
        def progress(stats):
            now = time.monotonic()
            if now-last_progress[0] >= 0.25:
                pipe.send({'kind':'progress','stats':dict(stats)})
                last_progress[0] = now
        result = _evaluate(request, progress)
        result['metrics']['memory_limit_enforced'] = enforced
        import resource
        result['metrics']['peak_rss_kib'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        encoded = json.dumps(result,ensure_ascii=True,allow_nan=False,separators=(',',':'))
        if len(encoded.encode()) > MAX_RESPONSE_BYTES:
            _limited('response_size', result['metrics'])
        pipe.send({'kind':'result','result':result})
    except QueryTooBroadError as exc:
        pipe.send({'kind':'limited','details':exc.details})
    except (ConfigurationError, ChemistryError) as exc:
        pipe.send({'kind':'tool_error','category':type(exc).__name__,'message':str(exc)})
    except MemoryError:
        try:
            pipe.send({'kind':'limited','details':{'termination_reason':'memory_limit','complete':False}})
        except Exception:
            import os
            os._exit(86)
    except Exception as exc:
        LOGGER.exception('unexpected seed-query worker failure')
        pipe.send({'kind':'internal_error','category':type(exc).__name__})
    finally:
        pipe.close()


def run_query(database, mode, query):
    """Bound every stage, including blocking SQLite/RDKit calls, in a spawned child."""
    from .crem_adapter import _stop_query_worker
    validate_query(mode, query, database.seed_query_max_offset)
    request = dict(path=str(database.path),fragment_set=database.fragment_set,radius=database.seed_radius,
        mode=mode,query=query,timeout_seconds=database.seed_query_timeout_seconds,
        memory_mb=database.seed_query_memory_mb,max_rows=database.seed_query_max_rows,
        max_offset=database.seed_query_max_offset)
    context = multiprocessing.get_context('spawn')
    receive, send = context.Pipe(duplex=False)
    process = context.Process(target=_worker,args=(send,request),name='crem-seed-query',daemon=True)
    started = time.monotonic()
    stats, message = {}, None
    try:
        process.start()
        send.close()
        while time.monotonic()-started < request['timeout_seconds']:
            if receive.poll(min(0.1,max(0,request['timeout_seconds']-(time.monotonic()-started)))):
                try:
                    incoming = receive.recv()
                except EOFError:
                    break
                if incoming['kind']=='progress':
                    stats = incoming['stats']
                else:
                    message = incoming
                    break
            elif not process.is_alive():
                # Loop back through poll to drain any final message sent before exit.
                if not receive.poll(0):
                    break
        exitcode = process.exitcode
    finally:
        receive.close()
        send.close()
        if process.pid is not None:
            _stop_query_worker(process)
        else:
            process.close()
    details = dict(stats,elapsed_seconds=time.monotonic()-started,timeout_seconds=request['timeout_seconds'],
                   memory_limit_mb=request['memory_mb'],max_rows=request['max_rows'],max_offset=request['max_offset'])
    if message is None:
        if details['elapsed_seconds'] >= request['timeout_seconds'] or exitcode==86:
            _limited('memory_limit' if exitcode==86 else 'timeout',details)
        raise RuntimeError(f'seed-query worker exited unexpectedly ({exitcode})')
    if message['kind']=='limited':
        _limited(message['details']['termination_reason'], {**details,**message['details']})
    if message['kind']=='tool_error':
        error = ChemistryError if message['category']=='ChemistryError' else ConfigurationError
        raise error(message['message'])
    if message['kind']=='internal_error':
        raise RuntimeError(f"seed-query worker failed ({message['category']})")
    result = message['result']
    result['metrics'] = {**details, **result['metrics']}
    result['query'] = {**query,'mode':mode,'radius':database.seed_radius,'fragment_set':database.fragment_set}
    result['method'] = 'random_rowid_anchors_with_forward_windows' if mode=='sample' else 'ordered_deduplicated_prefix' if mode=='browse' else 'exact_membership'
    if mode=='sample':
        result['uniform_sampling'] = False
    if len(json.dumps(result,ensure_ascii=True,allow_nan=False,separators=(',',':')).encode()) > MAX_RESPONSE_BYTES:
        _limited('response_size',details)
    LOGGER.info(json.dumps({'event':'seed_fragment_query','method':result['method'],
                           'query':result['query'],'metrics':result['metrics']},sort_keys=True))
    return result
