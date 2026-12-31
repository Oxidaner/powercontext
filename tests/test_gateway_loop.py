# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Standalone Gateway feedback-loop check through the Server CLI."""

import json
import logging
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from powercontext.server.cli import app

GATEWAY = "https://gateway.example/v1"
OTHER = "https://provider.example/v1"
MODEL = "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:private-model"
BASE = "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL"
HEADERS = "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS"
SECRETS = (
    "fake-secret",
    "Authorization",
    "X-Private",
    "private-model",
    "generation_headers",
    "POWERCONTEXT_SERVER_INFERENCE=",
)


def _flat(url: str = GATEWAY, marker: str | None = None) -> str:
    headers = {"Authorization": "Bearer fake-secret", "X-Private": "fake-secret-header"}
    if marker is not None:
        headers["x-POWERcontext-turn"] = marker
    return f"{MODEL}\n{BASE}={url}\n{HEADERS}='{json.dumps(headers)}'\n"


def _check(
    path: Path,
    content: str,
    code: int,
    *,
    endpoint: str | None = GATEWAY,
    capture: str | None = "on",
    route: str | None = None,
) -> dict[str, str]:
    path.write_text(content, encoding="utf-8")
    before = path.read_bytes()
    args = ["check-gateway-loop", "--env-file", str(path)]
    for flag, value in (("--gateway-base-url", endpoint), ("--capture", capture), ("--route", route)):
        if value is not None:
            args.extend([flag, value])
    runner = CliRunner()
    plain = runner.invoke(app, args, catch_exceptions=False)
    assert path.read_bytes() == before
    structured = runner.invoke(app, [*args, "--json"], catch_exceptions=False)
    assert path.read_bytes() == before
    for result in (plain, structured):
        assert result.exit_code == code, result.output
        assert not result.stderr
        assert not any(secret in result.output for secret in SECRETS)
    report = json.loads(structured.stdout)
    assert report.keys() == {"finding", "reason", "next_step"}
    assert (
        plain.stdout == f"Finding: {report['finding']}\nReason: {report['reason']}\nNext step: {report['next_step']}\n"
    )
    assert (
        report["finding"]
        == {0: "ruled_out", 1: "potential_loop", 2: "input_error", 3: "insufficient_information"}[code]
    )
    return report


@pytest.mark.parametrize("marker", [None, "internal", "Internal", "INTERNAL"])
def test_effective_generation_route_and_marker(tmp_path: Path, marker: str | None) -> None:
    path = tmp_path / "core.env"
    code = 1 if marker is None else 0
    report = _check(path, _flat(GATEWAY + "/", marker), code)
    inference = {
        "generation_model": "openai-chat:private-model",
        "generation_base_url": GATEWAY,
        "generation_headers": {} if marker is None else {"X-PowerContext-Turn": marker},
        "prefix_extraction_gateway_url": OTHER,
        "prefix_extraction_gateway_headers": {"X-PowerContext-Turn": "internal"},
    }
    nested = f"POWERCONTEXT_SERVER_INFERENCE='{json.dumps(inference)}'\n"
    assert _check(path, nested, code, endpoint=GATEWAY + "/") == report
    if marker is None:
        assert "capture enabled" in report["reason"]
        assert "no internal marker" in report["reason"]
        assert "cannot prove" in report["reason"]
        assert "same Scope" in report["next_step"]
        assert "background requests only" in report["next_step"]
    else:
        assert "skips capture" in report["reason"]
        assert "X-PowerContext-Turn: internal" in report["reason"]


def test_flat_overrides_nested_and_process_overrides_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "core.env"
    nested = {"generation_model": "openai-chat:private-model", "generation_base_url": OTHER}
    conflicting = f"POWERCONTEXT_SERVER_INFERENCE='{json.dumps(nested)}'\n{BASE}={GATEWAY}"
    assert _check(path, conflicting, 1) == _check(path, _flat(), 1)
    monkeypatch.setenv("POWERCONTEXT_SERVER_INFERENCE", json.dumps(nested))
    assert "proxy" in _check(path, conflicting, 3)["next_step"]


@pytest.mark.parametrize("marker", ["true", "internal ", "internal,internal", "fake-secret-marker", "ínternal"])
def test_invalid_marker_is_rejected_even_before_capture(tmp_path: Path, marker: str) -> None:
    report = _check(tmp_path / "core.env", _flat(marker=marker), 2)
    assert "HTTP 400" in report["reason"]
    assert "background generation only" in report["next_step"]


