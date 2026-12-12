#!/usr/bin/env python3
"""Check a trusted local app-server connection against an independently supplied account scope."""

import argparse
import json
from pathlib import Path
import runpy


HOOK = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts" / "hos-quota-hook"))


def probe(path, expected_scope, check_quota):
    with HOOK["codex_account_connection"](path, "hos_codex_account_probe") as connection:
        first_session = HOOK["codex_active_session"](connection, 1, expected_scope)
        if check_quota:
            HOOK["codex_account_quota"](connection, 2, expected_scope)
            if HOOK["codex_active_session"](connection, 3, expected_scope) != first_session:
                raise HOOK["CodexAccountError"]("account_changed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, required=True, help="absolute path to the trusted existing local socket")
    parser.add_argument("--expected-scope-file", type=Path, required=True,
                        help="owner-only JSON with the expected userId and workspaceAccountId")
    parser.add_argument("--check-quota", action="store_true", help="also request one authenticated backend quota snapshot")
    args = parser.parse_args()
    check = "account_and_quota" if args.check_quota else "account"
    try:
        expected_scope = HOOK["read_codex_account_scope"](args.expected_scope_file)
        probe(args.socket, expected_scope, args.check_quota)
    except HOOK["CodexAccountError"] as error:
        result = {"status": "unverified", "check": check, "reason": str(error)}
    except TimeoutError:
        result = {"status": "unverified", "check": check, "reason": "timed_out"}
    except (OSError, ValueError):
        result = {"status": "unverified", "check": check, "reason": "input_or_connection_unavailable"}
    else:
        result = {"status": "matched", "check": check}
    print(json.dumps(result))
    return 0 if result["status"] == "matched" else 1


if __name__ == "__main__":
    raise SystemExit(main())
