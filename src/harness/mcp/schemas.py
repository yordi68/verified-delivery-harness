"""Pydantic schemas for Factory contract v1 inputs and outputs."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class WorldInfo(BaseModel):
    model_config = ConfigDict(extra="allow")

    mcp_url: str
    factory_token: str
    app_token: str
    expires_at: Any | None = None


class SubmitOrderInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    order_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    kind: Literal["new_product", "change"]
    product_id: str | None = None
    client_name: str | None = None
    request_text: str | None = None
    world: WorldInfo
    virtual_now: str | None = None
    model_gateway: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _check_change_product(self) -> "SubmitOrderInput":
        if self.kind == "change" and not self.product_id:
            raise ValueError("product_id is required for change orders")
        return self


class DeliverInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    product_id: str = Field(min_length=1)
    request_id: str = Field(min_length=1)
    kind: str | None = None
    virtual_now: str | None = None
    payload: Any = None


class OrderStatusOutput(BaseModel):
    state: Literal["queued", "discovering", "building", "testing", "deploying", "live", "failed"]
    stage: str | None = None
    note: str | None = None
    release: str | None = None


class DeliverOutput(BaseModel):
    request_id: str
    status: Literal["handled", "deferred", "rejected"]
    served_by_version: str | None = None
    summary: str | None = Field(default=None, max_length=2000)
