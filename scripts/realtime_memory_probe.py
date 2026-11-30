"""Linux RSS probe for the GTFS-RT path; run inside a cgroup with MemoryMax=512M, swap 0.

Local feed fixture only: the provider is never contacted (httpx MockTransport).
"""

import argparse
import asyncio
import json
import resource
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx

from app.contracts.operational_ml import FEATURES, LABEL
from app.core.config import Settings
from app.core.memory_usage import reclaim_unused_memory
from app.main import create_app  # noqa: F401  (loads FastAPI + connector like production)
from app.ml.fixtures import synthetic_frame
from app.ml.preprocessing import build_pipeline
from app.services.realtime_vehicles import RealtimeVehicleService


def rss():
    return next(
        int(x.split()[1]) * 1024
        for x in Path("/proc/self/status").read_text().splitlines()
        if x.startswith("VmRSS:")
    )


def cgroup():
    rel = Path("/proc/self/cgroup").read_text().strip().split("::")[1].lstrip("/")
    return Path("/sys/fs/cgroup") / rel


async def run(feed: bytes, cycles: int, service_cls=RealtimeVehicleService):
    cfg = Settings(realtime_enabled=True)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=feed))
    client = httpx.AsyncClient(transport=transport)
    service = service_cls(cfg, client=client)
    await service.vehicles()
    for _ in range(cycles):
        service.snapshot = None  # force a full download + parse + response cycle
        result = await asyncio.gather(*[service.vehicles() for _ in range(8)])
        result[0].model_dump_json()
    await client.aclose()
    return result[0].total_vehicles


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--feed", type=Path, required=True)
    parser.add_argument("--cycles", type=int, default=40)
    args = parser.parse_args()
    group = cgroup()
    limit = int((group / "memory.max").read_text())
    assert limit == 512 * 1024 * 1024
    assert (group / "memory.swap.max").read_text().strip() == "0"
    small = synthetic_frame()
    pipeline = build_pipeline("hist_gradient_boosting").fit(
        small.loc[:, list(FEATURES)], small[LABEL]
    )
    model = SimpleNamespace(predict_proba=lambda frame: pipeline.predict_proba(frame)[:, 1])
    model.predict_proba(small.loc[:, list(FEATURES)])  # model loaded and exercised
    reclaim_unused_memory()
    before = rss()
    feed = args.feed.read_bytes()
    peak = [before]
    stop = threading.Event()

    def sample():
        while not stop.wait(0.005):
            peak[0] = max(peak[0], rss())

    thread = threading.Thread(target=sample)
    thread.start()
    cpu0, wall0 = time.process_time(), time.perf_counter()
    total = asyncio.run(run(feed, args.cycles))
    cpu, wall = time.process_time() - cpu0, time.perf_counter() - wall0
    stop.set()
    thread.join()
    reclaim_unused_memory()
    events = dict(line.split() for line in (group / "memory.events").read_text().splitlines())
    print(
        json.dumps(
            dict(
                feed_bytes=len(feed),
                vehicles=total,
                cycles=args.cycles,
                limit_bytes=limit,
                swap_limit_bytes=0,
                model_loaded_rss=before,
                peak_rss=peak[0],
                after_rss=rss(),
                lifetime_peak_rss=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024,
                cgroup_memory_peak=int((group / "memory.peak").read_text()),
                memory_events=events,
                cpu_seconds_per_cycle=round(cpu / args.cycles, 4),
                wall_seconds_per_cycle=round(wall / args.cycles, 4),
            )
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
