"""Suite-wide hermeticity: the shared-accelerator knobs are an operator opt-in, never a test input.

share_mode() reads os.environ directly, so an operator session that exports HOS_SHARE (or the
budget knobs) would silently switch unrelated tests into shared mode. This autouse fixture
removes them for every test; monkeypatch restores the environment afterwards.
"""
import pytest

SHARE_ENV = ("HOS_SHARE", "HOS_SHARE_SESSION_GIB", "HOS_EXPERIMENT_DRAIN_SECS")

@pytest.fixture(autouse=True)
def _hermetic_share_env(monkeypatch):
    for key in SHARE_ENV:
        monkeypatch.delenv(key, raising=False)
