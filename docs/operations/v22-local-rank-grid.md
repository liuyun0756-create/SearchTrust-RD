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
The allowance endpoint preserves the core threshold; its optional
`X-Local-Rank-Grid` header reports `available` or `insufficient_quota`. The worker
rechecks remaining searches before sending any grid searches. It protects the
core allowance and schedules all first attempts before allocating retries.

A result has either `local_rank_grid_snapshot: {snapshot_id, snapshot_checksum}`
or `local_rank_grid_skip_reason` (`no_business`, `missing_customer_id`,
`unsupported_country`, `insufficient_quota`, `unavailable`). Both are omitted
when disabled. Only the opaque reference passes through `AnalysisDiscoveryLink`.
No grid coordinates, raw ranks, or provider payloads are part of a report.

* Preflight retains a private provider observation by domain and Google ID. Use
  the confirmed ID, not the name or `primary_location`. With a valid ID but no
  proven coordinates use the resolved city point and prohibit later distance checks.
* `local_rank_grid_snapshot_v1` stores 1-based rows/columns, NW through SE. Each
  business has `qualified_points` and `can_conclude`. Only `ranked` carries a
  local rank. Only `not_in_top_20` represents a qualified non-hit. A failed
  or insufficient point is never a loss. Unknown coordinates stay in sequence.
* 9/18 planned searches; 18/27 worst case. One slot per outbound HTTP attempt,
  including unknown outcomes. The discovery maximum is 10 × 2 × 3 + 27 searches
  plus one location lookup = 88 of 100 claims. No new customer charges or refunds.
* Discovery Redis retention follows the market TTL. A successful input freeze
  also archives the snapshot and private `v22_analysis_input_v16` envelope via
  `archive_v22_local_rank_grid`. This binds the original report manifest unchanged
  plus the discovery and grid checksums. The public schema registry is untouched.
  An unavailable archive does not fail the report; do not assume a durable copy
  exists if the worker logs `Optional local grid archive unavailable`.

## Offline verification

```sh
python -m pytest -q tests/test_v22_local_rank_grid.py
SEARCHTRUST_SQL_WORKSPACE=/path/to/local/migration-checkout python -m pytest -q tests/test_v22_preflight_branch_sql.py
python scripts/run_v22_backend_quality.py fast
```

The SQL test uses only in-process PGlite and the existing SQL fixture harness.
The test fixture uses rounded anonymous coordinates for non-customer listings:
0 denotes Patriot; positive numbers index the coordinate array from 1. P/H are
the 13z observations from trial 46; C is the 14z control from trial 45.

## Future rollout / reversal (not performed by this change)

1. Apply `supabase/migrations/20261229010000_local_rank_grid.sql` after the
   existing migration chain (tested through `20261222110000`). The overlay
   guards the first-service RPC definitions. No cost schema change is needed.
2. Release compatible workers and API with the flag off. Enable both before
   sending opted-in requests. Confirm only service-role access to the private
   archive and that an opted-in case resolves the expected snapshot checksum.
3. To reverse, stop new opted-in requests, drain in-flight opted-in cases, and
   disable the flag on API and workers together. Keep the new ledger reader
   for any replay of jobs containing grid claims. Roll back application code
   once those jobs no longer need replay. If reverting SQL as well, use
   `supabase/rollbacks/20261229010000_local_rank_grid.sql`; it restores previous
   first-service guards and retains nonempty private archives with RLS.
