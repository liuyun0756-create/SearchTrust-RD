-- Backend-only v16 envelope. No change to the customer report version registry,
-- credit ledger, charge RPCs, or the frozen report's original input checksum.
begin;

-- Preserve grants, ownership, and every existing reservation / binding guard.
-- Refuse to patch a different upstream body.
do $patch$
declare
  item record;
  source text;
begin
  for item in select * from (values
    ('public.reserve_v22_first_service_discovery_base(uuid,uuid,uuid,uuid,text,jsonb,uuid,uuid)',
     '856ea5c58e793d1ee2db67fd6d3c96d4',
     $old$'search_device','supplemental_website_urls'))$old$,
     $new$'search_device','supplemental_website_urls','local_rank_grid'))$new$),
    ('public.begin_v22_first_service_collection(uuid,uuid,uuid,text,uuid,text)',
     '69fc88dd81a0aadcbc4e31f6128abd36',
     $old$'queries','competitors','generation_limits']$old$,
     $new$'queries','competitors','generation_limits','local_rank_grid']$new$),
    ('public.guard_v22_first_service_collection_discovery()',
     '94fe9a53d168bf6261d507b57bd6fa5d',
     $old$'market_snapshot_checksum',d.result->'market_snapshot_checksum') then$old$,
     $new$'market_snapshot_checksum',d.result->'market_snapshot_checksum')
      || (case when d.result ? 'local_rank_grid_snapshot'
              then jsonb_build_object('local_rank_grid_snapshot',d.result->'local_rank_grid_snapshot')
              else '{}'::jsonb end)
    or ((d.result ? 'local_rank_grid_snapshot' or d.result ? 'local_rank_grid_skip_reason')
        and r->'local_rank_grid' is distinct from d.request->'local_rank_grid') then$new$)
  ) as patch(signature, expected, original, replacement)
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

create table if not exists public.local_rank_grid_snapshots (
  id uuid primary key,
  case_id uuid not null references public.client_cases(id) on delete cascade,
  snapshot_checksum text not null check(snapshot_checksum ~ '^sha256:[a-f0-9]{64}$'),
  payload jsonb not null check(payload->>'schema_version'='local_rank_grid_snapshot_v1'),
  created_at timestamptz not null default now()
);
create table if not exists public.local_rank_grid_manifests (
  manifest_id uuid primary key references public.analysis_input_manifests(id) on delete cascade,
  snapshot_id uuid not null references public.local_rank_grid_snapshots(id) on delete cascade,
  input_checksum text not null check(input_checksum ~ '^sha256:[a-f0-9]{64}$'),
  payload jsonb not null check(payload->>'schema_version'='v22_analysis_input_v16'),
  created_at timestamptz not null default now()
);
alter table public.local_rank_grid_snapshots enable row level security;
alter table public.local_rank_grid_manifests enable row level security;
revoke all on public.local_rank_grid_snapshots,public.local_rank_grid_manifests
  from public,anon,authenticated,service_role;
grant select on public.local_rank_grid_snapshots,public.local_rank_grid_manifests to service_role;

create function public.archive_v22_local_rank_grid(p_manifest_canonical text,p_snapshot_canonical text)
returns text language plpgsql security definer set search_path='' as $$
declare
  m jsonb; grid jsonb; ref jsonb; intent jsonb; lines jsonb;
  base public.analysis_input_manifests;
  grid_id uuid; grid_sum text; manifest_sum text;
begin
  if p_manifest_canonical is null or p_snapshot_canonical is null
     or octet_length(p_manifest_canonical)>120000 or octet_length(p_snapshot_canonical)>3000000 then
    raise exception 'LOCAL_GRID_PAYLOAD_INVALID';
  end if;
  m=p_manifest_canonical::jsonb;
  grid=p_snapshot_canonical::jsonb;
  grid_id=(grid->>'snapshot_id')::uuid;
  grid_sum='sha256:'||encode(sha256(convert_to(p_snapshot_canonical,'UTF8')),'hex');
  manifest_sum='sha256:'||encode(sha256(convert_to(p_manifest_canonical,'UTF8')),'hex');
  ref=jsonb_build_object('snapshot_id',grid_id,'snapshot_checksum',grid_sum);
  select * into base from public.analysis_input_manifests where id=(m#>>'{report_manifest,id}')::uuid;
  if base.id is null or base.mode not in ('acquisition','first_service')
     or m->>'schema_version' is distinct from 'v22_analysis_input_v16'
     or m-array['schema_version','report_manifest','discovery_id','discovery_input_digest','local_rank_grid_snapshot']<>'{}'::jsonb
     or m->'report_manifest' is distinct from base.payload
     or m->'local_rank_grid_snapshot' is distinct from ref
     or grid_id is null or grid ? 'snapshot_checksum'
     or grid->>'schema_version' is distinct from 'local_rank_grid_snapshot_v1'
     or grid->>'config_version' is distinct from 'local_rank_grid_config_v1'
     or grid->>'case_id' is distinct from base.case_id::text
     or coalesce(grid->>'input_digest','') !~ '^sha256:[a-f0-9]{64}$'
     or grid->>'input_digest' is distinct from m->>'discovery_input_digest'
     or jsonb_typeof(grid->'businesses') is distinct from 'array'
     or jsonb_array_length(grid->'businesses') not between 1 and 2 then
    raise exception 'LOCAL_GRID_BINDING_INVALID';
  end if;
  if base.mode='acquisition' then
    select request into intent from public.capability_acquisition_preparations
      where (job_id,user_id,case_id)=(base.job_id,base.user_id,base.case_id);
  else
    select request into intent from public.capability_first_service_collections
      where (job_id,user_id,case_id)=(base.job_id,base.user_id,base.case_id);
  end if;
  select jsonb_agg(jsonb_build_object('business_line_id',b->'business_line_id','query',b->'query') order by n)
    into lines from jsonb_array_elements(grid->'businesses') with ordinality as t(b,n);
  if intent is null or m->>'discovery_id' is null
     or intent#>>'{competitor_discovery,discovery_id}' is distinct from m->>'discovery_id'
     or intent#>'{competitor_discovery,local_rank_grid_snapshot}' is distinct from ref
     or coalesce(intent#>'{analyze_request,local_rank_grid}',intent#>'{collection_request,local_rank_grid}')
        is distinct from lines then
    raise exception 'LOCAL_GRID_REQUEST_MISMATCH';
  end if;

  grid=grid||jsonb_build_object('snapshot_checksum',grid_sum);
  m=m||jsonb_build_object('input_checksum',manifest_sum);
  insert into public.local_rank_grid_snapshots(id,case_id,snapshot_checksum,payload)
    values(grid_id,base.case_id,grid_sum,grid) on conflict(id) do nothing;
  insert into public.local_rank_grid_manifests(manifest_id,snapshot_id,input_checksum,payload)
    values(base.id,grid_id,manifest_sum,m) on conflict(manifest_id) do nothing;
  if not exists(select 1 from public.local_rank_grid_snapshots s
                where s.id=grid_id and s.snapshot_checksum=grid_sum and s.payload=grid)
     or not exists(select 1 from public.local_rank_grid_manifests f
                   where f.manifest_id=base.id and f.input_checksum=manifest_sum and f.payload=m) then
    raise exception 'LOCAL_GRID_IMMUTABLE_CONFLICT';
  end if;
  return manifest_sum;
end;
$$;
revoke all on function public.archive_v22_local_rank_grid(text,text) from public,anon,authenticated;
grant execute on function public.archive_v22_local_rank_grid(text,text) to service_role;
commit;
