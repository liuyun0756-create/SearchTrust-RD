# Optional local rank observations (task 47)

Backend only. No customer display, competitor selection, or change to the 14z
market collector. `V22_LOCAL_GRID_ENABLED=false` is the default on API and workers.

## Contract

Send the same optional intent to allowance, discovery, and the corresponding
analysis or first-service collection. It is not derived from the market keywords.

```json
{
  "local_rank_grid": [
    {"business_line_id": "plumbing", "query": "plumber"},
    {"business_line_id": "heating", "query": "furnace repair"}
  ]
}
```

Use one or two distinct lines and distinct queries without the target city. When
disabled the field is ignored before type validation, even if malformed. The
enabled intent and `local_rank_grid_config_v1` are bound to the discovery digest.
When the request omits `local_rank_grid`, the enabled backend logs `no_business`
only. The discovery result, digest, analysis link and allowance response retain
the disabled wire bytes, with no grid header. This matters because the existing
frontend's discovery schema rejects additional properties.

The allowance endpoint preserves the core threshold; its optional
`X-Local-Rank-Grid` header reports `available` or `insufficient_quota`. The worker
rechecks remaining searches before sending any grid searches. It protects the
core allowance and reserves the 9/18 first attempts before any lookup or retries.
With exactly 9/18 available
the grid still runs; a cache miss uses the city rather than spending a point's slot.
Only a surplus (at least 10/19 available) can fund the optional lookup.

An opted-in result has either `local_rank_grid_snapshot: {snapshot_id, snapshot_checksum}`
or `local_rank_grid_skip_reason` (`missing_customer_id`,
`unsupported_country`, `insufficient_quota`, `unavailable`). Both are omitted
when disabled. Only the opaque reference passes through `AnalysisDiscoveryLink`.
No grid coordinates, raw ranks, or provider payloads are part of a report.

* Use the private preflight coordinates bound to the domain and confirmed Google
  ID, never the name or `primary_location`. On a cache miss, including an expired
  entry or a first-service request with no preflight, use at most one direct Maps
  place lookup by confirmed `place_id` or CID. Require a matching ID without any
  conflicting IDs and valid coordinates before caching the result. No retries.
  Without a usable ID, skip the grid entirely.
* For a city center, `center.fallback_reason` records the cause (e.g.
  `insufficient_quota`, `id_mismatch`, `missing_coordinates`, `timeout` or
  `outcome_unknown`) and `distance_check_eligible` is false. The center is
  checkpointed before any grid point. A paid lookup without a saved result
  remains charged on restart and is never repeated.
* `local_rank_grid_snapshot_v1` stores 1-based rows/columns, NW through SE. Each
  business has `qualified_points` and `can_conclude`. Only `ranked` carries a
  local rank. Only `not_in_top_20` represents a qualified non-hit. A failed
  or insufficient point is never a loss. Unknown coordinates stay in sequence.
* `request_count = center.lookup_attempts + sum(point.attempts)`. The center
  costs 0 or 1 of the same 27 `serpapi_rank_grid` slots, including unknown
  outcomes. One business can use at most 18 point attempts plus one lookup;
  two can use at most 27 in total (26 point attempts after a paid lookup).
  The discovery maximum remains 10 × 2 × 3 + 27 searches plus one market
  location lookup = 88 of 100 claims. No new customer charges or refunds.
* Discovery Redis retention follows the market TTL. A successful input freeze
  also archives the snapshot and private `v22_analysis_input_v16` envelope via
  `archive_v22_local_rank_grid`. This binds the original report manifest unchanged
  plus the discovery and grid checksums. The public schema registry is untouched.
  An unavailable archive does not fail the report; do not assume a durable copy
  exists if the worker logs `Optional local grid archive unavailable`.

## Offline verification

```sh
python -m pytest -q tests/test_v22_local_rank_grid.py tests/test_v22_local_rank_grid_center.py
SEARCHTRUST_SQL_WORKSPACE=/path/to/local/migration-checkout python -m pytest -q -rs tests/test_v22_preflight_branch_sql.py tests/test_p1_01_sql_preparation.py
python scripts/run_v22_backend_quality.py fast
```

The SQL tests use only in-process PGlite and the existing SQL fixture harness.
Check for **four passes, not skips**. Backend-only CI lacks the sibling frontend
migrations and PGlite. A green backend check alone is not a migration test.
The test fixture uses rounded anonymous coordinates for non-customer listings:
0 denotes Patriot; positive numbers index the coordinate array from 1. P/H are
the 13z observations from trial 46; C is the 14z control from trial 45.

## Future rollout / reversal (not performed by this change)

1. Apply `supabase/migrations/20261229010000_local_rank_grid.sql` after the
   existing migration chain (tested through `20261222110000`). The overlay
   guards the first-service RPC definitions. No cost schema change is needed.
2. Release compatible workers and API with the flag off. **Deploy a frontend
   that can read the new fields before allowing it to send `local_rank_grid`.**
   Keep sending legacy requests until the reader is live and both workers and API
   are enabled. The frontend change is separate from this backend PR.
3. Enable sending the new field. Confirm only service-role access to the private
   archive and that an opted-in case resolves the expected snapshot checksum.
4. To reverse, stop new opted-in requests, drain in-flight opted-in cases, and
   disable the flag on API and workers together. Keep the new ledger reader
   for any replay of jobs containing grid claims. Roll back application code
   once those jobs no longer need replay. If reverting SQL as well, use
   `supabase/rollbacks/20261229010000_local_rank_grid.sql`; it restores previous
   first-service guards and retains nonempty private archives with RLS.
