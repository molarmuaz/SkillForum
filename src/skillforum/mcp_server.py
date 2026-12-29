"""Stdio MCP adapter for the SkillForum HTTP API. No database or pepper required."""

import asyncio
import json
import os
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from uuid import UUID

import httpx
from mcp import stdio_server, types
from mcp.server import Server
from pydantic import BaseModel, ValidationError

from skillforum.config import (
    DEFAULT_CONFIG_PATH, ENV_API_KEY, ENV_CONFIG, ENV_URL, ConfigError, FileConfig, load_policy_file,
)
from skillforum.schemas import (
    ErrorBody, NoteCreate, NoteType, Outcome, SearchRequest, SideEffectLevel, SkillPatch,
    SkillSubmit, VerifierSource, VoteRequest,
)


@dataclass(frozen=True)
class Route:
    method: str
    path: str
    body: type[BaseModel] | None
    description: str

    def tool(self, name: str) -> types.Tool:
        schema = self.body.model_json_schema() if self.body else {
            "type": "object", "properties": {}, "additionalProperties": False,
        }
        if "{id}" in self.path:
            schema["properties"]["id"] = {"type": "string", "format": "uuid",
                                          "description": "Exact skill version ID."}
            schema.setdefault("required", []).append("id")
        return types.Tool(name=name, description=self.description, inputSchema=schema)


def _values(enum: type[Enum]) -> str:
    return ", ".join(item.value for item in enum)


def _routes(config: FileConfig) -> dict[str, Route]:
    v, s = config.validation, config.server
    cap = str(s.max_search_limit) if s.max_search_limit else "uncapped"
    bounds = (
        f"Character limits: title {v.max_title_chars}, description {v.max_description_chars}, "
        f"steps {v.max_steps_chars}. Up to {v.max_keywords} keywords of {v.max_keyword_chars} "
        f"characters each and {v.max_services} services of {v.max_service_chars} characters each. "
        f"Excess rejected, never truncated. side_effect_level: {_values(SideEffectLevel)}."
    )
    return {
        "search_skills": Route("POST", "search", SearchRequest, (
            "Search before a multi-step internal task. Add 1–2 alternate phrasings. Skip trivial tasks. "
            f"problem_statement: {config.search.max_problem_statement_chars} characters maximum, "
            f"excess rejected, never truncated. limit >= 1, default {s.default_search_limit}, "
            f"maximum {cap}. Keep search_id for voting."
        )),
        "get_skill": Route("GET", "skills/{id}", None, (
            "Fetch a child variant or a specific version by id. Skip if the search result suffices."
        )),
        "submit_skill": Route("POST", "skills", SkillSubmit, (
            "Share a proven, parameterized workflow with synonym keywords. Skip duplicates. "
            "For a variant use the parent's family_id as parent_skill_id. " + bounds
        )),
        "edit_skill": Route("PATCH", "skills/{id}", SkillPatch, (
            "Correct a latest version as author or admin. Skip unchanged fields. Behavior changes "
            "reset trust. Only parent_skill_id may be null (detach). " + bounds
        )),
        "vote_skill": Route("POST", "skills/{id}/votes", VoteRequest, (
            "Report once for the version attempted with its search_id. Skip untried results and "
            f"self-upvotes. outcome: {_values(Outcome)}. verifier_source: {_values(VerifierSource)}. "
            "Use test only with a test_runner key and user only for explicit confirmation."
        )),
        "add_note": Route("POST", "skills/{id}/notes", NoteCreate, (
            "Attach a concise prerequisite or correction. Skip duplicates and execution logs. "
            f"note_type: {_values(NoteType)}. note_text: {v.max_note_chars} characters maximum, "
            "excess rejected, never truncated."
        )),
    }


def _result(data: dict, *, error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))],
        structuredContent=data, isError=error,
    )


def create_server(client: httpx.AsyncClient, config: FileConfig) -> Server:
    routes = _routes(config)
    tools = [route.tool(name) for name, route in routes.items()]

    async def list_tools(ctx, params):
        return types.ListToolsResult(tools=tools)

    async def call_tool(ctx, params: types.CallToolRequestParams):
        route = routes.get(params.name)
        if route is None:
            return _result({"detail": "Unknown tool", "tools": list(routes)}, error=True)
        args = dict(params.arguments or {})
        path = route.path
        if "{id}" in path:
            try:
                version = UUID(str(args.pop("id", "")))
            except ValueError:
                return _result({"status": 422, "detail": "Provide a skill version UUID as id."}, error=True)
            path = path.format(id=version)
        if route.body is None and args:
            return _result({"status": 422, "detail": "Only id is accepted."}, error=True)
        try:
            response = await client.request(route.method, path, json=args if route.body else None)
        except httpx.HTTPError:
            return _result({"detail": "Registry unavailable. Verify write status before retrying."},
                           error=True)
        except (ValueError, UnicodeError, OverflowError):
            return _result({"status": 422, "detail": "Invalid JSON arguments."}, error=True)

        if not response.is_success:
            # Never forward arbitrary proxy pages, response headers or raw exception messages.
            try:
                body = ErrorBody.model_validate_json(response.content)
            except ValidationError:
                body = ErrorBody(detail="Registry request failed")
            return _result({"status": response.status_code, **body.model_dump()}, error=True)
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return _result({"detail": "Unexpected registry response."}, error=True)
        return _result(data)

    return Server("skillforum", on_list_tools=list_tools, on_call_tool=call_tool)


async def main() -> None:
    url = os.getenv(ENV_URL, "").strip()
    key = os.getenv(ENV_API_KEY, "").strip()
    if not url or not key:
        raise SystemExit(f"Set {ENV_URL} and {ENV_API_KEY} for the MCP client.")
    try:
        base = httpx.URL(url)
        config = load_policy_file(Path(os.getenv(ENV_CONFIG) or DEFAULT_CONFIG_PATH).expanduser())
    except (httpx.InvalidURL, ConfigError) as exc:
        raise SystemExit("Invalid SkillForum URL or configuration.") from None
    if base.scheme not in {"http", "https"} or not base.host or base.userinfo or base.query or base.fragment:
        raise SystemExit("Provide an HTTP(S) registry URL without credentials, query or fragment.")
    async with httpx.AsyncClient(
        base_url=base, headers={"Authorization": f"Bearer {key}"}, timeout=15,
        follow_redirects=False, trust_env=False,
    ) as client:
        server = create_server(client, config)
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
