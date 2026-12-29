-- Disable grid intake and drain opted-in jobs before rollback.
begin;
do $patch$
declare
  item record;
  source text;
begin
  for item in select * from (values
    ('public.reserve_v22_first_service_discovery_base(uuid,uuid,uuid,uuid,text,jsonb,uuid,uuid)',
     '78c7fdf163079811c36f72a2a31cdcb1',
     $old$'search_device','supplemental_website_urls'))$old$,
     $new$'search_device','supplemental_website_urls','local_rank_grid'))$new$),
    ('public.begin_v22_first_service_collection(uuid,uuid,uuid,text,uuid,text)',
     '4c828b4a09b8faa1bf5df3ec20f5149f',
     $old$'queries','competitors','generation_limits']$old$,
     $new$'queries','competitors','generation_limits','local_rank_grid']$new$),
    ('public.guard_v22_first_service_collection_discovery()',
     'c2b8cd4d379bdce1475e46dbd204e9a8',
     $old$'market_snapshot_checksum',d.result->'market_snapshot_checksum') then$old$,
     $new$'market_snapshot_checksum',d.result->'market_snapshot_checksum')
      || (case when d.result ? 'local_rank_grid_snapshot'
              then jsonb_build_object('local_rank_grid_snapshot',d.result->'local_rank_grid_snapshot')
              else '{}'::jsonb end)
    or ((d.result ? 'local_rank_grid_snapshot' or d.result ? 'local_rank_grid_skip_reason')
        and r->'local_rank_grid' is distinct from d.request->'local_rank_grid') then$new$)
  ) as patch(signature, expected, replacement, original)
  loop
    select pg_get_functiondef(oid) into source from pg_proc
      where oid=item.signature::regprocedure and md5(prosrc)=item.expected;
    if source is null or strpos(source,item.original)=0 then
      raise exception 'LOCAL_GRID_BASE_MISMATCH: %',item.signature;
    end if;
    execute replace(source,item.original,item.replacement);
  end loop;
end;
$patch$;

drop function public.archive_v22_local_rank_grid(text,text);
-- Do not delete an already archived observation. Service-only read permissions
-- and RLS remain on retained tables; a subsequent forward migration reuses them.
do $retain$
begin
  if not exists(select 1 from public.local_rank_grid_manifests)
     and not exists(select 1 from public.local_rank_grid_snapshots) then
    drop table public.local_rank_grid_manifests;
    drop table public.local_rank_grid_snapshots;
  end if;
end;
$retain$;
commit;
