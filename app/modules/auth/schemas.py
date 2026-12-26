from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.security import Role
from app.modules.orders.schemas import GeoPoint

_EMAIL_MAX = 254


def _normalise_email(value: str) -> str:
    value = value.strip().lower()
    local, _, domain = value.partition("@")
    if not local or "." not in domain or " " in value or len(value) > _EMAIL_MAX:
        raise ValueError("Enter a valid email address.")
    return value


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    email: str
    password: str = Field(min_length=8, max_length=128)
    name: str = Field(min_length=1, max_length=120)
    # ADMIN accounts are never self-registered; they are created by the seed script.
    role: Literal["CUSTOMER", "RESTAURANT", "RIDER"] = "CUSTOMER"
    location: GeoPoint | None = Field(default=None, description="Required for RESTAURANT.")
    capacity: int = Field(default=2, ge=1, le=5, description="Used for RIDER.")

    @field_validator("email")
    @classmethod
    def _email(cls, value: str) -> str:
        return _normalise_email(value)

    @model_validator(mode="after")
    def _restaurant_location(self) -> Self:
        if self.role == "RESTAURANT" and self.location is None:
            raise ValueError("location is required for restaurant accounts.")
        return self


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str
    password: str = Field(max_length=128)


class TokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105
    role: Role
    user_id: UUID
    actor_id: UUID = Field(
        description="Id used in URLs: rider id, restaurant id, or user id for customers/admins."
    )
