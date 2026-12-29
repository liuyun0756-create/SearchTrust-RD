"""Only the opt-in business intent and an opaque reference cross API boundaries."""

from __future__ import annotations

import re
import unicodedata
from uuid import UUID

from pydantic import Field, field_validator, model_serializer, model_validator

from app.core.config import settings
from app.local_rank_grid.config import CONFIG
from app.report_v22.models import StrictModel


class GridBusiness(StrictModel):
    business_line_id: str = Field(min_length=1, max_length=120)
    query: str = Field(min_length=1, max_length=200)


def _normalized(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


class GridRequest(StrictModel):
    local_rank_grid: list[GridBusiness] | None = Field(default=None, min_length=1, max_length=CONFIG.max_lines)

    @field_validator("local_rank_grid", mode="before")
    @classmethod
    def ignore_disabled_grid(cls, value):
        return value if settings.V22_LOCAL_GRID_ENABLED else None

    @model_validator(mode="after")
    def validate_grid(self):
        lines = self.local_rank_grid
        if lines:
            if (len({_normalized(line.business_line_id) for line in lines}) != len(lines)
                    or len({_normalized(line.query) for line in lines}) != len(lines)):
                raise ValueError("duplicate local grid business or query")
            market = self.target_market
            city = _normalized(market.city or market.display_name.partition(",")[0])
            if city and any(re.search(r"(?<!\w)" + re.escape(city) + r"(?!\w)", _normalized(line.query))
                            for line in lines):
                raise ValueError("local grid queries must not include the target city")
        return self

    @model_serializer(mode="wrap")
    def omit_unset_grid(self, handler):
        data = handler(self)
        if self.local_rank_grid is None:
            data.pop("local_rank_grid", None)
        return data


class GridReference(StrictModel):
    snapshot_id: UUID
    snapshot_checksum: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
