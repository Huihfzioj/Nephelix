import os
from functools import lru_cache
from typing import Optional
 
import jwt
from fastapi import Depends, HTTPException, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
 
bearer_scheme = HTTPBearer()
 
import uuid

JWT_ALGORITHM = "HS256"
JWT_EXPIRY_S  = 3600 * 8                          # 8 hours
 
 
_JWT_SECRET_OVERRIDE: Optional[str] = None


def configure_jwt_secret(secret: str) -> None:
    """
    Wire the JWT secret at runtime (e.g. after fetching from Key Vault),
    without relying on environment variables.
    """
    global _JWT_SECRET_OVERRIDE
    _JWT_SECRET_OVERRIDE = secret
    _get_jwt_secret.cache_clear()


@lru_cache(maxsize=1)
def _get_jwt_secret() -> str:
    if _JWT_SECRET_OVERRIDE:
        return _JWT_SECRET_OVERRIDE
    secret = os.environ.get("JWT_SECRET")
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="JWT secret not configured",
        )
    return secret


def create_access_token(user_id: str, email: str, org_ids: list[str]) -> str:
    import time
    payload = {
        "sub":     user_id,
        "email":   email,
        "org_ids": org_ids,
        "iat":     int(time.time()),
        "exp":     int(time.time()) + JWT_EXPIRY_S,
    }
    return jwt.encode(payload, _get_jwt_secret(), algorithm=JWT_ALGORITHM)
 
 
def decode_token(token: str) -> dict:
    try:
        return jwt.decode(token, _get_jwt_secret(), algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
 
 
def get_current_user_id(
    credentials: HTTPAuthorizationCredentials = Security(bearer_scheme),
) -> uuid.UUID:
    payload = decode_token(credentials.credentials)
    return uuid.UUID(payload["sub"])
 
 
def get_current_user_orgs(
    credentials: HTTPAuthorizationCredentials = Security(bearer_scheme),
) -> list[uuid.UUID]:
    payload = decode_token(credentials.credentials)
    return [uuid.UUID(o) for o in payload.get("org_ids", [])]