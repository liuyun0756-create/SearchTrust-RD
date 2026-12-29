"""References within frozen evidence. Paths are structural, never provider identifiers."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field

from app.report_v22.models import StrictModel


class Source(StrictModel):
    source: Literal["grid", "public_gbp", "competitor", "site", "serp", "confirmation"]
    snapshot_id: UUID
    path: str = Field(pattern=r"^(/[a-z0-9_]+)*$")
    collected_at: AwareDatetime

    def at(self, path: str, when: datetime | None = None) -> Source:
        return Source(source=self.source, snapshot_id=self.snapshot_id, path=self.path + path,
                      collected_at=when or self.collected_at)


def grid_source(grid) -> Source:
    return Source(source="grid", snapshot_id=grid.snapshot_id, path="", collected_at=grid.completed_at)
