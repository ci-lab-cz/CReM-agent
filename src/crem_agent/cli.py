from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .chemistry import canonical_smiles, filter_reasons, properties, stereoisomers
from .config import RunConfig
from .errors import AgentToolError
from .service import AgentService, initialize_run
from .analysis import inspect_pose, inspect_target


def _payload(value: str | None) -> dict:
    text = value if value is not None else sys.stdin.read()
    return json.loads(text) if text.strip() else {}


def _print(value) -> None:
    print(json.dumps(value, indent=2, sort_keys=True, default=str))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Deterministic CReM agent tool layer")
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("initialize_run")
    init.add_argument("--output", type=Path, required=True)
    init.add_argument("--crem-db", type=Path, required=True)
    init.add_argument("--crem-set", default="chembl33_sa25_noalerts")
    init.add_argument("--backend", default="qvina")
    init.add_argument("--docking-score-direction", choices=("minimize", "maximize"))
    init.add_argument("--docking-config", type=Path)
    init.add_argument("--receptor", type=Path)
    init.add_argument("--protonation")
    init.add_argument("--agent-model")
    init.add_argument("--seed", type=int)
    init.add_argument("--max-successful-dockings", type=int, default=1000)
    init.add_argument("--max-dock-batch", type=int, default=20)
    init.add_argument("--store-shortlist", type=int, default=50)
    init.add_argument("--top-n", type=int, default=100)
    init.add_argument("--min-top-scaffolds", type=int, default=50)
    init.add_argument("--max-ringless-fraction", type=float, default=0.10)
    init.add_argument("--ncpu", type=int)
    init.add_argument("--input-seeds", type=Path)
    call = sub.add_parser("call")
    call.add_argument("--db", type=Path, required=True)
    call.add_argument("tool")
    call.add_argument("--json", help="JSON object; if omitted, read stdin")
    return parser


def _call(service: AgentService, tool: str, p: dict):
    if tool in {"inspect_run_state", "resume_run"}:
        return service.inspect_run_state()
    if tool == "inspect_crem_db":
        return service.crem.inspect()
    if tool == "query_seed_fragments":
        return service.crem.seed_fragments(**p)
    if tool == "select_crem_seeds":
        return service.select_crem_seeds(p["selections"])
    if tool == "inspect_fragment":
        return service.crem.inspect_fragment(**p)
    if tool == "inspect_atoms":
        return service.crem.inspect_atoms(**p)
    if tool == "query_compatible_fragments":
        return service.crem.compatible_fragments(**p)
    if tool == "apply_crem_operation":
        iteration = p.pop("iteration", None)
        result = service.crem.apply(**p)
        if iteration is not None:
            service.add_iteration_statistics(iteration, number_generated_candidates=result["returned"],
                                             number_chemically_valid=result["returned"])
        return result
    if tool == "apply_multistep_path":
        iteration = p.pop("iteration", None)
        result = service.apply_path(**p)
        if iteration is not None:
            service.add_iteration_statistics(iteration, number_transformation_steps=result["executed_transformation_steps"],
                                             number_generated_candidates=result["enumerated_products"],
                                             number_chemically_valid=result["enumerated_products"])
        return result
    if tool == "get_candidate_properties":
        return properties(p["smiles"]).to_dict()
    if tool == "enumerate_stereoisomers":
        return stereoisomers(p["smiles"], p.get("limit", 32))
    if tool == "filter_candidates":
        out = []
        iteration = p.pop("iteration", None)
        limits = service._limits()
        for smi in p["smiles"]:
            try:
                can = canonical_smiles(smi)
                props = properties(can)
                out.append({"smiles": can, "properties": props.to_dict(), "accepted": not filter_reasons(props, limits), "reasons": filter_reasons(props, limits)})
            except Exception as exc:
                out.append({"smiles": smi, "accepted": False, "reasons": ["INVALID_STRUCTURE"], "error": str(exc)})
        if iteration is not None:
            service.add_iteration_statistics(
                iteration,
                number_physchem_failed=sum(not item["accepted"] and "INVALID_STRUCTURE" not in item["reasons"] for item in out),
            )
        return out
    if tool == "deduplicate_candidates":
        iteration = p.pop("iteration", None)
        known = service.repo.known_smiles()
        accepted, duplicates = [], []
        for smi in p["smiles"]:
            can = canonical_smiles(smi)
            (duplicates if can in known or can in accepted else accepted).append(can)
        if iteration is not None:
            service.add_iteration_statistics(iteration, duplicate_count=len(duplicates))
        return {"accepted": accepted, "duplicates": duplicates}
    if tool == "start_iteration":
        return service.start_iteration(**p)
    if tool == "record_hypothesis":
        return {"hypothesis_id": service.repo.record_hypothesis(**p)}
    if tool == "conclude_hypothesis":
        service.repo.conclude_hypothesis(**p)
        return {"updated": True}
    if tool == "record_rejection":
        return {"rejection_id": service.repo.record_rejection(**p)}
    if tool == "record_shortlist":
        return {"stored": service.record_shortlist(**p)}
    if tool == "record_environment_snapshot":
        return service.record_environment_snapshot(**p)
    if tool == "submit_for_docking":
        return {"mol_id": service.submit_for_docking(**p)}
    if tool == "dock_pending":
        return service.dock_pending(**p)
    if tool == "dock_seeds":
        return service.dock_seeds(**p)
    if tool == "get_docking_results":
        return service.repo.best_molecules(**p)
    if tool in {"list_successful_molecules", "list_best_molecules"}:
        return service.repo.best_molecules(**p)
    if tool == "inspect_molecule":
        return service.repo.molecule(**p)
    if tool == "inspect_pose":
        return inspect_pose(service.repo, **p)
    if tool == "inspect_target":
        config = json.loads(service.metadata["config_json"])
        receptor = Path(p.get("receptor") or config.get("receptor") or "")
        docking_config = Path(config["docking_config"]) if config.get("docking_config") else None
        return inspect_target(receptor, docking_config)
    if tool == "analyze_interactions":
        config = json.loads(service.metadata["config_json"])
        receptor = Path(p.pop("receptor", None) or config.get("receptor") or "")
        return service.analyze_interactions(receptor=receptor, **p)
    if tool == "get_budget_status":
        return service.repo.budget_status()
    if tool == "get_top100_status":
        return service.top_status()
    if tool in {"finish_iteration", "record_agent_state"}:
        return service.finish_iteration(**p)
    if tool == "stop_run":
        return service.stop_run(**p)
    if tool == "summary":
        return service.summary()
    raise ValueError(f"unknown tool: {tool}")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "initialize_run":
            kwargs = vars(args).copy()
            kwargs.pop("command")
            input_seeds = kwargs.pop("input_seeds")
            output = kwargs.pop("output")
            backend = kwargs.pop("backend")
            if kwargs.get("ncpu") is None:
                kwargs.pop("ncpu")
            config = RunConfig(output_db=output, docking_backend=backend, **kwargs)
            result = initialize_run(config, input_seeds)
        else:
            result = _call(AgentService.resume(args.db), args.tool, _payload(args.json))
        _print({"ok": True, "result": result})
        return 0
    except (AgentToolError, ValueError, KeyError) as exc:
        _print({"ok": False, "error": type(exc).__name__, "message": str(exc)})
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
