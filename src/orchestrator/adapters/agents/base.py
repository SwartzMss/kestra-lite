from abc import ABC, abstractmethod


class AgentAdapter(ABC):
    """Contract implemented by each local Agent CLI runtime."""

    @abstractmethod
    def run(self, execution, on_output):
        """Run one execution and return the final assistant message."""
