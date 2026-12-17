"""Run HRCA on one or more OpenRCA v2 cases."""

import argparse
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from dataclasses import replace
from datetime import datetime
import json
import multiprocessing
import os
from pathlib import Path
import re
import sys
import threading
import time
import uuid

from hrca.settings import CONFIG, DATASET, MODEL, RESULTS, validate_config


def filesystem_path(path):
    """保持逻辑路径不变，仅在实际文件访问时使用扩展路径。"""
    path = Path(path)
    if os.name != "nt":
        return path
    value = os.path.abspath(path)
    if value.startswith("\\\\?\\"):
        return Path(value)
    if value.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + value[2:])
    return Path("\\\\?\\" + value)


def atomic_write_text(path, text, encoding="utf-8"):
    path = filesystem_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (".write-" + uuid.uuid4().hex + ".tmp")
    try:
        tmp.write_text(text, encoding=encoding)
        # Windows may temporarily deny an atomic replace while another process
        # has the destination open without delete sharing. Keep the temporary
        # file and retry briefly; never fall back to a non-atomic overwrite.
        for attempt in range(51):
            try:
                os.replace(tmp, path)
                break
            except OSError as exc:
                if os.name != "nt" or getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 50:
                    raise
                time.sleep(0.1)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def save_json(path, value):
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def choose_cases(dataset_root, settings):
    """按目录名选择，不读取含答案的清单。目录真名不传入 agent 提示词。"""
    cases = (dataset_root / "cases").resolve()
    if not cases.is_dir():
        raise ValueError(f"找不到案例目录：{cases}")
    names = settings.case_names or tuple(sorted(p.name for p in cases.iterdir() if p.is_dir()))
    if settings.case_limit is not None and not settings.case_names:
        if settings.case_limit < 1:
            raise ValueError("case_limit 应为正整数或 None")
        names = names[: settings.case_limit]
    if not names or len(names) != len({os.path.normcase(n) for n in names}):
        raise ValueError("案例列表为空或存在重复项")
    for name in names:
        path = (cases / name).resolve()
        if name.casefold() == "summary.json" or path.parent != cases or path.name != name or not path.is_dir():
            raise ValueError(f"不是数据集内的案例目录：{name}")
    return list(names)


def _init_worker(slots):
    global _slots
    _slots = slots


def diagnose(case_dir, handle, config):
    from hrca.model import Model, ModelError, load_key, open_client
    from hrca.workflow import run_case

    name = case_dir.name
    key = ""
    try:
        key = load_key()
        with open_client(key) as client:
            report = run_case(case_dir, Model(client, name, config, _slots), config, handle)
        answer = report.pop("answer")
        valid = (report["status"] != "technical_failure" and not report["all_investigation_failed"]
                 and bool(answer and answer["root_causes"]))
        return {"case": name, **report, "has_answer": valid}, answer if valid else None
    except Exception as exc:
        reason = str(exc).replace(key, "[REDACTED]") if key else str(exc)
        return {
            "case": name, "case_handle": handle, "status": "technical_failure", "has_answer": False,
            "error": f"{type(exc).__name__}: {reason}", "stop_batch": isinstance(exc, ModelError),
        }, None


def run_batch(config=CONFIG, *, dataset_root=DATASET, results_root=RESULTS):
    from hrca.model import load_key

    validate_config(config)
    dataset_root = Path(dataset_root).resolve()
    names = choose_cases(dataset_root, config)
    load_key()  # Fail before creating a batch if the key is missing.
    model_id = re.sub(r"[^A-Za-z0-9_.-]", "_", MODEL)
    run_dir = Path(results_root) / f"{datetime.now():%Y%m%d_%H%M%S_%f}_{model_id}"
    filesystem_path(run_dir).mkdir(parents=True)
    print(run_dir, flush=True)
    summary = {"model": MODEL, "status": "running", "planned": len(names),
               "not_started": len(names), "cases": []}
    save_json(run_dir / "summary.json", summary)

    def record(result):
        row, answer = result
        if answer is not None:
            save_json(run_dir / row["case"] / "agent_answer.json", answer)
        summary["cases"].append(row)
        if row.get("stop_batch"):
            summary["status"] = "stopped"
        save_json(run_dir / "summary.json", summary)
        print(f"{row['case']}: {row['status']} {row.get('error', '')}", flush=True)

    workers = min(len(names), config.case_workers)
    jobs = deque((dataset_root / "cases" / name, f"case_{i:04d}", config)
                 for i, name in enumerate(names, 1))
    try:
        if workers == 1:
            _init_worker(threading.BoundedSemaphore(config.http_max_concurrent_requests))
            for job in jobs:
                summary["not_started"] -= 1
                record(diagnose(*job))
                if summary["status"] == "stopped":
                    break
        else:
            ctx = multiprocessing.get_context("spawn")
            slots = ctx.BoundedSemaphore(config.http_max_concurrent_requests)
            with ProcessPoolExecutor(workers, mp_context=ctx, initializer=_init_worker,
                                     initargs=(slots,)) as pool:
                pending = set()
                while pending or (jobs and summary["status"] == "running"):
                    while jobs and len(pending) < workers and summary["status"] == "running":
                        pending.add(pool.submit(diagnose, *jobs.popleft()))
                        summary["not_started"] -= 1
                    done, pending = wait(pending, return_when=FIRST_COMPLETED)
                    for task in done:
                        record(task.result())
        if summary["status"] == "running":
            ok = all(row["status"] == "completed" for row in summary["cases"])
            summary["status"] = "completed" if ok else "completed_with_issues"
    except KeyboardInterrupt:
        summary["status"] = "interrupted"
        raise
    except Exception:
        summary["status"] = "technical_failure"
        raise
    finally:
        save_json(run_dir / "summary.json", summary)
    return run_dir


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-root", type=Path, default=DATASET, help="Directory containing cases/")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--case", action="append", help="Case directory name (repeatable)")
    selection.add_argument("--limit", type=int, help="First N cases in directory-name order")
    args = parser.parse_args()
    config = CONFIG
    if args.case:
        config = replace(config, case_names=tuple(args.case))
    elif args.limit is not None:
        config = replace(config, case_names=(), case_limit=args.limit)
    from hrca.model import ModelError

    try:
        directory = run_batch(config, dataset_root=args.dataset_root)
    except (ValueError, OSError, ModelError) as exc:
        parser.error(str(exc))
    summary = json.loads(filesystem_path(directory / "summary.json").read_text(encoding="utf-8"))
    return 0 if summary["status"] == "completed" else 1


if __name__ == "__main__":
    sys.exit(main())
