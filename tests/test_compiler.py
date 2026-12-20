"""The Nix compiler (nix/compiler, SPEC §16): its messages live in the CLI's catalogs.

The compiler's own tests are Nix (nix/compiler/tests, `tools/test-compiler.sh`, the
flake's `checks`); they run here too when `nix` is on PATH and can evaluate.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from nixctl_lib import i18n

ROOT = Path(__file__).resolve().parent.parent
SOURCE = (ROOT / "nix" / "compiler" / "default.nix").read_text()


def test_every_message_the_compiler_uses_exists():
    en = i18n.catalog("en")
    used = set(re.findall(r'\bM "(compiler\.[\w.]+)"', SOURCE))
    assert used and not sorted(k for k in used if k not in en)


def test_every_error_code_has_a_name():
    en = i18n.catalog("en")
    codes = set(re.findall(r'\berr "(\w+)"', SOURCE)) | set(re.findall(r'\be "(\w+)" \(M', SOURCE))
    assert codes and not sorted(c for c in codes if f"compiler.code.{c}" not in en)


def test_no_unused_compiler_messages():
    en = i18n.catalog("en")
    used = set(re.findall(r'\bM "(compiler\.[\w.]+)"', SOURCE))
    unused = sorted(k for k in en if k.startswith("compiler.") and not k.startswith("compiler.code.") and k not in used)
    assert not unused, unused


@pytest.mark.skipif(not shutil.which("nix") or not (ROOT / ".git").exists(), reason="needs nix and a git checkout")
def test_nix_suite():
    r = subprocess.run([str(ROOT / "tools" / "test-compiler.sh")], capture_output=True, text=True, timeout=600)
    if "error:" in r.stderr and "experimental" in r.stderr:
        pytest.skip("nix cannot evaluate here")
    assert r.returncode == 0, r.stdout + r.stderr
