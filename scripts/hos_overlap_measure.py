"""Evaluate attributed GPU and NPU activity for dual-lane validation."""

from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Mapping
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


def _request_end_index(spans, *, strict=False):
    """Index the latest end of any single request started by a given time."""
    valid = []
    for span in spans:
        if isinstance(span, (list, tuple)) and len(span) == 2:
            bounds = _time_bounds(*span)
            if strict and bounds is not None and 0 <= span[0] < span[1]:
                valid.append(tuple(span))
                continue
            if not strict and bounds is not None and bounds[0] < bounds[1]:
                valid.append(bounds)
        if strict:
            return None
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


def _npu_progress(npu, previous):
    if npu.keys() != previous.keys() or any(
        errors != previous[key][1] for key, (_, errors) in npu.items()
    ):
        return []
    return [
        {"pid": pid, "context_id": context, "completions": completions - previous[pid, context][0]}
        for (pid, context), (completions, _) in npu.items() if completions > previous[pid, context][0]
    ]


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
                _request_covers(gpu_requests, window_start, ended) and
                _request_covers(npu_requests, window_start, ended)):
            continue
        gpu_progress = [
            {"pci": pci, "client_id": client, "engine": engine, "busy_ns": delta}
            for (pci, client, engine), delta in gpu_delta.items() if delta > 0
        ]
        npu_progress = _npu_progress(npu, prev_npu)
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


def _record_sequence(value):
    return isinstance(value, Iterable) and not isinstance(value, (str, bytes, bytearray, Mapping))


def _dispatch_end_order(dispatches):
    ordered = []
    for pair in dispatches:
        if not (isinstance(pair, (list, tuple)) and len(pair) == 2):
            return None
        started_ns, ended_ns = pair
        if not (_nonnegative_int(started_ns) and _nonnegative_int(ended_ns) and started_ns < ended_ns):
            return None
        ordered.append((ended_ns, started_ns))
    return sorted(ordered)


def _inward_sample_ns(started, ended):
    # Use the exact represented value. A rounded float product can admit a
    # dispatch a fraction of a nanosecond outside the sample bracket.
    start_num, start_den = started.as_integer_ratio()
    end_num, end_den = ended.as_integer_ratio()
    return -(-start_num * 1_000_000_000 // start_den), end_num * 1_000_000_000 // end_den


def dispatches_in_requests(dispatches, spans):
    """Count complete dispatch bounds in each request, using start-sorted dispatches."""
    counts = []
    for started, ended in spans:
        first, last = _inward_sample_ns(started, ended)
        left = bisect_left(dispatches, (first,))
        right = bisect_left(dispatches, (last,))
        counts.append(sum(dispatches[index][1] <= last for index in range(left, right)))
    return counts


def measure_dispatch_progress(samples, dispatches, gpu_spans, npu_spans, *, max_interval_s=1.0):
    """Find an attributed GPU dispatch and XDNA progress in the same window.

    The caller attests the trace and supplies conservative dispatch bounds as
    integer host-monotonic nanoseconds. XDNA samples and successful request
    spans use host-monotonic seconds, as in measure_device_progress. An
    eligible window contains two adjacent XDNA reads and the whole dispatch
    inside a single successful request on each lane. The report retains one
    dispatch witness per qualifying window.
    """
    windows = []
    if not _finite_number(max_interval_s) or max_interval_s <= 0:
        return {"qualified": False, "windows": windows, "reason": "invalid maximum sample interval"}
    if not all(_record_sequence(value) for value in (samples, dispatches, gpu_spans, npu_spans)):
        return {"qualified": False, "windows": windows, "reason": "invalid progress evidence collection"}
    ordered_dispatches = _dispatch_end_order(dispatches)
    if ordered_dispatches is None:
        return {"qualified": False, "windows": windows, "reason": "invalid GPU dispatch bounds"}
    gpu_requests = _request_end_index(gpu_spans, strict=True)
    npu_requests = _request_end_index(npu_spans, strict=True)
    if gpu_requests is None or npu_requests is None:
        return {"qualified": False, "windows": windows, "reason": "invalid successful request bounds"}
    highest_npu = {}
    previous = None
    last_end = -math.inf
    dispatch_index = 0
    witness = None

    for sample in samples:
        preceding = previous
        previous = None
        if not isinstance(sample, Mapping):
            continue
        started, ended = sample.get("started"), sample.get("ended")
        if _time_bounds(started, ended) is None or started < 0:
            continue
        if started < last_end:
            last_end = max(last_end, ended)
            continue
        last_end = ended
        npu = sample.get("npu")
        if not _valid_npu_counters(npu) or _update_npu_high_water(npu, highest_npu):
            continue
        previous = started, {key: tuple(counts) for key, counts in npu.items()}
        if preceding is None:
            continue
        window_start, prev_npu = preceding
        duration = ended - window_start
        if not (0 < duration <= max_interval_s and
                _request_covers(gpu_requests, window_start, ended) and
                _request_covers(npu_requests, window_start, ended)):
            continue
        npu_progress = _npu_progress(npu, prev_npu)
        if not npu_progress:
            continue

        bracket_start, bracket_end = _inward_sample_ns(window_start, ended)
        # Ends of eligible windows are monotone. Among dispatches ending
        # by this bracket, the latest start is the best containment witness.
        while dispatch_index < len(ordered_dispatches) and ordered_dispatches[dispatch_index][0] <= bracket_end:
            dispatch_end, dispatch_start = ordered_dispatches[dispatch_index]
            dispatch_index += 1
            if witness is None or dispatch_start > witness["started_ns"]:
                witness = {"started_ns": dispatch_start, "ended_ns": dispatch_end}
        if witness is not None and witness["started_ns"] >= bracket_start:
            windows.append({
                "started": window_start, "ended": ended, "duration_s": duration,
                "gpu_dispatch": witness,
                "npu_completions": sum(row["completions"] for row in npu_progress),
                "npu_error_counters_checked": sum(errors is not None for _, errors in npu.values()),
                "npu_progress": npu_progress,
            })

    reason = None if windows else "no bounded device progress window within successful requests on both lanes"
    return {"qualified": bool(windows), "windows": windows, "reason": reason}
