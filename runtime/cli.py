"""Command-line options shared by the native and LangGraph entry points."""

import argparse
from dataclasses import replace
import json
from pathlib import Path

from clients.errors import LLMConfigurationError
from configs.llm_config import resolve_routing
from configs.settings import CONFIG, DATASET
from runtime.batch import run_batch, run_existing_batch
from runtime.filesystem import filesystem_path


def parse_args(engine, argv=None):
    parser = argparse.ArgumentParser(description=f"HRCA · v007 · {engine}")
    parser.add_argument("--dataset-root", type=Path, default=DATASET, help="Dataset directory containing cases/")
    parser.add_argument("--prompt-language", choices=("zh", "en"), default=CONFIG.prompt_language)
    parser.add_argument("--primary-only", action="store_true", default=CONFIG.primary_only, help="Use only the first configured provider")
    parser.add_argument("--run-dir", type=Path, help="Existing run to resume or update")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--case", action="append", help="Case name (repeatable), or original handle for reruns")
    group.add_argument("--limit", type=int, help="Run the first N cases by directory name")
    group.add_argument("--resume", action="store_true", help="Resume failed or unfinished cases")
    group.add_argument("--rerun-status", help="Rerun cases with the specified status")
    args = parser.parse_args(argv)
    if args.run_dir and not (args.resume or args.case or args.rerun_status):
        parser.error("--run-dir requires --resume, --case or --rerun-status")
    if not args.run_dir and (args.resume or args.rerun_status):
        parser.error("--resume and --rerun-status require --run-dir")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    return parser, args


def main(engine="native", argv=None):
    parser, args = parse_args(engine, argv)
    config = replace(CONFIG, engine=engine, prompt_language=args.prompt_language,
                     primary_only=args.primary_only)
    if engine == "langgraph":
        if not config.native_tool_calls:
            parser.error("LangGraph requires native_tool_calls=True")
        from hrca_graph.graph import case_graph
        case_graph()  # Resolve dependencies and validate routing before starting workers.
    try:
        config = resolve_routing(config)
        if config.primary_only and not args.primary_only:
            print("Only the primary key is configured. Running with --primary-only.")
        if args.run_dir:
            directory = run_existing_batch(
                config, dataset_root=args.dataset_root, run_dir=args.run_dir,
                resume=args.resume, cases=args.case, status=args.rerun_status,
            )
        else:
            if args.case:
                config = replace(config, case_names=tuple(args.case))
            elif args.limit is not None:
                config = replace(config, case_limit=args.limit, case_names=())
            directory = run_batch(config, dataset_root=args.dataset_root)
    except (ValueError, OSError, LLMConfigurationError) as exc:
        parser.error(str(exc))
    summary = json.loads(filesystem_path(directory / "summary.json").read_text(encoding="utf-8"))
    status = summary.get("last_session_status") if args.run_dir else summary["status"]
    return 0 if status in {"completed", "no_cases"} else 1
