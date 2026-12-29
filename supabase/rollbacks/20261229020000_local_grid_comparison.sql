-- Revert new writes to v1 without deleting previously archived evidence.
begin;
do $patch$
declare
  definition text;
  original text := $both$coalesce(grid->>'schema_version','') not in ('local_rank_grid_snapshot_v1','local_rank_grid_snapshot_v2')$both$;
  replacement text := $v1$grid->>'schema_version' is distinct from 'local_rank_grid_snapshot_v1'$v1$;
begin
  select pg_get_functiondef(oid) into definition from pg_proc
    where oid='public.archive_v22_local_rank_grid(text,text)'::regprocedure
      and md5(prosrc)='ed4bd9e2693635baa853c72ecaaad7f6';
  if definition is null or strpos(definition,original)=0 then
    raise exception 'LOCAL_GRID_ARCHIVE_BASE_MISMATCH';
  end if;
  execute replace(definition,original,replacement);
end;
$patch$;
drop function public.archive_v22_local_grid_comparison(uuid,text,text);
alter table public.local_rank_grid_snapshots
  drop constraint local_rank_grid_snapshots_payload_check,
  add constraint local_rank_grid_snapshots_payload_check
    check(payload->>'schema_version'='local_rank_grid_snapshot_v1') not valid;
do $retain$
begin
  if not exists(select 1 from public.local_rank_grid_snapshots
                where payload->>'schema_version'='local_rank_grid_snapshot_v2') then
    alter table public.local_rank_grid_snapshots validate constraint local_rank_grid_snapshots_payload_check;
  end if;
  if not exists(select 1 from public.local_grid_comparisons) then
    drop table public.local_grid_comparisons;
  end if;
end;
$retain$;
commit;
