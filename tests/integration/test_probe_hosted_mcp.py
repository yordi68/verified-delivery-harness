from __future__ import annotations

import base64
import json

from scripts.probe_hosted_mcp import main as probe_main
from tests.helpers import HarnessProcess


def test_probe_hosted_mcp_describe_health_and_secret_safety(tmp_path, monkeypatch, capsys):
    work = tmp_path / "work"
    with HarnessProcess(work) as server:
        out_path = tmp_path / "probe.json"
        code = probe_main(
            [
                "--url",
                server.mcp_url,
                "--secret",
                server.secret,
                "--json-out",
                str(out_path),
                "--timeout",
                "5",
            ]
        )
        captured = capsys.readouterr()
        summary = json.loads(captured.out)
        assert code == 0, captured.out
        assert summary["ok"] is True
        assert summary["url"] == server.mcp_url
        assert summary["contract_version"] == "1"
        assert summary["name"] == "forge"
        assert isinstance(summary["version"], str) and summary["version"]
        assert isinstance(summary["models"], list)
        assert isinstance(summary["harnesses"], list) and summary["harnesses"]
        assert isinstance(summary["describe_ms"], (int, float))
        assert 0 <= summary["describe_ms"] <= 5000
        assert summary["health_status"] == "ok"
        assert summary["error"] is None
        assert set(summary) == {
            "ok",
            "url",
            "contract_version",
            "name",
            "version",
            "models",
            "harnesses",
            "describe_ms",
            "health_status",
            "error",
        }
        raw_secret = base64.b64decode(server.secret.removeprefix("whsec_")).decode("ascii")
        assert server.secret not in captured.out
        assert server.secret not in captured.err
        assert raw_secret not in captured.out
        assert raw_secret not in captured.err
        assert json.loads(out_path.read_text(encoding="utf-8")) == summary

        monkeypatch.setenv("FREIGHT_PROBE_SECRET", server.secret)
        env_code = probe_main(
            [
                "--url",
                server.mcp_url,
                "--secret-env",
                "FREIGHT_PROBE_SECRET",
                "--timeout",
                "5",
            ]
        )
        env_captured = capsys.readouterr()
        assert env_code == 0
        assert json.loads(env_captured.out)["ok"] is True
        assert server.secret not in env_captured.out
        assert server.secret not in env_captured.err
        assert raw_secret not in env_captured.out
        assert raw_secret not in env_captured.err

        bad_secret = "whsec_" + base64.b64encode(b"wrong-registration-secret-123456").decode("ascii")
        bad_code = probe_main(
            [
                "--url",
                server.mcp_url,
                "--secret",
                bad_secret,
                "--timeout",
                "5",
            ]
        )
        bad_captured = capsys.readouterr()
        bad_summary = json.loads(bad_captured.out)
        assert bad_code == 1
        assert bad_summary["ok"] is False
        assert bad_summary["error"]
        assert bad_summary["health_status"] == "ok"
        assert bad_secret not in bad_captured.out
        assert bad_secret not in bad_captured.err
        bad_raw = base64.b64decode(bad_secret.removeprefix("whsec_")).decode("ascii")
        assert bad_raw not in bad_captured.out
        assert bad_raw not in bad_captured.err
