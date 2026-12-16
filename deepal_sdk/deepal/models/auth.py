"""Authentication data models."""

from typing import Optional
from pydantic import BaseModel, Field


class AuthToken(BaseModel):
    """OAuth2 / Bearer Token model.

    The token values are left out of ``repr()`` so a logged model does not leak
    them.
    """
    access_token: str = Field(..., description="API Access Bearer Token", repr=False)
    token_type: str = Field(default="Bearer", description="Token type")
    expires_in: Optional[int] = Field(default=None, description="Expiration time in seconds")
    refresh_token: Optional[str] = Field(default=None, description="Refresh token if available", repr=False)
    cac_token: Optional[str] = Field(default=None, description="International CAC token if available", repr=False)
    ca_user_id: Optional[str] = Field(default=None, description="International CA user id if available")
    cac_user_id: Optional[str] = Field(default=None, description="International CAC user id if available")
    user_id: Optional[str] = Field(default=None, description="User ID associated with token")
