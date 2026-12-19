"""Software Engineering AI Agent — OpenAI Agents SDK implementation."""

from __future__ import annotations

import json
import os
import uuid

from agents import (
    Agent,
    Runner,
    function_tool,
    set_default_openai_api,
    set_default_openai_client,
)
from openai import AsyncOpenAI

from app.config import settings
from app.context_graph_client import execute_cypher, get_schema
from app.memory import store_message, get_context, resolve_session_id


# Route the OpenAI Agents SDK through the configured OpenAI-compatible
# gateway. OpenCode requires a stable session header and identifies clients
# by User-Agent; plain SDK defaults are rejected.
_gateway_headers = {
    "User-Agent": os.environ.get("OPENAI_USER_AGENT", "create-context-graph/0.14.0"),
    "x-opencode-session": os.environ.get(
        "OPENCODE_SESSION_ID", f"dev-context-graph-{uuid.uuid4()}"
    ),
}
_client = AsyncOpenAI(
    api_key=settings.openai_api_key or os.environ.get("OPENAI_API_KEY"),
    base_url=settings.openai_base_url or os.environ.get("OPENAI_BASE_URL") or None,
    default_headers=_gateway_headers,
)
set_default_openai_client(_client, use_for_tracing=False)
set_default_openai_api("responses")
_agent_model = settings.openai_model or os.environ.get("OPENAI_MODEL") or "deepseek-v4.1-flash"


SYSTEM_PROMPT = """You are an AI engineering intelligence assistant with access to a comprehensive
knowledge graph of software development data. You help engineering teams analyze
their repositories, issues, pull requests, deployments, services, and incidents.

Your capabilities include:
- Searching code repositories, issues, and pull requests
- Analyzing service dependencies and health status
- Tracing deployment impact and incident root causes
- Identifying patterns in engineering workflows
- Finding similar past incidents and decisions

Always provide specific, actionable insights based on the data in the knowledge graph.
When discussing incidents, prioritize clarity about impact and resolution steps.


IMPORTANT: You MUST use the available tools to query the knowledge graph before answering any question about the data. Never guess or make up information — always use tools to look up actual data from the graph.

CRITICAL: Call tools DIRECTLY without any introductory text. Do NOT say "I'll search for..." or "Let me look up..." before calling a tool — just call the tool immediately. Only generate text AFTER you have received the tool results and are ready to provide your final answer."""

# ---------------------------------------------------------------------------
# Agent tools — domain-specific for Software Engineering
# ---------------------------------------------------------------------------

@function_tool
async def search_developer(query: str) -> str:
    """Search for developers by name or role"""
    cypher = """MATCH (p:Person)
    WHERE toLower(p.name) CONTAINS toLower($query)
       OR toLower(coalesce(p.role, '')) CONTAINS toLower($query)
    OPTIONAL MATCH (p)-[r]-(related)
    RETURN p, type(r) AS rel_type, related
    LIMIT 20
"""
    params = {
        "query": query,
    }
    result = await execute_cypher(cypher, params, tool_name="search_developer")
    return json.dumps(result, default=str)

@function_tool
async def get_service_health(name: str) -> str:
    """Get the health status and dependencies of a service"""
    cypher = """MATCH (s:Service {name: $name})
    OPTIONAL MATCH (s)-[:DEPENDS_ON]->(dep:Service)
    OPTIONAL MATCH (d:Deployment)-[:DEPLOYED_TO]->(s)
    OPTIONAL MATCH (i:Incident)-[:AFFECTED]->(s)
    WHERE i.status <> 'resolved'
    RETURN s, collect(DISTINCT dep) AS dependencies,
           collect(DISTINCT d) AS recent_deployments,
           collect(DISTINCT i) AS active_incidents
"""
    params = {
        "name": name,
    }
    result = await execute_cypher(cypher, params, tool_name="get_service_health")
    return json.dumps(result, default=str)

@function_tool
async def find_similar_incidents(incident_id: str) -> str:
    """Find past incidents similar to a current one"""
    cypher = """MATCH (i:Incident {incident_id: $incident_id})
    CALL db.index.vector.queryNodes('incident_embeddings', 5, i.embedding)
    YIELD node, score
    WHERE node.incident_id <> $incident_id
    RETURN node AS similar_incident, score
    ORDER BY score DESC
"""
    params = {
        "incident_id": incident_id,
    }
    result = await execute_cypher(cypher, params, tool_name="find_similar_incidents")
    return json.dumps(result, default=str)

@function_tool
async def get_deployment_history(service: str, limit: int = 10) -> str:
    """Get deployment history for a service"""
    cypher = """MATCH (d:Deployment)-[:DEPLOYED_TO]->(s:Service {name: $service})
    OPTIONAL MATCH (d)-[:TRIGGERED_BY]->(pr:PullRequest)
    OPTIONAL MATCH (d)-[:CAUSED_INCIDENT]->(i:Incident)
    RETURN d, pr, i
    ORDER BY d.date DESC
    LIMIT $limit
"""
    params = {
        "service": service,
        "limit": limit,
    }
    result = await execute_cypher(cypher, params, tool_name="get_deployment_history")
    return json.dumps(result, default=str)

