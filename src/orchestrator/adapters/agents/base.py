from abc import ABC, abstractmethod


class AgentExecutionCancelled(Exception):
    """Raised when the orchestrator requests the active Agent process to stop."""


class AgentAdapter(ABC):
    """Contract implemented by each local Agent CLI runtime."""

    @abstractmethod
    def run(self, execution, on_output):
        """Run one execution and return the final assistant message."""



class AgentExecutionPaused(Exception):
    """Raised when an Agent reaches a phase that requires human confirmation."""
