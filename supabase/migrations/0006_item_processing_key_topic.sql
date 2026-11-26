update public.items
set processing_key = 'rekey:' || id::text;

with ranked_items as (
    select
        id,
        md5(
            meeting_id::text || chr(31) || type || chr(31) || topic || chr(31) ||
            coalesce(speaker, '') || chr(31) || source_quote
        ) as item_key,
        row_number() over (
            partition by meeting_id, type, topic, coalesce(speaker, ''), source_quote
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
where item.id = ranked_items.id;
