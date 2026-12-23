from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform == "win32", reason="The smoke script requires Bash.")
@pytest.mark.parametrize("arguments", [("--pypi",), ("--pypi", "3.4.*")])
def test_pypi_smoke_requires_an_exact_version(monkeypatch, arguments):
    monkeypatch.delenv("SPLUNK_ACCESS_TOKEN", raising=False)
    script = Path(__file__).parent / "smoke" / "smoke-test-package.sh"
    result = subprocess.run(["bash", str(script), *arguments], capture_output=True, text=True, check=False)

    assert result.returncode == 2
    assert "[--pypi VERSION]" in result.stderr
