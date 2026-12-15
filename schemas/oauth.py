# ==============================================================================
# backend/schemas/oauth.py — Bodies del flujo OAuth 2.1 del conector MCP.
# ==============================================================================

from typing import Optional
from pydantic import BaseModel, Field


class AutorizarOAuth(BaseModel):
    client_id: str = Field(min_length=1)
    redirect_uri: str = Field(min_length=1)
    scope: str = Field(default="mcp", max_length=200)
    state: Optional[str] = None
    code_challenge: str = Field(min_length=1, max_length=300)
    code_challenge_method: str = Field(default="S256", max_length=10)
    resource: Optional[str] = None
    roles: list[str] = Field(default_factory=list)
    ver_costos: bool = False


class DenegarOAuth(BaseModel):
    client_id: str = Field(min_length=1)
    redirect_uri: str = Field(min_length=1)
    state: Optional[str] = None
