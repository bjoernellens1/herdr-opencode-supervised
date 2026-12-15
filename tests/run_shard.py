"""Run one shard of the standard unittest discovery suite."""

import argparse
from collections import Counter
from pathlib import Path
import sys
import unittest


# Rounded seconds from Actions job 152424908136. Unknown modules use test counts.
MODULE_SECONDS = {
    "test_activation": 36,
    "test_activation_launch": 86,
    "test_cloud_resume_check": 65,
    "test_cloud_session_enrollment": 44,
    "test_codex_account_binding": 41,
    "test_handover": 13,
    "test_handover_capture": 16,
    "test_install": 28,
    "test_local_rebind": 12,
    "test_managed_handback": 21,
    "test_overlap": 15,
    "test_quota": 62,
    "test_recovery_inject": 20,
    "test_remote_stop_reconcile": 23,
    "test_resume_pinned_reads": 13,
    "test_scoped_cancel": 26,
    "test_scoped_delegation": 16,
    "test_scoped_supervisor_overlay": 17,
    "test_supervisor": 16,
    "test_supervisor_actions": 30,
}


def cases(suite):
    for entry in suite:
        if isinstance(entry, unittest.TestSuite):
            yield from cases(entry)
        else:
            yield entry


def partition(suite, count):
    modules = list(suite)
    estimated_seconds = []
    for module_suite in modules:
        counts = Counter(type(case).__module__ for case in cases(module_suite))
        estimated_seconds.append(sum(
            MODULE_SECONDS.get(module, max(1, test_count / 10))
            for module, test_count in counts.items()
        ))

    assignments = [[] for _ in range(count)]
    shard_seconds = [0] * count
    # Keep the discovered suites intact and retain discovery order within each shard.
    for index in sorted(range(len(modules)), key=estimated_seconds.__getitem__, reverse=True):
        shard = min(range(count), key=shard_seconds.__getitem__)
        assignments[shard].append(index)
        shard_seconds[shard] += estimated_seconds[index]
    return [unittest.TestSuite(modules[index] for index in sorted(indices))
            for indices in assignments]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("shard", type=int, help="one-based shard index")
    parser.add_argument("count", type=int, help="total number of shards")
    args = parser.parse_args()
    if not 1 <= args.shard <= args.count:
        parser.error("shard index must be between 1 and the total shard count")

    # Keep both the tests directory and the repository on sys.path, as when
    # invoking unittest discovery with python -m from the repository root.
    sys.path.insert(1, str(Path(__file__).resolve().parents[1]))
    loader = unittest.TestLoader()
    discovered = loader.discover("tests")
    if loader.errors:
        parser.exit(1, "\n".join(loader.errors) + "\n")
    selected = partition(discovered, args.count)[args.shard - 1]
    if not selected.countTestCases():
        parser.error("no tests assigned to this shard")
    return 0 if unittest.TextTestRunner(verbosity=2).run(selected).wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
