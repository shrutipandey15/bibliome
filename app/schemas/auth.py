import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, EmailStr, Field


class RegisterRequest(BaseModel):
    email: EmailStr
    # No longer asked for: left out, the reader is given a handle they can change.
    # Still accepted, for installed copies of the app that haven't updated yet.
    username: str | None = Field(default=None, min_length=3, max_length=50, pattern=r"^[a-zA-Z0-9_-]+$")
    password: str = Field(min_length=8, max_length=128)
    display_name: str | None = Field(default=None, max_length=100)
    # Which page led here: a shared card's "Find yours", a book, a search.
    # Counted into a daily total and dropped; never stored on the account and
    # never tied to the reader whose card it was.
    via: Literal["card", "book", "search", "landing", "dna", "other"] | None = None


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class AuthUser(BaseModel):
    id: uuid.UUID
    handle: str
    email: str


class AccessTokenResponse(BaseModel):
    """Shape returned by /refresh — refresh token is in the cookie, not here."""
    access_token: str
    expires_in: int


class AuthResponse(AccessTokenResponse):
    """Shape returned by login/register (auto-login)."""
    user: AuthUser

class ForgotPasswordRequest(BaseModel):
    email: EmailStr
class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str = Field(min_length=8, max_length=128)

class UserResponse(BaseModel):
    id: uuid.UUID
    email: str
    username: str
    handle: str
    display_name: str | None
    personality_type: str | None
    profile_visibility: str
    is_public: bool  # derived from profile_visibility; kept for back-compat
    is_admin: bool = False
    feelings_public: bool | None = None     # None: the app still has to show the notice
    created_at: datetime

    model_config = {"from_attributes": True}


class RefreshResponse(AccessTokenResponse):
    """Shape returned by /refresh: the new access token plus the same user
    /auth/me returns, so a cold page load needs one round trip, not two."""
    user: UserResponse