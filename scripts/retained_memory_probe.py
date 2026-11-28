"""Offline Linux refresh benchmark; run inside a cgroup with MemoryMax=512M."""

import argparse
import importlib.util
import json
import resource
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

from app.contracts.operational_ml import FEATURES, LABEL
from app.contracts.public import PageQuery
from app.core.memory_usage import reclaim_unused_memory
from app.ml.fixtures import synthetic_frame
from app.ml.preprocessing import build_pipeline


def rss():
    return next(
        int(x.split()[1]) * 1024
        for x in Path("/proc/self/status").read_text().splitlines()
        if x.startswith("VmRSS:")
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--implementation", required=True)
    parser.add_argument("--rows", type=int, default=50000)
    args = parser.parse_args()
    group = Path("/sys/fs/cgroup") / Path("/proc/self/cgroup").read_text().strip().split("::")[
        1
    ].lstrip("/")
    limit = int((group / "memory.max").read_text())
    assert limit == 512 * 1024 * 1024
    assert (group / "memory.swap.max").read_text().strip() == "0"
    spec = importlib.util.spec_from_file_location("measured_population", args.implementation)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # Same sklearn preprocessing/classifier family as serving, fitted only to
    # the repository's synthetic test fixture. Never loads a production model.
    small = synthetic_frame()
    pipeline = build_pipeline("hist_gradient_boosting").fit(
        small.loc[:, list(FEATURES)], small[LABEL]
    )
    model = SimpleNamespace(
        metadata=SimpleNamespace(synthetic=False),
        threshold=0.35,
        predict_proba=lambda frame: pipeline.predict_proba(frame)[:, 1],
    )
    del small
    frames = []

    class Repository:
        def population(self):
            frame = synthetic_frame(args.rows)
            frame["feed_timestamp"] = int(datetime.now(timezone.utc).timestamp()) - 120
            for key in ["entity_id", "trip_id", "stop_id", "vehicle_id", "target_next_stop_id"]:
                frame[key] = pd.Series(
                    [f"{key}-synthetic-{i:06d}-" + "x" * 40 for i in range(args.rows)],
                    dtype="string[pyarrow]",
                )
            for key in frame.select_dtypes("object").columns:
                frame[key] = frame[key].astype("string[pyarrow]")
            frame["feature_contract_hash"] = pd.Series(
                ["f" * 64] * args.rows, dtype="string[pyarrow]"
            )
            frame["feature_preparation_batch_id"] = pd.Series(
                ["synthetic-only-" + "a" * 36] * args.rows, dtype="string[pyarrow]"
            )
            size = int(frame.memory_usage(deep=True).sum())
            assert size <= 48_000_000
            frames.append(size)
            return frame

    geo = SimpleNamespace(stops={}, routes={})
    service = module.PublicPopulation(Repository(), lambda: model, geo)
    service.summary()
    reclaim_unused_memory()
    before = rss()
    service._expires = 0
    peak = [before]
    stop = threading.Event()

    def sample():
        while not stop.wait(0.005):
            peak[0] = max(peak[0], rss())

    thread = threading.Thread(target=sample)
    thread.start()
    started = time.perf_counter()
    service.summary()
    peak[0] = max(peak[0], rss())
    stop.set()
    thread.join()
    reclaim_unused_memory()
    after = rss()
    page = service.page(PageQuery())
    events = dict(line.split() for line in (group / "memory.events").read_text().splitlines())
    print(
        json.dumps(
            dict(
                rows=args.rows,
                features=len(FEATURES),
                fixture="synthetic Arrow strings + 47 features; sklearn HGB60/15",
                limit_bytes=limit,
                swap_limit_bytes=0,
                before_rss=before,
                peak_refresh_rss=peak[0],
                after_rss=after,
                lifetime_peak_rss=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024,
                cgroup_memory_peak=int((group / "memory.peak").read_text()),
                memory_events=events,
                source_frame_bytes=frames,
                seconds=round(time.perf_counter() - started, 3),
                total=page.total,
                python=__import__("sys").version.split()[0],
                pandas=pd.__version__,
                numpy=np.__version__,
            )
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
