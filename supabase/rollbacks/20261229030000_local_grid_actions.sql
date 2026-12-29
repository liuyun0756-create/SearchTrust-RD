-- Disable new writes; do not delete saved plans or their comparison evidence.
begin;
drop function public.archive_v22_local_grid_actions(uuid,text,text);
do $retain$
begin
  if not exists(select 1 from public.local_grid_actions) then
    drop table public.local_grid_actions;
  end if;
end;
$retain$;
commit;
