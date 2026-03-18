from __future__ import annotations
import time 
import logging
from abc import ABC, abstractmethod
from typing import Any 
from backend.shared.schemas.pipeline_state import PipelineState, AgentLog

logger = logging.getLogger(__name__)
## TODO : Logging persistence
class BaseAgent(ABC):

    name: str
    description: str
    required_state_keys: list[str] = []

    @abstractmethod
    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        """Core logic (implemented by each agent)
        returns a dict of state keys to update."""
        pass

    async def run(self, state: PipelineState) -> dict[str, Any]:
        """Called by Langgraph
        wraps _execute with input validation, timing, logging and error handling + retry"""
        logger.info(f"[{self.name}] starting")
        start = time.time()
        
        self._validate_inputs(state)

        try:
            result = await self._execute(state)
            duration = round(time.time() - start, 2)
            log = AgentLog(
                agent=self.name,
                status="completed",
                message=f"finished in {duration}s",
                duration_s=duration
            )
            result["logs"] = state.logs + [log]
            logger.info(f"[{self.name}] completed in {duration}s")
            return result
        except Exception as e:
            duration = round(time.time() - start, 2)
            log = AgentLog(
                agent=self.name,
                status="failed",
                message=str(e),
                duration_s=duration
            )
            logger.error(f"[{self.name}] failed: {e}")
            return {
                "logs": state.logs + [log],
                "error": f"[{self.name}] {str(e)}",
                "status": "failed"
            }
    def _validate_inputs(self, state: PipelineState) -> None:
        for key in self.required_state_keys:
            if getattr(state, key, None) is None:
                raise ValueError(
                    f"Agent {self.name} requires {key} in state but it is None."
                )