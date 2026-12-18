"""Checkpointed, fail-closed collection of the customer's confirmed public GBP."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import Any, Literal, Protocol
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx
from pydantic import Field, ValidationError, model_validator

from app.api.v2.models import AnalyzeRequest
from app.core.config import Settings
from app.integrations.serpapi import (
    SerpApiHttpError,
    SerpApiInvalidResponse,
    SerpApiKeysUnavailable,
    SerpApiKeyState,
    SerpApiTransportError,
    configured_serpapi_keys,
    execute_serpapi_get,
)
from app.jobs_v22.checkpoints import JobCheckpoints
from app.jobs_v22.cost_ledger import CostLedgerError, JobCostLedger
from app.jobs_v22.collection_json import normalize_collection_json
from app.jobs_v22.digest import canonical_json_bytes, request_digest
from app.jobs_v22.errors import DeterministicJobError, TransientJobError
from app.report_common.google_business import data_cid, extract_data_id, extract_google_place_id
from app.report_v22.models import StrictModel
from app.report_v22.public_gbp_models import (
    CustomerPublicGbpReference,
    CustomerPublicGbpSnapshot,
    CustomerPublicGbpSnapshotInputV2,
    CustomerPublicGbpSnapshotValue,
    PublicGbpEntityKey,
)
from app.report_v22.public_gbp_errors import PublicGbpError
from app.report_v22.public_gbp_details import DETAIL_KEYS, detail_fields
from app.report_v22.public_gbp_snapshot import build_customer_public_gbp_snapshot
from app.security_v22.urls import validate_gbp_url


LEGACY_STAGE_VERSION = "v22_customer_public_gbp_collection_v1"
STAGE_VERSION = "v22_customer_public_gbp_collection_v2"
CHECKPOINT_VERSION = "customer_public_gbp_checkpoint_v2"
MAX_PROVIDER_ATTEMPTS = 3


class CustomerPublicGbpProvider(Protocol):
    async def request(self, params: dict[str, str], *, before_attempt, after_attempt) -> "CustomerPublicGbpProviderResponse": ...


@dataclass(frozen=True)
class CustomerPublicGbpProviderResponse:
    payload: dict[str, Any]
    response_checksum: str


class _BoundedRawClient:
    def __init__(self, client: httpx.AsyncClient, maximum: int) -> None:
        self.client = client
        self.maximum = maximum

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        headers = dict(kwargs.pop("headers", {}))
        headers["Accept-Encoding"] = "identity"
        async with self.client.stream("GET", url, headers=headers, **kwargs) as response:
            encoding = response.headers.get("content-encoding", "").strip().casefold()
            if encoding not in {"", "identity"}:
                raise ValueError("compressed provider responses are not accepted")
            body = bytearray()
            if response.is_stream_consumed:
                body.extend(response.content)
            else:
                async for chunk in response.aiter_raw():
                    body.extend(chunk)
                    if len(body) > self.maximum:
                        raise ValueError("provider response exceeded its safe byte limit")
            if len(body) > self.maximum:
                raise ValueError("provider response exceeded its safe byte limit")
            return httpx.Response(response.status_code, headers=response.headers,
                content=bytes(body), request=response.request)


class SerpApiCustomerPublicGbpProvider:
    """One bounded SerpAPI lookup with the existing three-key rotation."""

    def __init__(self, *, keys: list[str], base_url: str, connect_timeout: float,
                 read_timeout: float, total_timeout: float, max_response_bytes: int,
                 client_factory: Callable[[], httpx.AsyncClient] | None = None) -> None:
        self.keys = configured_serpapi_keys(*keys)[:MAX_PROVIDER_ATTEMPTS]
        self.base_url = base_url
        self.total_timeout = total_timeout
        self.max_response_bytes = max_response_bytes
        self.state = SerpApiKeyState()
        self.timeout = httpx.Timeout(connect=connect_timeout, read=read_timeout,
            write=read_timeout, pool=connect_timeout)
        self.client_factory = client_factory

    async def request(self, params: dict[str, str], *, before_attempt, after_attempt) -> CustomerPublicGbpProviderResponse:
        client = self.client_factory() if self.client_factory else httpx.AsyncClient(
            timeout=self.timeout, follow_redirects=False, trust_env=False)
        should_close = self.client_factory is None
        try:
            response = await asyncio.wait_for(execute_serpapi_get(
                _BoundedRawClient(client, self.max_response_bytes), params,
                keys=self.keys, base_url=self.base_url, state=self.state,
                before_attempt=before_attempt, after_attempt=after_attempt,
            ), timeout=self.total_timeout)
            if response.raw_response_checksum is None:
                raise SerpApiInvalidResponse("SerpAPI response provenance is unavailable.")
            return CustomerPublicGbpProviderResponse(
                payload=response.payload,
                response_checksum=response.raw_response_checksum,
            )
        finally:
            if should_close:
                await client.aclose()


class CustomerPublicGbpCollection(StrictModel):
    schema_version: Literal["customer_public_gbp_checkpoint_v1", "customer_public_gbp_checkpoint_v2"] = "customer_public_gbp_checkpoint_v1"
    reference: CustomerPublicGbpReference
    snapshot: CustomerPublicGbpSnapshotValue

    @model_validator(mode="after")
    def validate_version(self):
        if self.schema_version.rsplit("_", 1)[-1] != self.snapshot.schema_version.rsplit("_", 1)[-1]:
            raise ValueError("checkpoint and snapshot versions differ")
        return self


class _CustomerPublicGbpCheckpoint(StrictModel):
    schema_version: Literal["customer_public_gbp_checkpoint_v1", "customer_public_gbp_checkpoint_v2"] = CHECKPOINT_VERSION
    stage_version: Literal["v22_customer_public_gbp_collection_v1", "v22_customer_public_gbp_collection_v2"] = STAGE_VERSION
    job_id: UUID
    input_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    result_checksum: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    result: CustomerPublicGbpCollection

    @model_validator(mode="after")
    def validate_version(self):
        if (self.schema_version != self.result.schema_version
                or self.stage_version.rsplit("_", 1)[-1] != self.schema_version.rsplit("_", 1)[-1]):
            raise ValueError("checkpoint envelope versions differ")
        return self


def _reference(request: AnalyzeRequest, confirmed_at: datetime) -> CustomerPublicGbpReference:
    raw_url = request.business_identity.public_gbp_url
    if raw_url is None:
        raise DeterministicJobError("V22_CUSTOMER_PUBLIC_GBP_REQUIRED",
            "A confirmed Google Business Profile is required for this report.")
    try:
        url = validate_gbp_url(str(raw_url))
    except (TypeError, ValueError):
        raise DeterministicJobError("V22_CUSTOMER_PUBLIC_GBP_IDENTITY_INVALID",
            "The confirmed Google Business Profile identity is invalid.") from None
    keys: list[PublicGbpEntityKey] = []
    place_id = extract_google_place_id(url)
    raw_data_id = extract_data_id(url)
    query = parse_qs(urlsplit(url).query)
    cid = (query.get("cid") or [None])[0] or data_cid(raw_data_id)
    if place_id:
        keys.append(PublicGbpEntityKey(kind="place_id", value=place_id))
    if raw_data_id:
        keys.append(PublicGbpEntityKey(kind="data_id", value=raw_data_id))
    if cid:
        keys.append(PublicGbpEntityKey(kind="cid", value=str(cid)))
    if not keys:
        raise DeterministicJobError("V22_CUSTOMER_PUBLIC_GBP_IDENTITY_INVALID",
            "The confirmed Google Business Profile needs a traceable place identity.")
    return CustomerPublicGbpReference(case_id=request.case_id,
        site_url=request.business_identity.site_url, public_gbp_url=url,
        entity_keys=keys, confirmation_source="user", confirmed_at=confirmed_at)


def _params(reference: CustomerPublicGbpReference) -> dict[str, str]:
    values = {item.kind: item.value for item in reference.entity_keys}
    params = {"engine": "google_maps", "type": "place", "hl": "en"}
    if values.get("place_id"):
        params["place_id"] = values["place_id"]
    elif values.get("data_id"):
        params["data"] = values["data_id"]
    else:
        params["data_cid"] = values["cid"]
    return params


def _text(value: Any, maximum: int) -> str | None:
    """Validate provider observation text without rewriting it."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise DeterministicJobError("V22_CUSTOMER_PUBLIC_GBP_IDENTITY_INVALID",
            "The public Google Business Profile response could not be verified.")
    return value


