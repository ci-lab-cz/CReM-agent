#!/usr/bin/env python3
"""Time complete Modes reads/grouping/statistics/serialization on disposable fixtures.

Run with the project environment and PYTHONPATH=src. Uses RDKit's bundled NCI
SMILES by default; never docks, calls a provider, or opens an existing run DB.
"""
import argparse
import json
from pathlib import Path
import sqlite3
import statistics
import tempfile
import time
from types import SimpleNamespace

from rdkit import Chem, RDConfig

from crem_agent.cli_support import render_json
from crem_agent.repository import RunRepository
from crem_agent.tool_api import dispatch_tool


def benchmark(smiles_file, repeats=5):
    smiles, seen = [], set()
    for line in smiles_file.read_text().splitlines():
        if not line.strip():
            continue
        smi = line.split()[0]
        if smi not in seen and Chem.MolFromSmiles(smi) is not None:
            smiles.append(smi)
            seen.add(smi)
        if len(smiles) >= 1000:
            break
    if len(smiles) < 1000:
        raise ValueError('benchmark requires at least 1,000 distinct valid SMILES')
    results = []
    with tempfile.TemporaryDirectory(prefix='crem-modes-benchmark-') as temporary:
        for count in (100, 1000):
            path = Path(temporary) / f'{count}.sqlite3'
            with sqlite3.connect(path) as conn:
                # Minimal read fixture: only the production tool's input tables.
                conn.executescript('''
                    CREATE TABLE run_metadata(id,run_start,docking_score_direction);
                    INSERT INTO run_metadata VALUES(1,'benchmark','minimize');
                    CREATE TABLE mols(id,stereo_id,smi,iteration,parent_id,docking_status,docking_score);
                    CREATE TABLE agent_actions(action_id,final_mol_id,primary_parent_mol_id);
                    CREATE TABLE agent_seed_selection(mol_id);
                    INSERT INTO agent_seed_selection VALUES('seed');
                    INSERT INTO mols VALUES('seed',0,'[He]',0,NULL,'SUCCESS',-5);
                    CREATE TABLE agent_iterations(iteration_id,status);
                ''')
                conn.executemany('INSERT INTO mols VALUES(?,?,?,?,?,?,?)',
                    [(f'm-{i:04}', 0, smi, i // 10 + 1, 'seed', 'SUCCESS', -10 + i / count * 3)
                     for i, smi in enumerate(smiles[:count])])
                conn.executemany('INSERT INTO agent_iterations VALUES(?,?)',
                                 [(i + 1, 'COMPLETE') for i in range(count // 10)])
            timings = {'cold_fingerprints': [], 'warm_fingerprints': []}
            for _ in range(repeats):
                service = SimpleNamespace(repo=RunRepository(path))
                for mode in timings:
                    started = time.perf_counter()
                    result = dispatch_tool(service, 'get_modes_status', {})
                    payload = render_json({'ok': True, 'result': result}).encode('utf-8')
                    timings[mode].append((time.perf_counter() - started) * 1000)
            results.append(dict(molecules=count, modes=result['total_modes'], response_bytes=len(payload),
                measurements={key: dict(median_ms=round(statistics.median(values), 2),
                    maximum_ms=round(max(values), 2), samples=repeats) for key, values in timings.items()}))
    return results


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--smiles-file', type=Path,
                        default=Path(RDConfig.RDDataDir) / 'NCI' / 'first_5K.smi')
    args = parser.parse_args()
    print(json.dumps(benchmark(args.smiles_file), indent=2))
