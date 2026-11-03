"""Run load stages (N concurrent calls each) and sample CPU and memory of the services.

    python -m loadtest.run_stages --stages 10,25,50,100 --pids-of telephony.server:app,backend.resolve.app.main:app \
        --retailers-json pairs.json --out loadtest/results

For each stage it starts N scripted callers (``audiosocket_caller``), samples every
matching process (and its children) once per second with psutil, and writes
``stage-N.json`` with the call summary and resource figures. ``loadtest.report``
turns the files into charts and the sizing table.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import time

import psutil

from loadtest.audiosocket_caller import Caller, summarise


def processes(patterns: list[str]) -> dict[str, list[psutil.Process]]:
    found: dict[str, list[psutil.Process]] = {p: [] for p in patterns}
    for proc in psutil.process_iter(["cmdline"]):
        cmd = " ".join(proc.info.get("cmdline") or [])
        for pattern in patterns:
            if pattern in cmd and "run_stages" not in cmd:
                found[pattern].append(proc)
    return found


async def sample(groups: dict[str, list[psutil.Process]], stop: asyncio.Event, out: dict) -> None:
    for procs in groups.values():
        for p in procs:
            try:
                p.cpu_percent(None)
            except psutil.Error:
                pass
    while not stop.is_set():
        await asyncio.sleep(1.0)
        for name, procs in groups.items():
            cpu = rss = 0.0
            for p in procs:
                try:
                    cpu += p.cpu_percent(None)
                    rss += p.memory_info().rss
                except psutil.Error:
                    continue
            out.setdefault(name, {"cpu": [], "rss_mb": []})
            out[name]["cpu"].append(cpu)
            out[name]["rss_mb"].append(rss / 2 ** 20)


async def stage(n: int, args, pairs, groups) -> dict:
    workers = [w.split("@") for w in args.workers.split(",")] if args.workers else [[args.control, args.audio_port]]
    callers = [Caller(host=args.host, audio_port=int(workers[i % len(workers)][1]), control=workers[i % len(workers)][0],
                      caller=pairs[i % len(pairs)][1], dialed="1717", retailer=pairs[i % len(pairs)][0],
                      turns=args.turns) for i in range(n)]
    stop, samples = asyncio.Event(), {}
    sampler = asyncio.create_task(sample(groups, stop, samples))

    async def start(i, c):
        await asyncio.sleep(args.ramp * i / max(1, n))
        return await c.run()

    t0 = time.monotonic()
    results = await asyncio.gather(*(start(i, c) for i, c in enumerate(callers)))
    elapsed = time.monotonic() - t0
    stop.set()
    await sampler
    resources = {}
    for name, series in samples.items():
        cpu = sorted(series["cpu"])
        resources[name] = {
            "cpu_percent_mean": round(statistics.mean(cpu), 1) if cpu else None,
            "cpu_percent_p95": round(cpu[int(0.95 * (len(cpu) - 1))], 1) if cpu else None,
            "rss_mb_max": round(max(series["rss_mb"]), 1) if series["rss_mb"] else None,
        }
    return {"workers": len(workers), "concurrent_calls": n, "elapsed_s": round(elapsed, 1), "summary": summarise(list(results)),
            "resources": resources, "cpu_count": psutil.cpu_count(), "backend": os.getenv("LOAD_BACKEND", "fake")}


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--stages", default="10,25,50")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--audio-port", type=int, default=9092)
    parser.add_argument("--control", default="http://127.0.0.1:8091")
    parser.add_argument("--ramp", type=float, default=10.0)
    parser.add_argument("--workers", default="", help="comma list of control_url@audio_port (round-robin)")
    parser.add_argument("--turns", type=int, default=3)
    parser.add_argument("--retailers-json", required=True)
    parser.add_argument("--pids-of", default="telephony.server:app,backend.resolve.app.main:app,postgres")
    parser.add_argument("--out", default="loadtest/results")
    parser.add_argument("--pause", type=float, default=10.0)
    args = parser.parse_args()
    os.makedirs(args.out, exist_ok=True)
    pairs = json.load(open(args.retailers_json))
    groups = processes([p.strip() for p in args.pids_of.split(",") if p.strip()])
    print("sampling:", {k: len(v) for k, v in groups.items()})
    for n in [int(x) for x in args.stages.split(",")]:
        result = await stage(n, args, pairs, groups)
        tag = f"w{result['workers']}-" if result["workers"] > 1 else ""
        with open(os.path.join(args.out, f"stage-{tag}{n}.json"), "w") as handle:
            json.dump(result, handle, indent=2)
        print(json.dumps({"stage": n, **result["summary"], "resources": result["resources"]}))
        await asyncio.sleep(args.pause)


if __name__ == "__main__":
    asyncio.run(main())
