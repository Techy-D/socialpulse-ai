-- Private bucket for generated and processed social-media images.
-- Access is performed by the backend using its service-role client.

insert into storage.buckets (
    id,
    name,
    public,
    file_size_limit,
    allowed_mime_types
)
values (
    'socialpulse-generated-images',
    'socialpulse-generated-images',
    false,
    5242880,
    array['image/jpeg']::text[]
)
on conflict (id) do update
set
    name = excluded.name,
    public = false,
    file_size_limit = excluded.file_size_limit,
    allowed_mime_types = excluded.allowed_mime_types;
