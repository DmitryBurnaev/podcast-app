from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class SystemInfo(BaseModel):
    """System information response model."""

    status: str = "ok"
    vendors: list[str] = Field(default_factory=list)


class HealthCheck(BaseModel):
    """Health check response model."""

    status: Literal["ok", "error"]
    checks: dict[str, Literal["ok", "error"]]
    timestamp: datetime