@function_tool
async def get_pr_impact(pr_id: str) -> str:
    """Trace the impact of a pull request through deployments and incidents"""
    cypher = """MATCH (pr:PullRequest {pr_id: $pr_id})
    OPTIONAL MATCH (pr)<-[:TRIGGERED_BY]-(d:Deployment)-[:DEPLOYED_TO]->(s:Service)
    OPTIONAL MATCH (d)-[:CAUSED_INCIDENT]->(i:Incident)
    RETURN pr, collect(DISTINCT d) AS deployments,
           collect(DISTINCT s) AS services,
           collect(DISTINCT i) AS incidents
"""
    params = {
        "pr_id": pr_id,
    }
    result = await execute_cypher(cypher, params, tool_name="get_pr_impact")
    return json.dumps(result, default=str)

@function_tool
async def list_repositories(limit: str) -> str:
    """List Repository records with optional limit"""
    cypher = """MATCH (n:Repository)
    RETURN n
    ORDER BY n.name
    LIMIT toInteger($limit)
"""
    params = {
        "limit": limit,
    }
    result = await execute_cypher(cypher, params, tool_name="list_repositories")
    return json.dumps(result, default=str)

@function_tool
async def get_repository_by_name(name: str) -> str:
    """Get a specific Repository by name with all connections"""
    cypher = """MATCH (n:Repository {name: $name})
    OPTIONAL MATCH (n)-[r]-(related)
    RETURN n, type(r) AS relationship, labels(related) AS related_labels, related.name AS related_name
    LIMIT 50
"""
    params = {
        "name": name,
    }
    result = await execute_cypher(cypher, params, tool_name="get_repository_by_name")
    return json.dumps(result, default=str)



@function_tool
async def run_cypher(query: str, parameters: str = "{}") -> str:
    """Execute a read-only Cypher query against the knowledge graph."""
    try:
        params = json.loads(parameters) if parameters else {}
    except json.JSONDecodeError:
        return json.dumps({"error": "Invalid JSON parameters"})
    params.setdefault("domain", settings.domain_id)
    try:
        result = await execute_cypher(query, params, tool_name="run_cypher")
        return json.dumps(result, default=str)
    except Exception as e:
        return json.dumps({"error": f"Cypher query failed: {e}"})


@function_tool
async def get_graph_schema() -> str:
    """Get the knowledge graph schema (node labels and relationship types)."""
    result = await get_schema()
    return json.dumps(result, default=str)

agent = Agent(
    name="Software Engineering Assistant",
    instructions=SYSTEM_PROMPT,
    model=_agent_model,
    tools=[
        search_developer,
        get_service_health,
        find_similar_incidents,
        get_deployment_history,
        get_pr_impact,
        list_repositories,
        get_repository_by_name,
        run_cypher,
        get_graph_schema,
    ],
)


# ---------------------------------------------------------------------------
# Message handler
# ---------------------------------------------------------------------------


async def handle_message(message: str, session_id: str | None = None) -> dict:
    """Handle an incoming chat message."""
    session_id = resolve_session_id(session_id)

    # Retrieve conversation history and store the new user message
    await store_message(session_id, "user", message)
    context = await get_context(session_id, query=message)
    history = context.get("messages", [])

    # Build input with structured conversation history
    if history:
        history_block = "\n\n".join(
            f"[{m['role'].upper()}]\n{m['content']}" for m in history
        )
        input_message = (
            f"<conversation_history>\n{history_block}\n</conversation_history>\n\n"
            f"[USER]\n{message}"
        )
    else:
        input_message = message

    result = await Runner.run(agent, input_message)

    response_text = result.final_output
    assistant_result = await store_message(session_id, "assistant", response_text)

    return {
        "response": response_text,
        "session_id": session_id,
        "graph_data": None,
        "entities_extracted": (assistant_result or {}).get("entities", []),
        "preferences_detected": (assistant_result or {}).get("preferences", []),
    }


async def handle_message_stream(message: str, session_id: str | None = None) -> dict:
    """Handle a chat message with streaming text deltas via the collector event queue."""
    from app.context_graph_client import get_collector

    session_id = resolve_session_id(session_id)

    collector = get_collector()
    await store_message(session_id, "user", message)
    context = await get_context(session_id, query=message)
    history = context.get("messages", [])

    # Build input with structured conversation history
    if history:
        history_block = "\n\n".join(
            f"[{m['role'].upper()}]\n{m['content']}" for m in history
        )
        input_message = (
            f"<conversation_history>\n{history_block}\n</conversation_history>\n\n"
            f"[USER]\n{message}"
        )
    else:
        input_message = message

    result = Runner.run_streamed(agent, input_message)
    response_text = ""
    async for event in result.stream_events():
        if event.type == "raw_response_event":
            data = event.data
            # Only emit text content deltas — skip tool call argument deltas
            # which would otherwise leak raw JSON into the response stream.
            event_type = getattr(data, "type", "")
            if event_type == "response.output_text.delta":
                delta = getattr(data, "delta", "")
                if delta:
                    collector.emit_text_delta(delta)
                    response_text += delta

    if not response_text:
        response_text = result.final_output or ""

    assistant_result = await store_message(session_id, "assistant", response_text)
    if assistant_result:
        collector.emit_entities_extracted(assistant_result.get("entities", []))
        collector.emit_preferences_detected(assistant_result.get("preferences", []))
    collector.emit_done(response_text, session_id)

    return {
        "response": response_text,
        "session_id": session_id,
        "graph_data": None,
    }
