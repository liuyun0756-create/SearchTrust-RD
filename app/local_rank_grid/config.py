"""The frozen v1 observation plan. Changes affecting measurements need a new version."""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class GridConfig:
    schema_version: str = "local_rank_grid_config_v1"
    engine: str = "google_maps"
    search_type: str = "search"
    directions: tuple[str, ...] = ("NW", "N", "NE", "W", "Center", "E", "SW", "S", "SE")
    side: int = 3
    spacing_km: float = 8.0
    earth_radius_km: float = 6371.0088
    zoom: int = 13
    top: int = 20
    remote_km: float = 80.0
    max_remote: int = 2
    min_local: int = 15
    min_qualified: int = 6
    max_lines: int = 2
    max_attempts: int = 2
    max_requests: int = 27
    concurrency: int = 3

    def planned_requests(self, lines: int) -> int:
        if not 0 <= lines <= self.max_lines:
            raise ValueError("invalid business line count")
        return lines * len(self.directions)


CONFIG = GridConfig()
Country = Literal["us", "ca"]
