"""Provider-free checks for the Mac MLKV smoke's admission and evidence boundaries."""

import hashlib
import importlib.util
import json
from pathlib import Path
import signal
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "docs/bench/mac-mlkv-smoke.py"
SPEC = importlib.util.spec_from_file_location("mac_mlkv_smoke", SCRIPT)
MAC = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MAC)


@pytest.mark.parametrize("value", ["", "2", "4", "1\n2"])
def test_native_pressure_refusal_precedes_artifact_access(value):
    with patch.object(MAC, "sys", SimpleNamespace(platform="darwin")), \
         patch.object(MAC.platform, "machine", return_value="arm64"), \
         patch.object(MAC.subprocess, "check_output", return_value=value), \
         patch.object(MAC, "stage_files") as stage:
        with pytest.raises(MAC.PressureStop):
            MAC.smoke(SimpleNamespace())
    stage.assert_not_called()


@pytest.mark.parametrize("method", ["git", "lfs"])
def test_exact_stage_and_wrong_artifact_rejection(tmp_path, method):
    source = tmp_path / "source"
    source.mkdir()
    payload = b"abc"
    path = source / "weight"
    path.write_bytes(payload)
    spec = {"path": "weight", "size_bytes": 3,
            "git_blob_sha1": hashlib.sha1(b"blob 3\0abc").hexdigest()}
    if method == "lfs":
        spec["lfs_sha256"] = hashlib.sha256(payload).hexdigest()

    with patch.object(MAC, "require_normal_pressure"):
        MAC.stage_files(source, tmp_path / "working", [spec])
        assert (tmp_path / "working" / "weight").read_bytes() == payload
        path.write_bytes(b"bad")
        with pytest.raises(ValueError, match="digest or size mismatch"):
            MAC.stage_files(source, tmp_path / "wrong-digest", [spec])
        path.unlink()
        outside = tmp_path / "outside"
        outside.write_bytes(payload)
        path.symlink_to(outside)
        with pytest.raises(ValueError, match="regular pinned file"):
            MAC.stage_files(source, tmp_path / "symlink", [spec])


def test_pressure_change_after_start_reaps_only_owned_group(tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    binary = tmp_path / "native"
    binary.write_bytes(b"synthetic executable")
    receipt = {}
    child = Mock(pid=91051)
    child.__enter__ = Mock(return_value=child)
    child.__exit__ = Mock(return_value=False)
    child.poll.side_effect = [None, None, -signal.SIGTERM]
    with patch.object(MAC, "require_normal_pressure",
                      side_effect=[None, MAC.PressureStop("warning")]), \
         patch.object(MAC.subprocess, "Popen", return_value=child) as started, \
         patch.object(MAC.os, "killpg") as stopped:
        with pytest.raises(MAC.PressureStop, match="warning"):
            MAC.run_child(binary, scratch, evidence, receipt)
    assert receipt["child_started"] and receipt["child_reaped"]
    assert started.call_args.kwargs["start_new_session"] is True
    profile = started.call_args.args[0][2]
    assert "(deny network*)" in profile and "Documents" in profile
    stopped.assert_called_once_with(child.pid, signal.SIGTERM)
    child.wait.assert_called_once_with(timeout=3)


def test_staging_failure_removes_scratch_without_launch(tmp_path):
    binary = tmp_path / "trusted-runner"
    binary.touch(mode=0o700)
    evidence = tmp_path / "evidence"

    def fail(source, destination, files):
        destination.mkdir()
        (destination / "unfinished").touch()
        raise ValueError("artifact rejected")

    args = SimpleNamespace(runner=binary, evidence_dir=evidence,
                           model_dir=tmp_path, tokenizer_dir=tmp_path)
    with patch.object(MAC, "require_normal_pressure"), \
         patch.object(MAC, "stage_files", side_effect=fail) as stage, \
         patch.object(MAC, "run_child") as launched:
        with pytest.raises(ValueError, match="artifact rejected"):
            MAC.smoke(args)
    launched.assert_not_called()
    assert not stage.call_args.args[1].parent.exists()
    receipt = json.loads((evidence / "receipt.json").read_text())
    assert not receipt["accepted"] and not receipt["child_started"]


def test_mixed_or_oversized_output_does_not_pass():
    result = {"token_ids": [15, 248045], "prompt_tokens": 40, "answer": "LIME"}

    def native_line(data):
        return "HOS_MLKV_RESULT " + json.dumps(data)

    assert MAC.score(native_line(result)) == result
    for changed in ({"answer": "PLUM"}, {"answer": "LIME or PLUM"}, {"token_ids": [1] * 17},
                    {"token_ids": [True]}, {"prompt_tokens": 129}):
        with pytest.raises(ValueError, match="exact answer or token checks"):
            MAC.score(native_line(result | changed))
    with pytest.raises(ValueError, match="one native generation result"):
        MAC.score("\n".join([native_line(result), native_line(result)]))


def test_manifest_has_only_the_selected_payload():
    pins = json.loads(MAC.PINS.read_text())
    for name, count, size in (("model", 13, 1261991992), ("tokenizer", 3, 12827598)):
        files = pins[name]["files"]
        assert len({file["path"] for file in files}) == count
        assert sum(file["size_bytes"] for file in files) == size
