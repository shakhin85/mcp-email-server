import hashlib
import json
from collections.abc import Sequence
from functools import cached_property
from importlib.resources import files
from typing import Any

from mcp.server.extension import Extension, MethodBinding, ResourceBinding
from mcp.server.mcpserver.resources import TextResource
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS, RequestParams


class GetSkillParams(RequestParams):
    uri: str


class UsageSkill:
    def __init__(self, name: str):
        self.uri = f"skill://{name}/SKILL.md"
        source = files("mcp_email_server").joinpath("mcp_skills", name, "SKILL.md")
        self.markdown = source.read_text(encoding="utf-8")

    @cached_property
    def descriptor(self) -> dict[str, Any]:
        header = self.markdown.split("---\n", 2)[1]
        fields = dict(line.split(": ", 1) for line in header.splitlines())
        body = self.markdown.encode()
        return {
            "uri": self.uri,
            "frontmatter": {
                "name": fields["name"],
                "description": json.loads(fields["description"]),
            },
            "resources": [
                {
                    "uri": self.uri,
                    "digest": f"sha256:{hashlib.sha256(body).hexdigest()}",
                    "size": len(body),
                }
            ],
        }


class UsageSkills(Extension):
    identifier = "io.modelcontextprotocol/skills"

    def __init__(self, names: Sequence[str]):
        self._skills = {skill.uri: skill for skill in map(UsageSkill, names)}

    def resources(self) -> Sequence[ResourceBinding]:
        return [
            ResourceBinding(
                TextResource(
                    uri=skill.uri,
                    name=skill.descriptor["frontmatter"]["name"],
                    mime_type="text/markdown",
                    text=skill.markdown,
                )
            )
            for skill in self._skills.values()
        ]

    def methods(self) -> Sequence[MethodBinding]:
        return [
            MethodBinding("skills/list", RequestParams, self._list),
            MethodBinding("skills/get", GetSkillParams, self._get),
        ]

    async def _list(self, ctx: Any, params: RequestParams) -> dict[str, Any]:
        return {"skills": [skill.descriptor for skill in self._skills.values()]}

    async def _get(self, ctx: Any, params: GetSkillParams) -> dict[str, Any]:
        if params.uri not in self._skills:
            raise MCPError(INVALID_PARAMS, f"unknown skill: {params.uri}")
        return {"skill": self._skills[params.uri].descriptor}
