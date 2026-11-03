"""Charts and sizing figures from loadtest/results/stage-*.json.

    python -m loadtest.report --results loadtest/results --figures docs/figures
"""

from __future__ import annotations

import argparse
import glob
import json
import os

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402


def load(results: str) -> list[dict]:
    rows = []
    for path in glob.glob(os.path.join(results, "stage-*.json")):
        data = json.load(open(path))
        workers = data.get("workers", 1)
        worker_cpu = [v for k, v in data["resources"].items() if "port" in k or "telephony" in k]
        resolve = next((v for k, v in data["resources"].items() if "resolve" in k), {})
        rows.append({
            "calls": data["concurrent_calls"], "workers": workers,
            "ok": data["summary"]["ok"], "p50": data["summary"]["latency_p50_s"],
            "p95": data["summary"]["latency_p95_s"],
            "worker_cpu_mean": sum(w["cpu_percent_mean"] for w in worker_cpu) / max(1, len(worker_cpu)),
            "worker_cpu_p95": max(w["cpu_percent_p95"] for w in worker_cpu),
            "worker_rss": max(w["rss_mb_max"] for w in worker_cpu),
            "resolve_cpu": resolve.get("cpu_percent_mean"),
        })
    return sorted(rows, key=lambda r: (r["workers"], r["calls"]))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--results", default="loadtest/results")
    parser.add_argument("--figures", default="docs/figures")
    args = parser.parse_args()
    rows = load(args.results)
    os.makedirs(args.figures, exist_ok=True)
    calls_per_worker = [r["calls"] / r["workers"] for r in rows]

    fig, ax = plt.subplots(figsize=(6.4, 3.6))
    ax.plot(calls_per_worker, [r["worker_cpu_mean"] for r in rows], "o-", label="mean")
    ax.plot(calls_per_worker, [r["worker_cpu_p95"] for r in rows], "s--", label="p95")
    ax.axhline(70, color="grey", lw=0.8, ls=":")
    ax.text(1, 72, "70% planning ceiling", fontsize=8, color="grey")
    ax.set_xlabel("Concurrent calls per worker process")
    ax.set_ylabel("CPU, % of one core")
    ax.set_title("Telephony worker CPU (fake model backend)")
    ax.legend()
    fig.tight_layout()
    fig.savefig(os.path.join(args.figures, "load_worker_cpu.png"), dpi=160)

    fig, ax = plt.subplots(figsize=(6.4, 3.6))
    total = [r["calls"] for r in rows]
    ax.plot(total, [r["p50"] for r in rows], "o-", label="p50")
    ax.plot(total, [r["p95"] for r in rows], "s--", label="p95")
    ax.set_xlabel("Concurrent calls (system)")
    ax.set_ylabel("Seconds: end of speech to first reply audio")
    ax.set_ylim(0, max(3.0, max(r["p95"] or 0 for r in rows) + 0.5))
    ax.set_title("Reply latency under load (includes 0.7 s end-of-speech detection)")
    ax.legend()
    fig.tight_layout()
    fig.savefig(os.path.join(args.figures, "load_latency.png"), dpi=160)

    print("| Calls | Workers | Completed | p50 s | p95 s | Worker CPU mean / p95 (% core) | Worker RSS MB | Resolve CPU % |")
    print("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for r in rows:
        print(f"| {r['calls']} | {r['workers']} | {r['ok']}/{r['calls']} | {r['p50']} | {r['p95']} | "
              f"{r['worker_cpu_mean']:.0f} / {r['worker_cpu_p95']:.0f} | {r['worker_rss']:.0f} | {r['resolve_cpu']} |")


if __name__ == "__main__":
    main()
