-- Run once in Supabase SQL Editor. Does not alter legacy transactions.
begin;
create table public.finance_transactions (
 id uuid primary key default gen_random_uuid(),
 user_id uuid not null references auth.users(id) on delete cascade,
 source_hash text not null check(source_hash ~ '^[0-9a-f]{64}$'),
 source_row integer not null check(source_row >= 0),
 transaction_date date not null, amount numeric not null,
 currency text not null check(currency ~ '^[A-Z]{3}$'),
 transaction_type text, recipient text, sender text, merchant_name text,
 category text not null check(length(trim(category)) between 1 and 200),
 transaction_group text not null,
 status text not null check(status in ('pending','auto','approved')),
 raw_data jsonb, created_at timestamptz not null default now(),
 unique(user_id,source_hash,source_row)
);
alter table public.finance_transactions enable row level security;
revoke all on public.finance_transactions from anon, authenticated;
grant select, insert on public.finance_transactions to authenticated;
grant update(category, transaction_group, status) on public.finance_transactions to authenticated;
create policy own_select on public.finance_transactions for select to authenticated using ((select auth.uid()) = user_id);
create policy own_insert on public.finance_transactions for insert to authenticated with check ((select auth.uid()) = user_id);
create policy own_update on public.finance_transactions for update to authenticated using ((select auth.uid()) = user_id) with check ((select auth.uid()) = user_id);
create index finance_user_date on public.finance_transactions(user_id, transaction_date desc, id);
commit;