def _opaque_id(value: Any, maximum: int = 480) -> str | None:
    """Accept provider identity bytes exactly; never normalize opaque IDs."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or value != value.strip() or len(value) > maximum:
        raise DeterministicJobError("V22_CUSTOMER_PUBLIC_GBP_IDENTITY_INVALID",
            "The public Google Business Profile response could not be verified.")
    return value


def _sanitize(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    raw = payload.get("place_results")
    if not isinstance(raw, dict):
        return {}
    clean: dict[str, Any] = {}
    for key, limit in (("title", 240), ("name", 240), ("website", 2083),
                       ("address", 500), ("phone", 120), ("place_url", 2083),
                       ("link", 2083)):
        value = _text(raw.get(key), limit)
        if value is not None:
            clean[key] = value
    for key in ("place_id", "data_id", "cid"):
        value = _opaque_id(raw.get(key))
        if value is not None:
            clean[key] = value
    areas = raw.get("service_area") or raw.get("service_areas")
    if isinstance(areas, list):
        clean["service_areas"] = [value for item in areas[:50]
            if (value := _text(item, 240)) is not None]
    for key in ("service_area_business", "pure_service_area_business"):
        if isinstance(raw.get(key), bool):
            clean["service_area_business"] = raw[key]
            break
    # Keep presence, emptiness and invalid shapes distinct for the V2 decoder.
    # Review details and photo galleries remain outside the whitelist.
    for key in DETAIL_KEYS:
        if key in raw:
            clean[key] = raw[key]
    return {"place_results": clean} if clean else {}


def _field(raw: dict[str, Any], key: str, *, empty: Any = None) -> dict[str, Any]:
    if key not in raw:
        return {"state": "not_returned", "value": empty}
    value = raw[key]
    if value is None or value == "" or value == []:
        return {"state": "returned_empty", "value": empty}
    return {"state": "observed", "value": value}


def _snapshot(*, job_id: UUID | None = None, reference: CustomerPublicGbpReference, payload: dict[str, Any],
              started_at: datetime, completed_at: datetime,
              request_record_id: str, response_checksum: str) -> CustomerPublicGbpSnapshot:
    raw = payload.get("place_results")
    if not isinstance(raw, dict) or not (_text(raw.get("title") or raw.get("name"), 240)):
        raise DeterministicJobError("V22_CUSTOMER_PUBLIC_GBP_IDENTITY_INVALID",
            "The public Google Business Profile response could not be verified.")
    observed: list[PublicGbpEntityKey] = []
    place_id = _opaque_id(raw.get("place_id"))
    data_id = _opaque_id(raw.get("data_id"))
    cid = _opaque_id(raw.get("cid")) or data_cid(data_id)
    if place_id:
        observed.append(PublicGbpEntityKey(kind="place_id", value=place_id))
    if data_id:
        observed.append(PublicGbpEntityKey(kind="data_id", value=data_id))
    if cid:
        observed.append(PublicGbpEntityKey(kind="cid", value=cid))
    fields = {
        "business_name": _field({"business_name": raw.get("title") or raw.get("name")}, "business_name"),
        "website_url": _field(raw, "website"),
        "address": _field(raw, "address"),
        "phone": _field(raw, "phone"),
        "service_areas": _field(raw, "service_areas", empty=[]),
        "service_area_business": _field(raw, "service_area_business"),
    }
    fields.update(detail_fields(raw))
    observed_url = raw.get("place_url")
    if observed_url is None:
        observed_url = raw.get("link")
    if observed_url is not None:
        if not isinstance(observed_url, str) or not observed_url.strip():
            raise DeterministicJobError("V22_CUSTOMER_PUBLIC_GBP_IDENTITY_INVALID",
                "The public Google Business Profile response could not be verified.")
        try:
            validate_gbp_url(observed_url)
        except (TypeError, ValueError):
            raise DeterministicJobError("V22_CUSTOMER_PUBLIC_GBP_IDENTITY_INVALID",
                "The public Google Business Profile response could not be verified.") from None
    try:
        result = build_customer_public_gbp_snapshot(CustomerPublicGbpSnapshotInputV2(
            reference=reference,
            request_target={"public_gbp_url": reference.public_gbp_url,
                "entity_keys": reference.entity_keys},
            started_at=started_at, completed_at=completed_at,
            expires_at=completed_at + timedelta(days=30), provider="serpapi_public",
            request_record_id=request_record_id, response_checksum=response_checksum,
            collection_status="succeeded", failure_code=None,
            record={"observed_entity_keys": observed,
                "observed_public_gbp_url": observed_url, "fields": fields},
        ), extended_fields=True)
    except (PublicGbpError, ValidationError, TypeError, ValueError):
        raise DeterministicJobError("V22_CUSTOMER_PUBLIC_GBP_IDENTITY_INVALID",
            "The public Google Business Profile response could not be verified.") from None
    if result.health_status != "healthy" or result.identity_match_status != "matched":
        # Reasons are a closed enum. Never log profile contents, URLs or identifiers.
        import logging
        logging.getLogger(__name__).warning(
            "public_gbp_validation_failed job_id_suffix=%s status=%s reasons=%s",
            str(job_id)[-8:] if job_id else "-",
            result.identity_match_status, ",".join(result.identity_reasons))
        raise DeterministicJobError("V22_CUSTOMER_PUBLIC_GBP_IDENTITY_INVALID",
            "The public Google Business Profile did not match the confirmed business.")
    return result


class CheckpointedCustomerPublicGbpStage:
    def __init__(self, provider: CustomerPublicGbpProvider, *, clock=None) -> None:
        self.provider = provider
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    async def collect(self, *, job_id: UUID, request: AnalyzeRequest, submitted_at: datetime,
                      checkpoints: JobCheckpoints,
                      cost_ledger: JobCostLedger | None = None) -> CustomerPublicGbpCollection:
        reference = _reference(request, submitted_at)
        params = _params(reference)
        input_digest = request_digest(reference)
        key = f"{STAGE_VERSION}:result:{input_digest[7:]}"
        saved = await checkpoints.get(job_id, key)
        saved_stage = STAGE_VERSION
        if saved is None:
            saved_stage = LEGACY_STAGE_VERSION
            saved = await checkpoints.get(job_id, f"{LEGACY_STAGE_VERSION}:result:{input_digest[7:]}")
        if saved is not None:
            try:
                envelope = _CustomerPublicGbpCheckpoint.model_validate_json(canonical_json_bytes(saved))
                checked = envelope.result
                if (envelope.stage_version != saved_stage
                        or envelope.job_id != job_id or envelope.input_digest != input_digest
                        or envelope.result_checksum != request_digest(checked)
                        or checked.reference != reference
                        or checked.snapshot.subject_reference_checksum != input_digest
                        or checked.snapshot.health_status != "healthy"
                        or checked.snapshot.identity_match_status != "matched"):
                    raise ValueError
            except (TypeError, ValueError, ValidationError):
                raise DeterministicJobError("V22_CUSTOMER_PUBLIC_GBP_CHECKPOINT_INVALID",
                    "The saved public GBP checkpoint could not be validated.") from None
            if cost_ledger is not None:
                await cost_ledger.record_checkpoint_hit()
            return checked

        started_at = self.clock()
        active: dict[tuple[int, str], tuple[UUID, float]] = {}

        async def before_attempt(slot: int, fingerprint: str) -> None:
            if cost_ledger is not None:
                claim = await cost_ledger.claim("serpapi_customer_public_gbp")
                active[(slot, fingerprint)] = (claim.claim_id, monotonic())

        async def after_attempt(slot: int, fingerprint: str, failure: str | None) -> None:
            item = active.pop((slot, fingerprint), None)
            if cost_ledger is not None and item is not None:
                claim_id, began = item
                await cost_ledger.complete(claim_id, outcome="success" if failure is None else "failure",
                    duration_ms=max(int((monotonic() - began) * 1000), 0))

        async def fail_active_claims() -> None:
            if cost_ledger is None:
                return
            for (slot, fingerprint), (claim_id, began) in list(active.items()):
                active.pop((slot, fingerprint), None)
                await cost_ledger.complete(claim_id, outcome="failure",
                    duration_ms=max(int((monotonic() - began) * 1000), 0))

        try:
            try:
                provider_response = await self.provider.request(params, before_attempt=before_attempt,
                    after_attempt=after_attempt)
            except BaseException:
                await fail_active_claims()
                raise
            if type(provider_response) is not CustomerPublicGbpProviderResponse:
                raise DeterministicJobError("V22_CUSTOMER_PUBLIC_GBP_IDENTITY_INVALID",
                    "The public Google Business Profile response could not be verified.")
            payload = _sanitize(normalize_collection_json(provider_response.payload, source="public_gbp", job_id=job_id))
            completed_at = self.clock()
            collection = CustomerPublicGbpCollection(schema_version=CHECKPOINT_VERSION, reference=reference,
                snapshot=_snapshot(job_id=job_id, reference=reference, payload=payload,
                    started_at=started_at, completed_at=completed_at,
                    request_record_id=f"req_{request_digest(params)[7:31]}",
                    response_checksum=provider_response.response_checksum))
        except asyncio.CancelledError:
            raise
        except CostLedgerError:
            raise
        except DeterministicJobError:
            raise
        except SerpApiHttpError as exc:
            error = (TransientJobError if exc.status_code >= 500 else DeterministicJobError)(
                "V22_CUSTOMER_PUBLIC_GBP_UNAVAILABLE" if exc.status_code >= 500
                else "V22_CUSTOMER_PUBLIC_GBP_REJECTED",
                "The public GBP provider is temporarily unavailable."
                if exc.status_code >= 500 else "The public GBP provider rejected the safe lookup.")
            raise error from None
        except SerpApiKeysUnavailable:
            raise DeterministicJobError(
                "V22_SERP_PROVIDER_KEYS_UNAVAILABLE",
                "Business profile data could not be collected because all search credentials were unavailable.",
            ) from None
        except (TimeoutError, SerpApiTransportError,
                SerpApiInvalidResponse, httpx.TimeoutException, httpx.NetworkError,
                ValueError, TypeError):
            raise TransientJobError("V22_CUSTOMER_PUBLIC_GBP_UNAVAILABLE",
                "Public Google Business Profile data is temporarily unavailable.") from None

        saved_value = _CustomerPublicGbpCheckpoint(
            job_id=job_id,
            input_digest=input_digest,
            result_checksum=request_digest(collection),
            result=collection,
        ).model_dump(mode="json")
        await checkpoints.save(job_id, key, saved_value)
        persisted = await checkpoints.get(job_id, key)
        try:
            envelope = _CustomerPublicGbpCheckpoint.model_validate_json(
                canonical_json_bytes(persisted or saved_value))
            if (envelope.job_id != job_id or envelope.input_digest != input_digest
                    or envelope.result_checksum != request_digest(envelope.result)):
                raise ValueError
            return envelope.result
        except (TypeError, ValueError, ValidationError):
            raise DeterministicJobError("V22_CUSTOMER_PUBLIC_GBP_CHECKPOINT_INVALID",
                "The saved public GBP checkpoint could not be validated.") from None


def build_customer_public_gbp_stage(settings: Settings) -> CheckpointedCustomerPublicGbpStage:
    return CheckpointedCustomerPublicGbpStage(SerpApiCustomerPublicGbpProvider(
        keys=[settings.SERPAPI_KEY, settings.SERPAPI_KEY_SECONDARY, settings.SERPAPI_KEY_TERTIARY],
        base_url=settings.SERPAPI_BASE_URL,
        connect_timeout=settings.V22_COMPETITOR_CONNECT_TIMEOUT_SECONDS,
        read_timeout=settings.V22_COMPETITOR_READ_TIMEOUT_SECONDS,
        total_timeout=settings.V22_COMPETITOR_TOTAL_TIMEOUT_SECONDS,
        max_response_bytes=settings.V22_COMPETITOR_MAX_RESPONSE_BYTES,
    ))
