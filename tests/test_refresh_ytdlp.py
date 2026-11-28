"""The refresh script promotes a candidate only after its smoke test passes."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("smoke_fails", [False, True])
def test_refresh_promotes_only_tested_image(tmp_path: Path, smoke_fails: bool) -> None:
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "with open(os.environ['DOCKER_CALLS'], 'a') as log:\n"
        "    log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if os.environ.get('FAIL_SMOKE') == '1' and 'run' in sys.argv:\n"
        "    sys.exit(1)\n"
    )
    docker.chmod(0o755)
    calls_file = tmp_path / "calls.jsonl"
    env = os.environ | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "DOCKER_CALLS": str(calls_file),
        "YTDLP_VERSION": "2026.11.23",
        "FAIL_SMOKE": "1" if smoke_fails else "0",
    }
    result = subprocess.run(
        ["bash", "scripts/refresh-ytdlp.sh"],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    calls = [json.loads(line) for line in calls_file.read_text().splitlines()]
    build = next(call for call in calls if "build" in call)
    smoke = next(call for call in calls if "run" in call)
    assert "--no-cache" in build
    assert "YTDLP_VERSION=2026.11.23" in build
    smoke_command = smoke[-1]
    assert "--cookies" in smoke_command
    assert "youtube:fetch_pot=always" in smoke_command
    assert "youtubepot-bgutilhttp:base_url=http://bgutil-provider:4416" in smoke_command
    if smoke_fails:
        assert result.returncode != 0
        assert not any("tag" in call for call in calls)
        assert not any("up" in call for call in calls)
    else:
        assert result.returncode == 0, result.stderr
        assert any("tag" in call for call in calls)
        assert any("up" in call and "--no-build" in call for call in calls)
