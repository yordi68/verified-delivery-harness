from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _setup_fake_docker(tmp_path: Path, *, health_ok_substring: str | None = None) -> tuple[Path, Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    state_file = tmp_path / "docker-state.txt"
    calls_file = tmp_path / "docker-calls.txt"
    container_marker = tmp_path / "container-exists"
    docker_script = f"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

state = Path({str(state_file)!r})
calls = Path({str(calls_file)!r})
marker = Path({str(container_marker)!r})
args = sys.argv[1:]
calls.open("a", encoding="utf-8").write(json.dumps(args) + "\\n")
if not args:
    sys.exit(1)
cmd = args[0]
if cmd == "info":
    sys.exit(0)
if cmd == "image" and len(args) > 1 and args[1] == "inspect":
    sys.exit(0)
if cmd == "build":
    sys.exit(0)
if cmd == "inspect":
    if len(args) == 2:
        sys.exit(0 if marker.exists() else 1)
    if len(args) >= 4 and args[1] == "-f":
        fmt = args[2]
        if ".State.Running" in fmt:
            unhealthy = Path({str(tmp_path / "unhealthy")!r})
            print("false" if unhealthy.exists() else "true")
            sys.exit(0)
        if marker.exists():
            if ".Config.Image" in fmt:
                print("forge-harness:old")
                sys.exit(0)
            if "Mounts" in fmt:
                print("/srv/forge/old-work")
                sys.exit(0)
        sys.exit(1)
    sys.exit(1)
if cmd == "run":
    image = args[-1]
    volume = ""
    for index, item in enumerate(args):
        if item == "-v" and index + 1 < len(args):
            volume = args[index + 1].split(":", 1)[0]
    state.write_text(json.dumps({{"image": image, "volume": volume}}), encoding="utf-8")
    marker.write_text("exists", encoding="utf-8")
    print("container-new")
    sys.exit(0)
if cmd == "rm":
    if marker.exists():
        marker.unlink()
    sys.exit(0)
if cmd == "logs":
    print("log line")
    sys.exit(0)
if cmd == "tag":
    sys.exit(0)
sys.exit(0)
"""
    _write_executable(bin_dir / "docker", docker_script)
    health_ok = health_ok_substring or ""
    curl_script = f"""#!/usr/bin/env python3
import json
import sys
from pathlib import Path

state = Path({str(state_file)!r})
ok_substring = {health_ok!r}
if state.exists():
    data = json.loads(state.read_text(encoding="utf-8"))
    image = str(data.get("image") or "")
    if ok_substring and ok_substring not in image:
        Path({str(tmp_path / "unhealthy")!r}).write_text("1", encoding="utf-8")
        sys.exit(22)
    unhealthy = Path({str(tmp_path / "unhealthy")!r})
    if unhealthy.exists():
        unhealthy.unlink()
print('{{"status":"ok"}}')
sys.exit(0)
"""
    _write_executable(bin_dir / "curl", curl_script)
    return bin_dir, calls_file, state_file


def _run_remote_deploy(tmp_path: Path, bin_dir: Path, work_volume: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["APP_DIR"] = str(tmp_path / "app")
    env["CONTAINER_NAME"] = "forge-harness"
    env["ENV_FILE"] = str(tmp_path / "forge.env")
    env["WORK_VOLUME"] = work_volume
    env["HOST_BIND"] = "127.0.0.1:8000:8000"
    env["HEALTH_URL"] = "http://127.0.0.1:8000/health"
    (tmp_path / "forge.env").write_text("PLACEHOLDER=1\n", encoding="utf-8")
    (tmp_path / "app").mkdir(exist_ok=True)
    return subprocess.run(
        ["bash", str(ROOT / "scripts" / "remote_deploy.sh"), "testtag", "forge-harness:base"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_remote_deploy_selects_fresh_work_volume_and_preserves_original(tmp_path):
    original = tmp_path / "old-work"
    original.mkdir()
    (original / "marker.txt").write_text("keep", encoding="utf-8")
    fresh = tmp_path / "fresh-work"
    bin_dir, calls_file, state_file = _setup_fake_docker(tmp_path, health_ok_substring="testtag")
    (tmp_path / "container-exists").write_text("exists", encoding="utf-8")
    proc = _run_remote_deploy(tmp_path, bin_dir, str(fresh))
    assert proc.returncode == 0, proc.stderr
    assert fresh.is_dir()
    state = state_file.read_text(encoding="utf-8")
    assert str(fresh) in state
    assert "/srv/forge/old-work" in proc.stdout
    assert (original / "marker.txt").read_text(encoding="utf-8") == "keep"
    assert "Original work volume preserved for rollback" in proc.stdout
    calls = calls_file.read_text(encoding="utf-8")
    assert str(fresh) in calls


def test_remote_deploy_rolls_back_to_previous_image_and_original_volume(tmp_path):
    original = tmp_path / "old-work"
    original.mkdir()
    fresh = tmp_path / "fresh-work"
    bin_dir, calls_file, state_file = _setup_fake_docker(tmp_path, health_ok_substring="forge-harness:old")
    (tmp_path / "container-exists").write_text("exists", encoding="utf-8")
    proc = _run_remote_deploy(tmp_path, bin_dir, str(fresh))
    assert proc.returncode != 0
    state = state_file.read_text(encoding="utf-8")
    assert "forge-harness:old" in state
    assert "/srv/forge/old-work" in state
    assert str(fresh) not in state
    assert "Rolling back to previous image" in proc.stderr or "Rolling back to previous image" in proc.stdout
    assert "work volume: /srv/forge/old-work" in proc.stdout or "work volume: /srv/forge/old-work" in proc.stderr


def test_deploy_vps_forwards_selected_work_volume(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "ssh-calls.txt"
    ssh_script = f"""#!/usr/bin/env python3
import json
import sys
from pathlib import Path

Path({str(log_file)!r}).open("a", encoding="utf-8").write(json.dumps(sys.argv[1:]) + "\\n")
sys.stdin.buffer.read()
sys.exit(0)
"""
    _write_executable(bin_dir / "ssh", ssh_script)
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["VPS_HOST"] = "vps.example.test"
    env["VPS_USER"] = "deploy"
    env["VPS_SSH_KEY_FILE"] = ""
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text("", encoding="utf-8")
    env["VPS_KNOWN_HOSTS_FILE"] = str(known_hosts)
    env["WORK_VOLUME"] = "/srv/forge/fresh-work"
    env["DEPLOY_TAG"] = "testtag"
    proc = subprocess.run(
        ["bash", str(ROOT / "scripts" / "deploy_vps.sh")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    calls = log_file.read_text(encoding="utf-8")
    assert "WORK_VOLUME='/srv/forge/fresh-work'" in calls
    assert "scripts/remote_deploy.sh" in calls
