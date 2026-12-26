from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from app.modules.orders.schemas import GeoPoint


class LocationPing(GeoPoint):
    """GPS ping. Any client-supplied timestamp is ignored: the server clock decides freshness."""


class LocationAck(BaseModel):
    rider_id: UUID
    lat: float
    lng: float
    observed_at: datetime
    online: bool = True
