-- Service-only, append-once plans. The report and comparison have already committed.
begin;

create table if not exists public.local_grid_actions (
  manifest_id uuid primary key references public.local_grid_comparisons(manifest_id) on delete cascade,
  actions_checksum text not null check(actions_checksum ~ '^sha256:[a-f0-9]{64}$'),
  payload jsonb not null check(coalesce(payload->>'schema_version','')='local_grid_actions_v1'),
  created_at timestamptz not null default now()
);
alter table public.local_grid_actions enable row level security;
revoke all on public.local_grid_actions from public,anon,authenticated,service_role;
grant select on public.local_grid_actions to service_role;

create function public.archive_v22_local_grid_actions(
  p_manifest_id uuid, p_manifest_checksum text, p_actions_canonical text
) returns text language plpgsql security definer set search_path='' as $$
declare
  plan jsonb;
  digest text;
  comparison jsonb;
  report jsonb;
  pins jsonb;
  source_ids jsonb;
begin
  if p_actions_canonical is null or octet_length(p_actions_canonical)>3000000 then
    raise exception 'LOCAL_ACTIONS_INVALID';
  end if;
  plan=p_actions_canonical::jsonb;
  digest='sha256:'||encode(sha256(convert_to(p_actions_canonical,'UTF8')),'hex');
  if plan->>'schema_version' is distinct from 'local_grid_actions_v1'
     or plan-array['schema_version','manifest_id','report_input_checksum','comparison_checksum',
                   'local_rank_grid_snapshot','source_snapshots','businesses','actions','omissions']<>'{}'::jsonb
     or jsonb_typeof(plan->'actions') is distinct from 'array'
     or jsonb_typeof(plan->'omissions') is distinct from 'array'
     or jsonb_typeof(plan->'businesses') is distinct from 'array'
     or jsonb_array_length(plan->'businesses') not between 1 and 2
     or plan::text ~* '"(cid|data_cid|place_id|data_id|coordinates|latitude|longitude|listings|raw)"\s*:'
     or plan::text ~* '(cid|data_id|place_id)=|0x[a-f0-9]+:0x[a-f0-9]+'
     or exists (select 1 from jsonb_array_elements(plan->'actions') a where
          coalesce(a->>'readiness','') not in ('ready','needs_confirmation','internal_only')
          or jsonb_typeof(a->'basis') is distinct from 'array' or a->'basis'='[]'::jsonb
          or (a->>'readiness'='needs_confirmation' and nullif(a->>'confirm_first','') is null)
          or (a->>'readiness'='internal_only' and nullif(a->>'reason','') is null)
          or (a->>'readiness'<>'internal_only' and (
             coalesce(a->>'current','not_checked') in ('','not_checked') or nullif(btrim(a->>'change_to'),'') is null)))
     or exists (select 1 from jsonb_array_elements(plan->'omissions') o where
          o->>'readiness' is distinct from 'internal_only' or nullif(o->>'reason','') is null)
  then
    raise exception 'LOCAL_ACTIONS_INVALID';
  end if;

  select c.payload,m.payload->'report_manifest' into comparison,report
    from public.local_grid_comparisons c
    join public.local_rank_grid_manifests m using(manifest_id)
    join public.local_rank_grid_snapshots s on s.id=m.snapshot_id
    where c.manifest_id=p_manifest_id and m.input_checksum=p_manifest_checksum
      and m.payload->>'input_checksum'=p_manifest_checksum
      and c.comparison_checksum=plan->>'comparison_checksum'
      and c.payload->>'schema_version'='local_grid_comparison_v1'
      and c.payload->'local_rank_grid_snapshot'=m.payload->'local_rank_grid_snapshot'
      and c.payload->'local_rank_grid_snapshot'=jsonb_build_object(
        'snapshot_id',s.id,'snapshot_checksum',s.snapshot_checksum)
      and s.payload->>'snapshot_id'=s.id::text and s.payload->>'snapshot_checksum'=s.snapshot_checksum;
  select jsonb_agg(jsonb_build_object('snapshot_id',r->'snapshot_id','source_kind',r->'source_kind',
               'payload_checksum',r->'payload_checksum') order by n),
         jsonb_object_agg(r->>'source_kind',r->'snapshot_id') into pins,source_ids
    from jsonb_array_elements(report->'snapshots') with ordinality as refs(r,n)
    where r->>'source_kind' in ('site','serp','competitor','public_gbp');
  if comparison is null or report is null or pins is null or jsonb_array_length(pins)<>4
     or plan->>'manifest_id' is distinct from p_manifest_id::text
     or report->>'id' is distinct from p_manifest_id::text
     or plan->>'report_input_checksum' is distinct from report->>'input_checksum'
     or plan->'local_rank_grid_snapshot' is distinct from comparison->'local_rank_grid_snapshot'
     or plan->'source_snapshots' is distinct from pins
     or (select jsonb_agg(jsonb_build_array(b->'business_line_id',b->'query') order by b->>'business_line_id')
         from jsonb_array_elements(comparison->'businesses') b) is distinct from
        (select jsonb_agg(jsonb_build_array(b->'business_line_id',b->'query') order by b->>'business_line_id')
         from jsonb_array_elements(plan->'businesses') b)
  then
    raise exception 'LOCAL_ACTIONS_BINDING_INVALID';
  end if;

  -- A matching header must not mask a fact cited from a different case.
  source_ids=source_ids||jsonb_build_object('grid',comparison#>'{local_rank_grid_snapshot,snapshot_id}',
                                           'confirmation',p_manifest_id);
  if exists (
    select 1 from jsonb_array_elements((plan->'actions')||(plan->'omissions')) item
      cross join lateral jsonb_array_elements(item->'basis') fact
      left join lateral jsonb_array_elements(fact->'sources') ref on true
    where ref->>'snapshot_id' is null or ref->>'collected_at' is null
       or ref->>'snapshot_id' is distinct from source_ids->>(ref->>'source')
  ) then
    raise exception 'LOCAL_ACTIONS_BINDING_INVALID';
  end if;

  insert into public.local_grid_actions(manifest_id,actions_checksum,payload)
    values(p_manifest_id,digest,plan) on conflict(manifest_id) do nothing;
  if not exists(select 1 from public.local_grid_actions a where a.manifest_id=p_manifest_id
                 and a.actions_checksum=digest and a.payload=plan) then
    raise exception 'LOCAL_ACTIONS_IMMUTABLE_CONFLICT';
  end if;
  return digest;
end;
$$;
revoke all on function public.archive_v22_local_grid_actions(uuid,text,text) from public,anon,authenticated;
grant execute on function public.archive_v22_local_grid_actions(uuid,text,text) to service_role;
commit;