def test_capture_disabled_or_unknown(tmp_path: Path) -> None:
    path = tmp_path / "core.env"
    assert "disabled" in _check(path, _flat(), 0, capture="off")["reason"]
    assert "PC_GATEWAY_SEDIMENT" in _check(path, _flat(), 3, capture=None)["next_step"]
    assert "skips capture" in _check(path, _flat(marker="Internal"), 0, capture="unknown")["reason"]
    assert "HTTP 400" in _check(path, _flat(marker="true"), 2, capture="off")["reason"]


def test_proxy_routing_requires_confirmation(tmp_path: Path) -> None:
    path = tmp_path / "core.env"
    assert "proxy" in _check(path, _flat(OTHER), 3)["next_step"]
    assert "proxy" in _check(path, _flat(GATEWAY + "/other"), 3)["next_step"]
    assert "proxy" in _check(path, _flat(), 3, route="unknown")["next_step"]
    assert "bypasses" in _check(path, _flat(OTHER), 0, route="direct")["reason"]
    assert "matches" in _check(path, _flat(), 2, route="direct")["reason"]
    assert "same Scope" in _check(path, _flat(OTHER), 1, route="gateway")["next_step"]


def test_missing_and_invalid_operator_inputs(tmp_path: Path) -> None:
    path = tmp_path / "core.env"
    assert "GENERATION_BASE_URL" in _check(path, MODEL, 3)["next_step"]
    assert "--gateway-base-url" in _check(path, _flat(), 3, endpoint=None)["next_step"]
    _check(path, _flat(), 2, endpoint="fake-secret-url")
    _check(path, _flat(), 2, capture="fake-secret-capture")
    _check(path, _flat(), 2, route="fake-secret-route")
    result = CliRunner().invoke(app, ["check-gateway-loop", "--env-file", str(tmp_path / "fake-secret"), "--json"])
    assert result.exit_code == 2
    assert json.loads(result.output)["finding"] == "input_error"
    assert "fake-secret" not in result.output


@pytest.mark.parametrize(
    "content",
    [
        "fake-secret invalid assignment",
        "POWERCONTEXT_SERVER_INFERENCE='{fake-secret'",
        f"{MODEL}\n{HEADERS}='fake-secret'",
        f"{MODEL}\n{BASE}=fake-secret",
        _flat(marker=""),
        _flat() + "POWERCONTEXT_SERVER_HTTP_PORT=fake-secret\n",
        _flat() + f"{HEADERS}='{{}}'\n",
        f"{MODEL}\n{BASE}={GATEWAY}\n{HEADERS}="
        """'{"X-PowerContext-Turn":"internal","x-powercontext-turn":"fake-secret"}'""",
    ],
)
def test_core_input_errors_are_redacted_at_debug_level(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, content: str
) -> None:
    caplog.set_level(logging.DEBUG)
    path = tmp_path / "fake-secret.env"
    report = _check(path, "POWERCONTEXT_SERVER_LOGGING_LEVEL=DEBUG\n" + content, 2)
    assert "Core" in report["reason"]
    assert not any(secret in caplog.text for secret in SECRETS)


def test_offline_cli_does_not_open_services_or_database(tmp_path: Path) -> None:
    path = tmp_path / "core.env"
    path.write_text(_flat() + "POWERCONTEXT_SERVER_LOGGING_LEVEL=DEBUG\n", encoding="utf-8")
    before = path.read_bytes()
    script = """
import sys
from powercontext.cli.app import main

def audit(event, args):
    if event in {'socket.bind', 'socket.connect', 'socket.getaddrinfo', 'sqlite3.connect', 'subprocess.Popen'}:
        raise AssertionError(event)

sys.addaudithook(audit)
main()
"""
    result = subprocess.run(
        [
            sys.executable,
            "-X",
            "dev",
            "-c",
            script,
            "server",
            "check-gateway-loop",
            "--env-file",
            str(path),
            "--gateway-base-url",
            GATEWAY,
            "--capture",
            "on",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1, result.stderr
    assert json.loads(result.stdout)["finding"] == "potential_loop"
    assert not any(secret in result.stdout + result.stderr for secret in SECRETS)
    assert path.read_bytes() == before
