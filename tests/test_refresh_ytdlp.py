"""The refresh script promotes a candidate only after its smoke test passes."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("smoke_fails", [False, True])
@pytest.mark.parametrize("stable_exists", [False, True])
def test_refresh_promotes_only_tested_image(
    tmp_path: Path, smoke_fails: bool, stable_exists: bool
) -> None:
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "with open(os.environ['DOCKER_CALLS'], 'a') as log:\n"
        "    log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if os.environ.get('FAIL_SMOKE') == '1' and 'run' in sys.argv:\n"
        "    sys.exit(1)\n"
        "if 'inspect' in sys.argv and os.environ['STABLE_EXISTS'] == '0':\n"
        "    sys.exit(1)\n"
    )
    docker.chmod(0o755)
    calls_file = tmp_path / "calls.jsonl"
    env = os.environ | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "DOCKER_CALLS": str(calls_file),
        "YTDLP_VERSION": "2026.11.23",
        "FAIL_SMOKE": "1" if smoke_fails else "0",
        "STABLE_EXISTS": "1" if stable_exists else "0",
    }
    project = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        ["bash", str(project / "scripts/refresh-ytdlp.sh")],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    calls = [json.loads(line) for line in calls_file.read_text().splitlines()]
    build = next(call for call in calls if "build" in call)
    smoke = next(call for call in calls if "run" in call)
    assert "-f" in build and "docker-compose.yml" in build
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
        assert not any("prune" in call for call in calls)
    else:
        assert result.returncode == 0, result.stderr
        tags = [call for call in calls if call[0] == "tag"]
        assert len(tags) == 1 + int(stable_exists)
        if stable_exists:
            assert tags[0] == ["tag", "futaba_dj:stable", "futaba_dj:previous"]
        assert tags[-1][-1] == "futaba_dj:stable"
        up_index = next(i for i, call in enumerate(calls) if "up" in call)
        prune_index = next(i for i, call in enumerate(calls) if "prune" in call)
        assert "--no-build" in calls[up_index]
        assert prune_index > up_index
        assert calls[prune_index] == [
            "image",
            "prune",
            "-f",
            "--filter",
            "label=org.futaba_dj.image=bot",
        ]


def test_dockerfile_labels_project_images() -> None:
    dockerfile = Path(__file__).resolve().parents[1] / "Dockerfile"
    assert 'LABEL org.futaba_dj.image="bot"' in dockerfile.read_text()
