"""Browser feedback and notification history contracts."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ResourceReference(BaseModel):
    """Identify a resource whose title and accessibility are resolved on the server."""

    kind: Literal["podcast", "episode"]
    id: int = Field(gt=0, le=2147483647)


class OperationFeedback(BaseModel):
    """Accept only the visible message and optional resource from a browser."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    message: str = Field(min_length=1, max_length=4096)
    level: Literal["pending", "success", "warning", "error"]
    resource: ResourceReference | None = None


class HistoryItem(BaseModel):
    """Describe one notification without exposing queue or owner metadata."""

    id: str
    updated_at: float
    unread: bool
    feedback: OperationFeedback
    title: str | None = None
