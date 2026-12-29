# Optional local rank observations and rival selection (tasks 47–48)

Only the discovery panel uses these observations. No new report fields or changes
to the 14z market collector. `V22_LOCAL_GRID_ENABLED=false` is the default on API
and workers. The paired web application separately requires server-side opt-in
and a matching account in `LOCAL_GRID_ACCOUNT_IDS`.

## Contract

Send the same optional intent to allowance, discovery, and the corresponding
analysis or first-service collection. It is not derived from the market keywords.

```json
{
  "local_rank_grid": [
    {"business_line_id": "plumbing", "query": "plumber"},
    {"business_line_id": "hvac", "query": "furnace repair"}
  ]
}
```

Use one or two distinct lines and distinct queries without the target city. When
disabled the field is ignored before type validation, even if malformed. The
enabled intent and `local_rank_grid_config_v1` are bound to the discovery digest.
When the request omits `local_rank_grid`, the enabled backend logs `no_business`
only. The discovery result, digest, analysis link and allowance response retain
the disabled wire bytes, with no grid header. This keeps legacy readers compatible.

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

## Discovery panel (task 48)

* Collect before ranking. A skipped or entirely failed grid leaves the old
  ranking in place. Otherwise `local_rank_grid_rivals` is an optional public
  projection versioned `local_rank_grid_selection_v1`. It contains coverage
  totals, main/closer facts or absence reasons, and ordered candidate IDs with
  source `grid` or `panel_order`. A business with fewer than six good points
  cannot nominate a rival.
* Compare eligible local branches within each edition-1 line, never across
  categories. Sort by points ahead (minimum three), firsts, top threes, lower
  mean local rank on those points, closer review count, then numeric CID.
  Missing review counts cannot qualify for the closer slot. Take the customer's
  latest non-null count from a qualified grid point with matching Google IDs,
  then from a matching Maps/local 14z observation, never from a name or domain.
* A closer target is a different branch with at most 1.5 times the customer's
  reviews. Keep main rivals before closer targets, deduplicate by CID and usable
  host, then fill vacancies from the existing 14z panel. Up to three defaults
  and three alternates are offered; only one to three explicitly confirmed
  businesses proceed. An unselected or website-less rival has a null business
  summary ID. An eligible alternate has its selectable ID in the panel.
* The v2 candidate digest covers the projection, ordered candidates, input,
  market checksum, grid reference and readiness. Recheck the saved result and
  exact confirmed identity before collection. Only a digest-bound grid choice
  can use its CID for a place detail lookup without a 14z listing. Reuse the
  normal per-analysis attempt budget and checkpoint; a conflicting returned
  ID or website stops that profile and its reviews. No synthetic 14z records.

## Offline verification

```sh
python -m pytest -q tests/test_v22_local_rank_grid.py tests/test_v22_local_rank_grid_center.py tests/test_v22_grid_rivals.py
SEARCHTRUST_SQL_WORKSPACE=/path/to/local/migration-checkout python -m pytest -q -rs tests/test_v22_preflight_branch_sql.py tests/test_p1_01_sql_preparation.py tests/test_v22_grid_rivals_sql.py
python scripts/run_v22_backend_quality.py fast
```

The SQL tests use only in-process PGlite and the existing SQL fixture harness.
Check for **six passes, not skips**: the two new flows exercise acquisition and
first-service SQL from reservation through analysis hand-off, alongside four
earlier migration tests. Backend-only CI lacks the sibling frontend
migrations and PGlite. A green backend check alone is not a migration test.
The test fixture uses rounded anonymous coordinates for non-customer listings:
0 denotes Patriot; positive numbers index the coordinate array from 1. P/H are
the 13z observations from trial 46; C is the 14z control from trial 45.
The separate `patriot-rivals.json` contains the minimized P/H and A/D positional
fixtures. Its numeric aliases preserve CID order, not the original Google IDs.

## Future rollout / reversal (not performed by this change)

1. Apply `supabase/migrations/20261229010000_local_rank_grid.sql` after the
   existing migration chain (tested through `20261222110000`). The overlay
   guards the first-service RPC definitions. Task 48 adds no further migration
   or cost schema change.
2. Release compatible workers and API with the flag off. **Deploy a frontend
   that can read the new fields before allowing it to send `local_rank_grid`.**
   Keep sending legacy requests until the reader is live and both workers and API
   are enabled. The frontend change is separate from this backend PR.
3. Enable the frontend flag only for listed accounts. Confirm only service-role access to the private
   archive and that an opted-in case resolves the expected snapshot checksum.
4. To reverse, stop new opted-in requests, drain in-flight opted-in cases, and
   disable the flag on API and workers together. Keep the new ledger reader
   for any replay of jobs containing grid claims. Roll back application code
   once those jobs no longer need replay. If reverting SQL as well, use
   `supabase/rollbacks/20261229010000_local_rank_grid.sql`; it restores previous
   first-service guards and retains nonempty private archives with RLS.
