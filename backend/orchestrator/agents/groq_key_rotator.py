import logging
import os
import time
from typing import Optional
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)


class GroqKeyRotator:
    """Manages Groq API key rotation to handle rate limiting."""
    
    def __init__(self, keys: list[str] = None):
        """
        Initialize the key rotator with a list of API keys.
        
        Args:
            keys: List of Groq API keys to rotate through
        """
        self.keys: list[str] = []
        self.key_metadata: dict[int, dict] = {}
        self.current_key_index = 0
        
        if keys:
            self.keys = keys
            for i in range(len(keys)):
                self.key_metadata[i] = {
                    "exhausted": False,
                    "exhausted_at": None,
                    "cooldown_seconds": 60,
                    "last_error": None,
                    "error_count": 0,
                }
        
        if not self.keys:
            raise ValueError("No Groq API keys provided to GroqKeyRotator")
        
        logger.info(f"[groq_rotator] initialized with {len(self.keys)} API keys")
    
    def get_current_key(self) -> str:
        """Get the current active API key."""
        return self.keys[self.current_key_index]
    
    def get_current_key_index(self) -> int:
        """Get current key index for logging."""
        return self.current_key_index
    
    def is_key_available(self, key_index: int) -> bool:
        """Check if a key is available (not exhausted or cooldown expired)."""
        metadata = self.key_metadata[key_index]
        
        if not metadata["exhausted"]:
            return True
        
        exhausted_at = metadata["exhausted_at"]
        if exhausted_at:
            elapsed = (datetime.now() - exhausted_at).total_seconds()
            if elapsed >= metadata["cooldown_seconds"]:
                logger.info(
                    f"[groq_rotator] key {key_index} cooldown expired, re-enabling"
                )
                metadata["exhausted"] = False
                metadata["exhausted_at"] = None
                metadata["error_count"] = 0
                return True
        
        return False
    
    def get_next_available_key(self) -> Optional[str]:
        """
        Find the next available key and rotate to it.
        Returns None if all keys are exhausted.
        """
        num_keys = len(self.keys)
        attempts = 0
        
        while attempts < num_keys:
            next_index = (self.current_key_index + 1) % num_keys
            
            if self.is_key_available(next_index):
                self.current_key_index = next_index
                logger.info(
                    f"[groq_rotator] rotated to key {next_index} "
                    f"({next_index + 1} of {num_keys})"
                )
                return self.keys[next_index]
            
            self.current_key_index = next_index
            attempts += 1
        
        logger.error("[groq_rotator] all API keys are exhausted!")
        return None
    
    def mark_key_exhausted(self, key_index: Optional[int] = None) -> None:
        """Mark a key as rate-limited and start cooldown."""
        if key_index is None:
            key_index = self.current_key_index
        
        metadata = self.key_metadata[key_index]
        metadata["exhausted"] = True
        metadata["exhausted_at"] = datetime.now()
        metadata["error_count"] += 1
        
        logger.warning(
            f"[groq_rotator] key {key_index} marked as exhausted "
            f"(error count: {metadata['error_count']})"
        )
    
    def mark_key_recovery(self, key_index: Optional[int] = None) -> None:
        """Manually mark a key as recovered (reset cooldown)."""
        if key_index is None:
            key_index = self.current_key_index
        
        metadata = self.key_metadata[key_index]
        metadata["exhausted"] = False
        metadata["exhausted_at"] = None
        metadata["error_count"] = 0
        
        logger.info(f"[groq_rotator] key {key_index} manually recovered")
    
    def is_rate_limit_error(self, exception: Exception) -> bool:
        """Detect if an exception is a rate limit error from Groq."""
        error_str = str(exception).lower()
        
        rate_limit_indicators = [
            "rate_limit",
            "rate limit",
            "429",
            "too many requests",
            "quota",
            "requests per minute",
        ]
        
        return any(indicator in error_str for indicator in rate_limit_indicators)
    
    def get_status(self) -> dict:
        """Get status of all keys."""
        return {
            "current_key_index": self.current_key_index,
            "total_keys": len(self.keys),
            "keys_metadata": self.key_metadata,
        }
