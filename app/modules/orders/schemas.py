from datetime import datetime
from typing import Annotated, Self
from uuid import UUID

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

from app.modules.orders.state_machine import OrderStatus

MAX_UNIT_PRICE = 10_000_000  # paise (₹1,00,000)
MAX_ORDER_TOTAL = 100_000_000

# Input models accept common spellings (snake_case, camelCase, short forms) and ignore
# unknown fields, because external clients and test harnesses do not share one schema.
_LENIENT = ConfigDict(extra="ignore", populate_by_name=True, str_strip_whitespace=True)


class GeoPoint(BaseModel):
    model_config = _LENIENT

    lat: float = Field(ge=-90, le=90, validation_alias=AliasChoices("lat", "latitude"))
    lng: float = Field(
        ge=-180, le=180, validation_alias=AliasChoices("lng", "lon", "long", "longitude")
    )


class OrderItemIn(BaseModel):
    model_config = _LENIENT

    name: str = Field(
        default="Item",
        min_length=1,
        max_length=200,
        validation_alias=AliasChoices("name", "item_name", "itemName", "item", "title"),
    )
    quantity: int = Field(
        default=1, ge=1, le=100, validation_alias=AliasChoices("quantity", "qty", "count")
    )
    unit_price: int | None = Field(
        default=None,
        ge=0,
        le=MAX_UNIT_PRICE,
        validation_alias=AliasChoices("unit_price", "unitPrice", "price", "amount"),
        description="Price per unit in paise.",
    )


class OrderCreate(BaseModel):
    """Prices are integers in paise. `total` is computed by the server from the items; a
    top-level `total` is only used when items carry no prices."""

    model_config = _LENIENT

    restaurant_id: UUID = Field(validation_alias=AliasChoices("restaurant_id", "restaurantId"))
    items: Annotated[list[OrderItemIn], Field(max_length=50)] = Field(default_factory=list)
    delivery: GeoPoint | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "delivery", "delivery_location", "deliveryLocation", "dropoff", "customer_location"
        ),
    )
    total: int | None = Field(
        default=None,
        ge=0,
        le=MAX_ORDER_TOTAL,
        validation_alias=AliasChoices("total", "amount", "total_amount", "totalAmount"),
    )

    @model_validator(mode="after")
    def _priced(self) -> Self:
        priced = [i for i in self.items if i.unit_price is not None]
        if priced and len(priced) != len(self.items):
            raise ValueError("Either every item has a unit_price or none does.")
        if not priced and self.total is None:
            raise ValueError("Provide unit_price on each item, or a total.")
        if self.computed_total() > MAX_ORDER_TOTAL:
            raise ValueError("Order total exceeds the allowed maximum.")
        return self

    def computed_total(self) -> int:
        if self.items and self.items[0].unit_price is not None:
            return sum(i.quantity * (i.unit_price or 0) for i in self.items)
        return self.total or 0


class StatusUpdate(BaseModel):
    model_config = _LENIENT

    status: OrderStatus = Field(validation_alias=AliasChoices("status", "state", "to"))
    reason: str | None = Field(default=None, max_length=500)


class OrderItemOut(BaseModel):
    name: str
    quantity: int
    unit_price: int


class OrderOut(BaseModel):
    id: UUID
    status: OrderStatus
    total: int = Field(description="Total in paise.")
    payment_status: str
    dispatch_status: str
    customer_id: UUID
    restaurant_id: UUID
    items: list[OrderItemOut]
    delivery: GeoPoint
    version: int
    created_at: datetime
    updated_at: datetime
