"""Run one load stage with several caller processes, sampling service CPU and memory.

A single Python process cannot pace more than a few dozen 20 ms audio streams on
its own, so N calls are split across ``--procs`` generator processes, spread over
the workers round-robin. Service processes are sampled with psutil meanwhile.

    python -m loadtest.multi --calls 100 --procs 4 \
        --workers http://127.0.0.1:8091@9092,http://127.0.0.1:8093@9094 \
        --pids-of "--port 8091,--port 8093,backend.resolve.app.main:app" --out loadtest/results
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import statistics
import sys
import tempfile

from loadtest.run_stages import processes, sample


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--calls", type=int, required=True)
    parser.add_argument("--procs", type=int, default=2)
    parser.add_argument("--workers", required=True)
    parser.add_argument("--retailers-json", default="loadtest/retailers.json")
    parser.add_argument("--ramp", type=float, default=20.0)
    parser.add_argument("--pids-of", required=True)
    parser.add_argument("--out", default="loadtest/results")
    args = parser.parse_args()
    workers = args.workers.split(",")
    groups = processes([p.strip() for p in args.pids_of.split(",") if p.strip()])
    stop, samples = asyncio.Event(), {}
    sampler = asyncio.create_task(sample(groups, stop, samples))
    tmp = tempfile.mkdtemp()
    per_proc = [args.calls // args.procs + (1 if i < args.calls % args.procs else 0) for i in range(args.procs)]
    jobs = []
    for i, count in enumerate(per_proc):
        control, port = workers[i % len(workers)].split("@")
        csv_path = os.path.join(tmp, f"p{i}.csv")
        jobs.append(await asyncio.create_subprocess_exec(
            sys.executable, "-m", "loadtest.audiosocket_caller", "--calls", str(count), "--ramp", str(args.ramp),
            "--control", control, "--audio-port", port, "--retailers-json", args.retailers_json, "--csv", csv_path,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL))
    await asyncio.gather(*(job.wait() for job in jobs))
    stop.set()
    await sampler
    rows = []
    for i in range(args.procs):
        with open(os.path.join(tmp, f"p{i}.csv")) as handle:
            rows.extend(csv.DictReader(handle))
    latencies = sorted(float(x) for r in rows for x in r["latencies_s"].split())
    pct = lambda q: round(latencies[min(len(latencies) - 1, int(q * len(latencies)))], 3) if latencies else None  # noqa: E731
    resources = {}
    for name, series in samples.items():
        cpu = sorted(series["cpu"])
        resources[name] = {"cpu_percent_mean": round(statistics.mean(cpu), 1) if cpu else None,
                           "cpu_percent_p95": round(cpu[int(0.95 * (len(cpu) - 1))], 1) if cpu else None,
                           "rss_mb_max": round(max(series["rss_mb"]), 1) if series["rss_mb"] else None}
    result = {"workers": len(workers), "generator_procs": args.procs, "concurrent_calls": args.calls,
              "summary": {"calls": len(rows), "ok": sum(r["ok"] == "True" for r in rows),
                          "errors": sorted({r["error"] for r in rows if r["error"]})[:5],
                          "latency_p50_s": pct(0.5), "latency_p95_s": pct(0.95), "latency_p99_s": pct(0.99),
                          "max_frame_gap_ms": max((float(r["max_gap_ms"]) for r in rows), default=0)},
              "resources": resources}
    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, f"stage-w{len(workers)}-{args.calls}.json"), "w") as handle:
        json.dump(result, handle, indent=2)
    print(json.dumps(result))


if __name__ == "__main__":
    asyncio.run(main())
