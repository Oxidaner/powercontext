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

"""Offline assessment of the Topic Memory generation route through a standalone Gateway."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import AnyHttpUrl, ValidationError

from powercontext.builtin.runtime.config import InferenceConfig
from powercontext.server.configuration import server_settings_context


@dataclass(frozen=True)
class GatewayLoopCheck:
    finding: Literal["potential_loop", "ruled_out", "insufficient_information", "input_error"]
    reason: str
    next_step: str


def check_gateway_loop(env_file: Path, gateway_base_url: str | None, capture: str, route: str) -> GatewayLoopCheck:
    """Use foreground server run precedence without opening the runtime."""
    try:
        with server_settings_context(env_file=env_file, process_environment_overrides=True) as settings:
            inference = settings.inference
    except (OSError, RuntimeError, ValueError):
        return GatewayLoopCheck(
            "input_error",
            "Core could not load or validate the configuration.",
            "Check the environment file, JSON syntax and effective Server settings.",
        )
    if capture not in {"on", "off", "unknown"} or route not in {"auto", "gateway", "direct", "unknown"}:
        return GatewayLoopCheck(
            "input_error",
            "Invalid capture or route setting.",
            "Use --capture on|off|unknown and --route auto|gateway|direct|unknown.",
        )
    try:
        gateway = AnyHttpUrl(gateway_base_url) if gateway_base_url is not None else None
    except ValidationError:
        return GatewayLoopCheck(
            "input_error",
            "Invalid Gateway model base URL.",
            "Supply an absolute HTTP or HTTPS model base URL with --gateway-base-url.",
        )
    generation = inference.generation_base_url
    if generation is None or gateway is None:
        return GatewayLoopCheck(
            "insufficient_information",
            "The background generation or Gateway model endpoint is unknown.",
            "Verify POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL and --gateway-base-url.",
        )
    matches = str(generation).rstrip("/") == str(gateway).rstrip("/")
    if route == "direct":
        if matches:
            return GatewayLoopCheck(
                "input_error",
                "The claimed direct route matches the Gateway endpoint.",
                "Verify the background route and both model base URLs.",
            )
        return GatewayLoopCheck(
            "ruled_out",
            "The operator verified that background generation bypasses this Gateway.",
            "Recheck if the background route changes.",
        )
    if route == "unknown" or (route == "auto" and not matches):
        return GatewayLoopCheck(
            "insufficient_information",
            "The endpoints alone cannot establish whether background generation reaches this Gateway.",
            "Verify proxy routing, then use --route gateway or --route direct for the confirmed path.",
        )
    return _check_capture(inference, capture)


def _check_capture(inference: InferenceConfig, capture: str) -> GatewayLoopCheck:
    for name, value in inference.generation_headers.items():
        if name.lower() != "x-powercontext-turn":
            continue
        marker = value.get_secret_value()
        if not marker.isascii() or marker.lower() != "internal":
            return GatewayLoopCheck(
                "input_error",
                "The Gateway rejects the background X-PowerContext-Turn value with HTTP 400.",
                "Verify a single X-PowerContext-Turn: internal marker for background generation only.",
            )
        return GatewayLoopCheck(
            "ruled_out",
            "The Gateway skips capture for background generation marked X-PowerContext-Turn: internal.",
            "Recheck if the background marker or route changes.",
        )
    if capture == "off":
        return GatewayLoopCheck(
            "ruled_out",
            "Capture is explicitly disabled on this Gateway for the checked background route.",
            "Recheck the background route before enabling capture.",
        )
    if capture == "unknown":
        return GatewayLoopCheck(
            "insufficient_information",
            "The Gateway capture setting is unknown for the background route.",
            "Verify PC_GATEWAY_SEDIMENT on this Gateway and supply --capture on or off.",
        )
    return GatewayLoopCheck(
        "potential_loop",
        "Background generation reaches this Gateway with capture enabled and no internal marker. "
        "Configuration alone cannot prove a feedback loop occurred.",
        "Confirm whether capture writes back to the same Scope. Check the background route or its "
        "X-PowerContext-Turn: internal marker for background requests only.",
    )
