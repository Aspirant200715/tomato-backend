"""Imports every ORM model so Base.metadata is complete (used by Alembic and tests)."""

from app.database import Base

__all__ = ["Base"]
