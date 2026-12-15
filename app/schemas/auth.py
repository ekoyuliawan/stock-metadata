"""Auth and user schemas."""

import uuid
from datetime import datetime

from pydantic import BaseModel, EmailStr, Field

from app.schemas.common import ORMModel


class RegisterRequest(BaseModel):
    email: EmailStr
    username: str = Field(min_length=3, max_length=32, pattern=r"^[A-Za-z0-9_.-]+$")
    password: str = Field(min_length=8, max_length=128)
    cf_turnstile_response: str | None = None


class LoginRequest(BaseModel):
    identifier: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=128)
    cf_turnstile_response: str | None = None


class RefreshRequest(BaseModel):
    refresh_token: str


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=10)
    password: str = Field(min_length=8, max_length=128)


class UserProfile(ORMModel):
    id: uuid.UUID
    email: str
    username: str
    role: str
    plan_slug: str = ""
    credit_balance: int
    trial_expires_at: datetime | None = None
    trial_active: bool = False
    is_active: bool


class CreditTransactionOut(ORMModel):
    id: uuid.UUID
    delta: int
    balance_after: int
    reason: str
    note: str | None = None
    created_at: datetime


class ContextPresetIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    content: str = Field(min_length=1, max_length=2000)


class ContextPresetUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    content: str | None = Field(default=None, min_length=1, max_length=2000)


class ContextPresetOut(ORMModel):
    id: uuid.UUID
    name: str
    content: str
