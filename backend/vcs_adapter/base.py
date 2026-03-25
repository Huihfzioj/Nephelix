from abc import ABC, abstractmethod

class BaseVCSAdapter(ABC):

    @abstractmethod
    def clone(self, url: str, token: str = "") -> bool:
        """
        Clone the repo into an isolated env.
        Returns True if cloned successfully, False otherwise"""
        pass

    @abstractmethod
    def verify(self) -> bool:
        """
        Verify that the cloned repo is accessible and non-empty"""
        pass

    @abstractmethod
    def destroy(self) -> None:
        """
        Destroy the isolated env."""
        pass