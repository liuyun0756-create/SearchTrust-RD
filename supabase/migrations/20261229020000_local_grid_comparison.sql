-- Private observations only; no changes to report, reservation or credit RPCs.
begin;

-- Keep the original checksum, size, intent, ownership and conflict guards.
do $patch$
declare
  definition text;
  original text := $v1$grid->>'schema_version' is distinct from 'local_rank_grid_snapshot_v1'$v1$;
  replacement text := $both$coalesce(grid->>'schema_version','') not in ('local_rank_grid_snapshot_v1','local_rank_grid_snapshot_v2')$both$;
begin
  select pg_get_functiondef(oid) into definition from pg_proc
    where oid='public.archive_v22_local_rank_grid(text,text)'::regprocedure
      and md5(prosrc)='e06cbcdcc25a7e4fd7d2b7875bb7bb4d';
  if definition is null or strpos(definition,original)=0 then
    raise exception 'LOCAL_GRID_ARCHIVE_BASE_MISMATCH';
  end if;
  execute replace(definition,original,replacement);
end;
$patch$;
alter table public.local_rank_grid_snapshots
  drop constraint local_rank_grid_snapshots_payload_check,
  add constraint local_rank_grid_snapshots_payload_check check(
    coalesce(payload->>'schema_version','') in ('local_rank_grid_snapshot_v1','local_rank_grid_snapshot_v2'));

create table if not exists public.local_grid_comparisons (
  manifest_id uuid primary key references public.local_rank_grid_manifests(manifest_id) on delete cascade,
  comparison_checksum text not null check(comparison_checksum ~ '^sha256:[a-f0-9]{64}$'),
  payload jsonb not null check(coalesce(payload->>'schema_version','')='local_grid_comparison_v1'),
  created_at timestamptz not null default now()
);
alter table public.local_grid_comparisons enable row level security;
revoke all on public.local_grid_comparisons from public,anon,authenticated,service_role;
grant select on public.local_grid_comparisons to service_role;

create function public.archive_v22_local_grid_comparison(
  p_manifest_id uuid, p_manifest_checksum text, p_comparison_canonical text
) returns text language plpgsql security definer set search_path='' as $$
declare
  comparison jsonb; digest text; grid jsonb; ref jsonb;
begin
  if p_comparison_canonical is null or octet_length(p_comparison_canonical)>3000000 then
    raise exception 'LOCAL_COMPARISON_INVALID';
  end if;
  comparison=p_comparison_canonical::jsonb;
  digest='sha256:'||encode(sha256(convert_to(p_comparison_canonical,'UTF8')),'hex');
  if comparison->>'schema_version' is distinct from 'local_grid_comparison_v1'
     or comparison-array['schema_version','businesses','local_rank_grid_snapshot']<>'{}'::jsonb
     or jsonb_typeof(comparison->'businesses') is distinct from 'array'
     or jsonb_array_length(comparison->'businesses') not between 1 and 2
     or comparison::text ~* '"(cid|data_cid|place_id|data_id|coordinates|latitude|longitude|listings|address|raw)"\s*:'
  then
    raise exception 'LOCAL_COMPARISON_INVALID';
  end if;

  select s.payload, m.payload->'local_rank_grid_snapshot' into grid,ref
    from public.local_rank_grid_manifests m
    join public.local_rank_grid_snapshots s on s.id=m.snapshot_id
    where m.manifest_id=p_manifest_id and m.input_checksum=p_manifest_checksum
      and m.payload->>'input_checksum'=p_manifest_checksum
      and s.payload->>'snapshot_id'=s.id::text and s.payload->>'snapshot_checksum'=s.snapshot_checksum
      and m.payload->'local_rank_grid_snapshot'=jsonb_build_object(
        'snapshot_id',s.id,'snapshot_checksum',s.snapshot_checksum);
  if grid is null or comparison->'local_rank_grid_snapshot' is distinct from ref
     or (select jsonb_agg(jsonb_build_array(b->'business_line_id',b->'query') order by b->>'business_line_id')
         from jsonb_array_elements(grid->'businesses') b) is distinct from
        (select jsonb_agg(jsonb_build_array(b->'business_line_id',b->'query') order by b->>'business_line_id')
         from jsonb_array_elements(comparison->'businesses') b) then
    raise exception 'LOCAL_COMPARISON_BINDING_INVALID';
  end if;

  insert into public.local_grid_comparisons(manifest_id,comparison_checksum,payload)
    values(p_manifest_id,digest,comparison) on conflict(manifest_id) do nothing;
  if not exists(select 1 from public.local_grid_comparisons c where c.manifest_id=p_manifest_id
                 and c.comparison_checksum=digest and c.payload=comparison) then
    raise exception 'LOCAL_COMPARISON_IMMUTABLE_CONFLICT';
  end if;
  return digest;
end;
$$;
revoke all on function public.archive_v22_local_grid_comparison(uuid,text,text) from public,anon,authenticated;
grant execute on function public.archive_v22_local_grid_comparison(uuid,text,text) to service_role;
commit;
