from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class ProviderResult:
    text: str
    provider: str
    model: str


class AIProvider(ABC):
    """
    Common interface for all Korvex Reply AI providers.
    """

    name: str
    model: str

    @abstractmethod
    async def complete(
        self,
        system: str,
        user: str,
        temperature: float = 0.8,
    ) -> ProviderResult:
        """
        Generate one completion and return only the final user-facing text
        plus provider metadata.
        """
        raise NotImplementedError
