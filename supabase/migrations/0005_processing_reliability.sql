alter table public.meetings
    add column if not exists processing_stage text,
    add column if not exists processing_error text,
    add column if not exists processing_payload jsonb,
    add column if not exists processing_updated_at timestamptz;

alter table public.meetings
    drop constraint if exists meetings_status_check;

alter table public.meetings
    add constraint meetings_status_check
    check (status in ('ingested', 'processing', 'review', 'complete', 'failed'));

alter table public.items
    add column if not exists processing_key text;

with ranked_items as (
    select
        id,
        md5(
            meeting_id::text || chr(31) || type || chr(31) ||
            coalesce(speaker, '') || chr(31) || source_quote
        ) as item_key,
        row_number() over (
            partition by meeting_id, type, coalesce(speaker, ''), source_quote
            order by created_at, id
        ) as row_number
    from public.items
)
update public.items as item
set processing_key = case
    when ranked_items.row_number = 1 then ranked_items.item_key
    else 'legacy:' || item.id::text
end
from ranked_items
where item.id = ranked_items.id
  and item.processing_key is null;

alter table public.items
    alter column processing_key set not null;

create unique index if not exists items_processing_key_uidx
    on public.items (processing_key);

create unique index if not exists decisions_meeting_topic_quote_uidx
    on public.decisions (meeting_id, topic, source_quote);

create unique index if not exists conflicts_item_decision_uidx
    on public.conflicts (new_item_id, old_decision_id);

create index if not exists meetings_processing_status_idx
    on public.meetings (status, processing_updated_at);
