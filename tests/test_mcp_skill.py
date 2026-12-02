from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from importlib.resources import files
from pathlib import Path
from typing import Any

import pytest
from mcp.types import CallToolRequestParams

from mcp_email_server import app as app_module
from mcp_email_server.config import EmailServer

SKILL_URI = "skill://mcp-email/SKILL.md"
SKILL_BYTES = files("mcp_email_server").joinpath("mcp_skills", "mcp-email", "SKILL.md").read_bytes()
CLIENT_META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "0"},
    "io.modelcontextprotocol/clientCapabilities": {},
}
Request = Callable[..., dict[str, Any]]


@pytest.fixture
def request_modern(tmp_path: Path) -> Iterator[Request]:
    config = tmp_path / "config.toml"
    config.write_text('credential_storage = "plaintext"\n', encoding="utf-8")
    environment = {key: value for key, value in os.environ.items() if not key.startswith("MCP_EMAIL_SERVER_")}
    environment["MCP_EMAIL_SERVER_CONFIG_PATH"] = str(config)
    server = subprocess.Popen(  # noqa: S603
        [str(Path(sys.executable).with_name("mcp-email-server")), "stdio"],
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    assert server.stdin is not None
    assert server.stdout is not None
    requests, responses = server.stdin, server.stdout

    def send(method: str, **params: Any) -> dict[str, Any]:
        envelope = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, "_meta": CLIENT_META}}
        requests.write(json.dumps(envelope).encode() + b"\n")
        requests.flush()
        return json.loads(responses.readline())

    yield send
    server.kill()
    server.communicate()


@pytest.mark.slow
def test_server_declares_and_serves_the_skill(request_modern: Request) -> None:
    capabilities = request_modern("server/discover")["result"]["capabilities"]
    assert capabilities["extensions"] == {"io.modelcontextprotocol/skills": {}}
    assert "resources" in capabilities

    [skill] = request_modern("skills/list")["result"]["skills"]
    assert skill["uri"] == SKILL_URI
    assert skill["frontmatter"].keys() == {"name", "description"}
    assert skill["resources"] == [
        {
            "uri": SKILL_URI,
            "digest": f"sha256:{hashlib.sha256(SKILL_BYTES).hexdigest()}",
            "size": len(SKILL_BYTES),
        }
    ]
    assert request_modern("skills/get", uri=SKILL_URI)["result"]["skill"] == skill

    [content] = request_modern("resources/read", uri=SKILL_URI)["result"]["contents"]
    assert content["text"].encode() == SKILL_BYTES
    assert "error" in request_modern("skills/get", uri="skill://other/SKILL.md")


@pytest.mark.slow
def test_tool_failure_text_reaches_the_client(request_modern: Request) -> None:
    result = request_modern("tools/call", name="list_mailboxes", arguments={"account_name": "missing"})["result"]
    assert result["isError"] is True
    [content] = result["content"]
    reason = content["text"].removeprefix("Error executing tool list_mailboxes").strip(": ")
    assert reason


@pytest.mark.asyncio
async def test_settings_validation_failure_names_fields_without_values(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def load_broken_settings(_query: object) -> None:
        EmailServer.model_validate({"password": "PASSWORD_SENTINEL"})

    monkeypatch.setattr(app_module, "list_mailboxes_query", load_broken_settings)
    params = CallToolRequestParams(name="list_mailboxes", arguments={"account_name": "any"})
    with caplog.at_level(logging.DEBUG):
        result = await app_module.mcp._handle_call_tool(None, params)
    assert result.is_error is True
    assert "host" in result.content[0].text
    assert "PASSWORD_SENTINEL" not in result.content[0].text
    assert "PASSWORD_SENTINEL" not in caplog.text


def test_skill_header_has_only_name_and_description() -> None:
    header = SKILL_BYTES.decode().split("---\n", 2)[1]
    assert [line.split(": ", 1)[0] for line in header.splitlines()] == ["name", "description"]
