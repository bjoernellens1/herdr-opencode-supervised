"""Evaluate attributed GPU and NPU counter samples for dual-lane validation."""

from bisect import bisect_right
from collections.abc import Mapping
import math


def _finite_number(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _time_bounds(started, ended):
    if _finite_number(started) and _finite_number(ended) and started <= ended:
        return float(started), float(ended)
    return None


def _request_end_index(spans):
    """Index the latest end of any single request started by a given time."""
    valid = []
    for span in spans:
        if isinstance(span, (list, tuple)) and len(span) == 2:
            bounds = _time_bounds(*span)
            if bounds is not None and bounds[0] < bounds[1]:
                valid.append(bounds)
    latest = -math.inf
    index = []
    for started, ended in sorted(valid):
        latest = max(latest, ended)
        index.append((started, latest))
    return index


def _request_covers(index, started, ended):
    pos = bisect_right(index, (started, math.inf))
    return pos > 0 and index[pos - 1][1] >= ended


def _nonnegative_int(value):
    return type(value) is int and value >= 0


def _identifier(value):
    return _nonnegative_int(value) or isinstance(value, str) and bool(value)


def _valid_gpu_counters(gpu):
    if not isinstance(gpu, Mapping) or not gpu:
        return False
    for key, busy_ns in gpu.items():
        if not (isinstance(key, tuple) and len(key) == 3 and
                isinstance(key[0], str) and key[0] and _identifier(key[1]) and
                isinstance(key[2], str) and key[2] and _nonnegative_int(busy_ns)):
            return False
    return True


def _valid_npu_counters(npu):
    if not isinstance(npu, Mapping) or not npu:
        return False
    for key, counts in npu.items():
        if not (isinstance(key, tuple) and len(key) == 2 and
                type(key[0]) is int and key[0] > 0 and _identifier(key[1]) and
                isinstance(counts, (list, tuple)) and len(counts) == 2 and
                _nonnegative_int(counts[0]) and (counts[1] is None or _nonnegative_int(counts[1]))):
            return False
    return True


def _update_gpu_high_water(gpu, highest):
    deltas = {}
    for key, busy_ns in gpu.items():
        high = highest.get(key, busy_ns)
        deltas[key] = max(0, busy_ns - high)
        highest[key] = max(high, busy_ns)
    return deltas


def _update_npu_high_water(npu, highest):
    """Keep the best observations across gaps and reject NPU counter reversals."""
    stale = False
    for key, (completions, errors) in npu.items():
        high_completions, high_errors = highest.get(key, (completions, None))
        if completions < high_completions:
            stale = True
        if errors is not None:
            if high_errors is not None and errors < high_errors:
                stale = True
            high_errors = errors if high_errors is None else max(errors, high_errors)
        highest[key] = max(completions, high_completions), high_errors
    return stale


def measure_device_progress(samples, gpu_spans, npu_spans, *, max_interval_s=1.0):
    """Return JSON-safe evidence of progress by both devices in one sampled interval.

    Samples are in capture order, with ``started`` and ``ended`` bounding the
    entire read, ``gpu`` mapping (PCI, DRM client ID, engine) to busy ns, and
    ``npu`` mapping (PID, context ID) to (completions, errors). An unavailable
    error counter is represented by None. Span pairs are successful request
    starts and ends, using the same monotonic clock.

    Each window covers two adjacent reads, including both read durations.
    It must be contained in a single request on each lane, use stable counter
    keys, and show positive GPU busy ns and NPU completions with unchanged
    NPU errors and counter availability. ``npu_error_counters_checked`` gives
    the number of contexts that had error counters. Window totals sum the
    listed per-engine GPU deltas and per-context NPU deltas. The evidence
    bounds both devices' progress to the sampling interval.
    """
    windows = []
    if not _finite_number(max_interval_s) or max_interval_s <= 0:
        return {"qualified": False, "windows": windows, "reason": "invalid maximum sample interval"}
    gpu_requests = _request_end_index(gpu_spans)
    npu_requests = _request_end_index(npu_spans)
    highest_gpu = {}
    highest_npu = {}
    previous = None
    last_end = -math.inf

    for sample in samples:
        preceding = previous
        previous = None
        if not isinstance(sample, Mapping):
            continue
        bounds = _time_bounds(sample.get("started"), sample.get("ended"))
        if bounds is None:
            continue
        started, ended = bounds
        if started < last_end:
            last_end = max(last_end, ended)
            continue
        last_end = ended
        gpu, npu = sample.get("gpu"), sample.get("npu")
        valid_gpu, valid_npu = _valid_gpu_counters(gpu), _valid_npu_counters(npu)
        gpu_delta = _update_gpu_high_water(gpu, highest_gpu) if valid_gpu else {}
        npu_stale = valid_npu and _update_npu_high_water(npu, highest_npu)
        if not valid_gpu or not valid_npu or npu_stale:
            continue
        previous = started, frozenset(gpu), {key: tuple(counts) for key, counts in npu.items()}

        if preceding is None:
            continue
        window_start, prev_gpu_keys, prev_npu = preceding
        duration = ended - window_start
        if not (0 < duration <= max_interval_s and gpu.keys() == prev_gpu_keys and
                npu.keys() == prev_npu.keys() and
                _request_covers(gpu_requests, window_start, ended) and
                _request_covers(npu_requests, window_start, ended)):
            continue
        if any(errors != prev_npu[key][1] for key, (_, errors) in npu.items()):
            continue

        gpu_progress = [
            {"pci": pci, "client_id": client, "engine": engine, "busy_ns": delta}
            for (pci, client, engine), delta in gpu_delta.items() if delta > 0
        ]
        npu_progress = [
            {"pid": pid, "context_id": context, "completions": completions - prev_npu[pid, context][0]}
            for (pid, context), (completions, _) in npu.items() if completions > prev_npu[pid, context][0]
        ]
        if gpu_progress and npu_progress:
            windows.append({
                "started": window_start, "ended": ended, "duration_s": duration,
                "gpu_busy_ns": sum(row["busy_ns"] for row in gpu_progress),
                "npu_completions": sum(row["completions"] for row in npu_progress),
                "npu_error_counters_checked": sum(errors is not None for _, errors in npu.values()),
                "gpu_progress": gpu_progress, "npu_progress": npu_progress,
            })

    reason = None if windows else "no bounded device progress window within successful requests on both lanes"
    return {"qualified": bool(windows), "windows": windows, "reason": reason}
