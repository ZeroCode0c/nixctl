import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Every test gets its own HOME and XDG dirs; nothing touches the real machine."""
    for name, sub in (("HOME", "home"), ("XDG_CONFIG_HOME", "home/.config"),
                      ("XDG_STATE_HOME", "home/.local/state"), ("XDG_CACHE_HOME", "home/.cache")):
        d = tmp_path / sub
        d.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(name, str(d))
    for name in ("NIXCTL_REPO", "NIX_MENU_REPO", "NIXCTL_HOST", "NIXCTL_LANG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LANG", "C")
    # Repo discovery walks up from the current directory (common.repo_from_cwd). Where pytest
    # happens to be launched from must not decide what a test sees, so it is off here; a test
    # that wants it calls the function itself.
    from nixctl_lib import common
    monkeypatch.setattr(common, "repo_from_cwd", lambda start=None: None)
    from nixctl_lib import i18n
    i18n.set_lang(None)
    yield tmp_path


def load_fixture(name):
    text = (FIXTURES / name).read_text(encoding="utf-8")
    if name.endswith(".ndjson"):
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    return json.loads(text)


def pytest_configure(config):
    config.addinivalue_line("markers", "real_agent_check: run ensure_polkit_agent itself (with mocked systemctl)")
