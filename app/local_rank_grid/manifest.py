"""Private v16 input envelope. The nested report manifest keeps its original wire contract."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.core.config import settings
from app.jobs_v22.digest import canonical_json_bytes, request_digest, verified_canonical_json_bytes, verified_request_digest
from app.local_rank_grid.contracts import GridReference
from app.local_rank_grid.store import GridStore
from app.report_v22.capability import AnalysisInputManifest
from app.report_v22.models import StrictModel


logger = logging.getLogger(__name__)


class AnalysisInputManifestV16(StrictModel):
    schema_version: Literal["v22_analysis_input_v16"]
    report_manifest: AnalysisInputManifest
    discovery_id: UUID
    discovery_input_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    local_rank_grid_snapshot: GridReference
    input_checksum: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")

    @model_validator(mode="after")
    def validate_binding(self):
        if self.report_manifest.mode not in {"acquisition", "first_service"}:
            raise ValueError("grid manifest requires a discovery")
        if verified_request_digest(self.model_dump(mode="json", exclude={"input_checksum"})) != self.input_checksum:
            raise ValueError("grid manifest checksum mismatch")
        return self

    @classmethod
    def bind(cls, report_manifest: AnalysisInputManifest, discovery) -> AnalysisInputManifestV16:
        if discovery.case_id != report_manifest.case_id or discovery.local_rank_grid_snapshot is None:
            raise ValueError("unbound grid discovery")
        body = {
            "schema_version": "v22_analysis_input_v16",
            "report_manifest": report_manifest.model_dump(mode="json"),
            "discovery_id": str(discovery.discovery_id),
            "discovery_input_digest": discovery.input_digest,
            "local_rank_grid_snapshot": discovery.local_rank_grid_snapshot.model_dump(mode="json"),
        }
        body["input_checksum"] = verified_request_digest(body)
        return cls.model_validate_json(canonical_json_bytes(body))


async def _archive_actions(repository, bound, grid, comparison, receipt, public_input):
    from app.local_rank_grid.actions import build_local_grid_actions

    # Parsing saved site declarations must not block the worker event loop.
    actions = await asyncio.to_thread(
        build_local_grid_actions, grid, comparison, comparison_checksum=receipt,
        manifest=bound.report_manifest, public_input=public_input,
    )
    if actions is None:
        return
    saved = await repository.rpc.post("archive_v22_local_grid_actions", {
        "p_manifest_id": str(bound.report_manifest.id),
        "p_manifest_checksum": bound.input_checksum,
        "p_actions_canonical": canonical_json_bytes(actions).decode(),
    })
    if saved != request_digest(actions):
        raise ValueError("unbound action receipt")


async def _archive_comparison(repository, bound, grid, discovery, public_input):
    from app.local_rank_grid.comparison import comparison_for_archive

    comparison = comparison_for_archive(grid, discovery, bound.report_manifest, public_input)
    if comparison is None:
        return
    receipt = await repository.rpc.post("archive_v22_local_grid_comparison", {
        "p_manifest_id": str(bound.report_manifest.id),
        "p_manifest_checksum": bound.input_checksum,
        "p_comparison_canonical": canonical_json_bytes(comparison).decode(),
    })
    if receipt != request_digest(comparison):
        raise ValueError("unbound comparison receipt")
    # Keep the comparison committed even if the optional next write fails.
    try:
        await _archive_actions(repository, bound, grid, comparison, receipt, public_input)
    except Exception:
        logger.warning("Optional local grid actions unavailable")


async def archive_grid(*, repository, verifier, collected, manifest, deadline: datetime, now: datetime,
                       public_input=None) -> None:
    """Pin the private snapshot after the existing report input transaction has succeeded.

    No new dispatch, fee, refund or retry path. Missing/expired optional evidence
    never invalidates the committed report or changes its source checksums.
    """
    if not settings.V22_LOCAL_GRID_ENABLED or not collected.discovery.local_rank_grid_snapshot:
        return
    if (deadline - now).total_seconds() <= 10:
        return
    try:
        async with asyncio.timeout(5):
            bound = AnalysisInputManifestV16.bind(manifest, collected.discovery)
            ref = bound.local_rank_grid_snapshot
            grid = await GridStore(verifier.market_store).get(
                ref.snapshot_id, case_id=manifest.case_id, input_digest=bound.discovery_input_digest,
            )
            if grid is None or grid.reference() != ref:
                raise ValueError("unavailable grid")
            saved = await repository.rpc.post("archive_v22_local_rank_grid", {
                "p_manifest_canonical": verified_canonical_json_bytes(
                    bound.model_dump(mode="json", exclude={"input_checksum"})).decode(),
                "p_snapshot_canonical": canonical_json_bytes(
                    grid.model_dump(mode="json", exclude={"snapshot_checksum"})).decode(),
            })
            if saved != bound.input_checksum:
                raise ValueError("unbound grid receipt")
            # A separate write after both existing commits, within the original time budget.
            if public_input is not None and collected.discovery.local_rank_grid_rivals is not None:
                try:
                    await _archive_comparison(repository, bound, grid, collected.discovery, public_input)
                except Exception:
                    logger.warning("Optional local grid comparison unavailable")
    except Exception:
        logger.warning("Optional local grid archive unavailable")
