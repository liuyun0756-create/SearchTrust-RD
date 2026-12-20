"""Optional public-source transport for acquisition and first service. Never change a logical snapshot or report digest.

The trusted worker verifies private, immutable objects before attesting the
smaller SQL projection. A reader checks BOTH the projection and the original
source before handing the request back to validate_generation_input.
"""

import asyncio
import gzip
import hashlib
import hmac
import json
import re
import zlib
from copy import deepcopy
from uuid import UUID

import httpx

from app.jobs_v22.digest import canonical_json_bytes, verified_request_digest
from app.jobs_v22.errors import TransientJobError

BUCKET = "searchtrust-freeze-v1"
MAX_BYTES = 20_000_000
MAX_COMPRESSED = MAX_BYTES + 65536
MARKER = "$st_html_v1"
KINDS = frozenset({"site", "competitor", "rendered"})


def unavailable():
    return TransientJobError(
        "V22_FREEZE_ARCHIVE_UNAVAILABLE", "Saved report content could not be verified. Please retry."
    )


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def project(value):
    """Keep SQL-visible evidence and the original byte length for eligibility."""
    if isinstance(value, list):
        return [project(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for k, v in value.items():
        if k == "html" and isinstance(v, dict) and MARKER in v:
            raise ValueError("Reserved archive marker")
        if k == "html" and isinstance(v, str):
            data = v.encode()
            if len(data) >= 4096:
                result[k] = {MARKER: digest(data), "bytes": len(data)}
                continue
        result[k] = project(v)
    return result


def archived(value):
    if isinstance(value, list):
        return any(archived(v) for v in value)
    if isinstance(value, dict):
        html = value.get("html")
        return (isinstance(html, dict) and MARKER in html) or any(archived(v) for v in value.values())
    return False


def object_key(manifest, ref):
    # No URLs or paths supplied by the stored content. Reassessments can only
    # reuse the exact same snapshot under the same owner and case.
    sha = ref["payload_checksum"]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", sha) or ref["source_kind"] not in KINDS:
        raise ValueError("Invalid source reference")
    return (
        f"v1/{UUID(manifest['user_id'])}/{UUID(manifest['case_id'])}/"
        f"{UUID(ref['snapshot_id'])}/{ref['source_kind']}/{sha[7:]}.gz"
    )


def decompress(data, limit):
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = decoder.decompress(data, limit + 1)
    if len(out) > limit or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
        raise unavailable()
    return out


class PrivateSources:
    """Never upsert. Even on a conflict, verify the existing bytes by reading."""

    def __init__(self, rpc):
        self.client = rpc.client
        self.base = rpc.url + "/storage/v1/object"
        self.headers = {
            "apikey": rpc.key,
            "authorization": "Bearer " + rpc.key,
            "accept-encoding": "identity",
        }

    async def read(self, key, limit, *, allow_missing=False):
        try:
            async with asyncio.timeout(30):
                async with self.client.stream(
                    "GET",
                    f"{self.base}/authenticated/{BUCKET}/{key}",
                    headers=self.headers,
                    follow_redirects=False,
                    timeout=30,
                ) as response:
                    if allow_missing and response.status_code in (400, 404):
                        # Only a non-overwriting upload may follow a miss.
                        return None
                    if (
                        response.status_code != 200
                        or response.headers.get("content-encoding", "identity") != "identity"
                    ):
                        raise unavailable()
                    buf = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(buf) + len(chunk) > MAX_COMPRESSED:
                            raise unavailable()
                        buf.extend(chunk)
            return await asyncio.to_thread(decompress, buf, limit)
        except (TimeoutError, httpx.HTTPError, zlib.error):
            raise unavailable() from None

    async def put(self, key, raw):
        if not 0 < len(raw) <= MAX_BYTES:
            raise unavailable()
        # A duplicate large POST may stall if Storage replies before consuming
        # the body. Recover interrupted uploads by verifying the existing bytes.
        previous = await self.read(key, len(raw), allow_missing=True)
        if previous is not None:
            if previous != raw:
                raise unavailable()
            return
        data = await asyncio.to_thread(gzip.compress, raw, compresslevel=6, mtime=0)
        try:
            async with asyncio.timeout(30):
                async with self.client.stream(
                    "POST",
                    f"{self.base}/{BUCKET}/{key}",
                    content=data,
                    headers={**self.headers, "content-type": "application/octet-stream", "x-upsert": "false"},
                    follow_redirects=False,
                    timeout=30,
                ) as response:
                    # Some storage versions return 400 for an existing object.
                    if response.status_code not in (200, 201, 400, 409):
                        raise unavailable()
        except (TimeoutError, httpx.HTTPError):
            # Lost acknowledgement or a racing insert: only a byte-for-byte
            # readback can authorize the database write.
            pass
        if await self.read(key, len(raw)) != raw:
            raise unavailable()


def sign(secret, manifest, kind, original, compact):
    if not re.fullmatch("[0-9a-f]{64}", secret):
        raise unavailable()
    fields = [
        "st1",
        manifest["user_id"],
        manifest["case_id"],
        manifest["job_id"],
        manifest["id"],
        manifest["input_checksum"],
        kind,
        original,
        compact,
    ]
    return hmac.digest(bytes.fromhex(secret), "|".join(fields).encode(), "sha256").hex()


def receipt(secret, manifest, request):
    return sign(
        secret,
        manifest,
        "generation",
        manifest["generation_input_checksum"],
        verified_request_digest(request),
    )


MODES = ("acquisition", "first_service")


def public_sources(request, mode):
    """Never traverse first-party metrics or treat their text as archive keys."""
    public = request if mode == "acquisition" else request["public_input"]
    return public["evidence_input"]["sources"]


async def pack(body, storage, secret):
    """Return a new RPC body. Recipe + one encoding per source, not two.

    Both orjson (legacy sources) and the verified JSON encoder (generation)
    have to be retained. Signing a digest supplied by a caller is forbidden.
    """
    m = body["p_manifest"]
    original = body["p_generation_canonical"].encode()
    if (
        m["mode"] not in MODES
        or len(original) > MAX_BYTES
        or digest(original) != m["generation_input_checksum"]
    ):
        raise unavailable()
    request = json.loads(original)
    refs = {v["source_kind"]: v for v in m["snapshots"]}
    sources = dict(body["p_public_source_canonicals"])
    if m["mode"] == "first_service":
        # Neither caller-supplied private data nor a payload hidden in the
        # recipe may cross the compact transport boundary.
        parts = body["p_recipe"]["request"]["first_party_input"]["snapshots"]
        if (
            set(sources) != {"site", "serp", "competitor", "public_gbp"}
            or len(parts) != 2
            or {part["source_type"] for part in parts} != {"gsc", "ga4"}
            or any("normalized_payload" in part or "raw_payload" in part for part in parts)
        ):
            raise unavailable()
    signatures = {}
    pending = []
    for source in public_sources(request, m["mode"]):
        kind = source["kind"]
        ref = refs[kind]
        raw = sources[kind].encode()
        if (
            source["binding"]["case_id"] != m["case_id"]
            or source["binding"]["payload_checksum"] != ref["payload_checksum"]
            or digest(raw) != ref["payload_checksum"]
            or json.loads(raw) != source["payload"]
            or str(source["binding"]["snapshot_id"]) != ref["snapshot_id"]
        ):
            raise unavailable()
        if kind not in KINDS:
            continue
        small = project(source["payload"])
        if not archived(small):
            continue
        key = object_key(m, ref)
        canonical = canonical_json_bytes(small)
        signatures[kind] = sign(secret, m, kind, digest(raw), digest(canonical))
        pending.append((key, raw))
        source["payload"] = small
        sources[kind] = canonical.decode()
    if not pending:
        return body
    for key, raw in pending:
        await storage.put(key, raw)
    signatures["generation"] = receipt(secret, m, request)
    compact = {k: v for k, v in body.items() if k != "p_generation_canonical"}
    compact.update(p_public_source_canonicals=sources, p_archive=signatures)
    return compact


async def restore(request, manifest, storage):
    """Read only bound references. Never return partially restored evidence."""
    if not isinstance(request, dict) or manifest.get("mode") not in MODES:
        return request
    try:
        if not archived(public_sources(request, manifest["mode"])):
            return request
        refs = {v["source_kind"]: v for v in manifest["snapshots"]}
        result = deepcopy(request)
        available = MAX_BYTES
        seen = set()
        for source in public_sources(result, manifest["mode"]):
            if not archived(source["payload"]):
                continue
            kind = source["kind"]
            ref = refs[kind]
            if (
                kind in seen
                or source["binding"]["snapshot_id"] != ref["snapshot_id"]
                or source["binding"]["case_id"] != manifest["case_id"]
                or source["binding"]["payload_checksum"] != ref["payload_checksum"]
            ):
                raise unavailable()
            seen.add(kind)
            raw = await storage.read(object_key(manifest, ref), available)
            available -= len(raw)
            if available < 0 or digest(raw) != ref["payload_checksum"]:
                raise unavailable()
            original = json.loads(raw)
            if project(original) != source["payload"]:
                raise unavailable()
            source["payload"] = original
        if not seen or verified_request_digest(result) != manifest["generation_input_checksum"]:
            raise unavailable()
        return result
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        raise unavailable() from None
