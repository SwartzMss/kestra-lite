"""Agent runtime adapter registry."""

from orchestrator.adapters.agents.base import AgentAdapter
from orchestrator.adapters.agents.trae_acp import TraeAcpAdapter


def get_agent_adapter(name: str) -> AgentAdapter:
    if name == "trae":
        return TraeAcpAdapter()
    raise ValueError(f"Unsupported Agent adapter: {name}")
