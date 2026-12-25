-- Host platform: verification fee and documents, platform fee per tournament, player passes, disputes and sponsors.
-- Entry fees and prizes never pass through Hash: players pay the college, and the host pays the prizes.
-- Needs 20261227_esports_organizers.sql first. Run BEFORE deploying hfg-dashboard and hfg-user-onboard.
-- Additive and safe to run twice. Undo with 20261228_host_platform_rollback.sql.
BEGIN;
SET LOCAL lock_timeout = '10s';

-- One row of numbers and switches that Hash staff change in the super admin.
CREATE TABLE IF NOT EXISTS tournament_settings (
  id integer PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  data jsonb NOT NULL DEFAULT '{}'::jsonb,
  updated_by varchar(160),
  updated_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE organizers
  ADD COLUMN IF NOT EXISTS committee_name varchar(120),
  ADD COLUMN IF NOT EXISTS committee_role varchar(120),
  ADD COLUMN IF NOT EXISTS committee_email varchar(254),
  ADD COLUMN IF NOT EXISTS committee_token varchar(64) UNIQUE,
  ADD COLUMN IF NOT EXISTS committee_asked_at timestamptz,
  ADD COLUMN IF NOT EXISTS committee_confirmed_at timestamptz,
  ADD COLUMN IF NOT EXISTS committee_terms varchar(16),       -- version of the college terms the committee accepted
  ADD COLUMN IF NOT EXISTS terms varchar(16),                 -- version of the host terms the owner accepted
  ADD COLUMN IF NOT EXISTS terms_by varchar(254),
  ADD COLUMN IF NOT EXISTS terms_at timestamptz,
  ADD COLUMN IF NOT EXISTS payment_details text,              -- encrypted: where players pay a college
  ADD COLUMN IF NOT EXISTS payment_set_at timestamptz,        -- when Hash accepted them; empty while waiting
  ADD COLUMN IF NOT EXISTS payment_set_by varchar(160),
  ADD COLUMN IF NOT EXISTS fee_free boolean NOT NULL DEFAULT false;  -- a partner that pays Hash no fees

-- owner | manager | referee | gate | finance
ALTER TABLE organizer_members DROP CONSTRAINT IF EXISTS organizer_members_role_check;
ALTER TABLE organizer_members ADD CONSTRAINT organizer_members_role_check
  CHECK (role IN ('owner', 'manager', 'referee', 'gate', 'finance'));

CREATE TABLE IF NOT EXISTS organizer_documents (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  organizer_id bigint NOT NULL REFERENCES organizers(id) ON DELETE CASCADE,
  kind varchar(24) NOT NULL CHECK (kind IN ('pan', 'id_proof', 'committee_letter')),
  id_type varchar(24),            -- of an ID proof: aadhaar | passport | driving_licence | voter_id
  number text,                    -- encrypted; only the last 4 digits for Aadhaar
  file_name varchar(160),
  mime varchar(40),
  content bytea,                  -- encrypted; removed once Hash has checked it
  status varchar(16) NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting', 'accepted', 'rejected')),
  note varchar(500),
  reviewed_by varchar(160),
  reviewed_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organizer_id, kind)
);

-- The captain's private link to pay the college, see the passes, open a dispute and claim a prize.
ALTER TABLE registrations ADD COLUMN IF NOT EXISTS entry_token uuid NOT NULL DEFAULT gen_random_uuid(),
  ADD COLUMN IF NOT EXISTS payment_sent_at timestamptz,  -- when the team said it paid, with payment_reference
  ADD COLUMN IF NOT EXISTS prize_details text;           -- encrypted: where the host sends the prize
CREATE UNIQUE INDEX IF NOT EXISTS uq_registrations_entry_token ON registrations (entry_token);

CREATE TABLE IF NOT EXISTS tournament_sponsors (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  organizer_id bigint NOT NULL REFERENCES organizers(id) ON DELETE CASCADE,
  event_id uuid NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  name varchar(80) NOT NULL,
  presenter boolean NOT NULL DEFAULT false,
  logo_url text,
  website_url text,
  contact_name varchar(120),
  email varchar(254),
  phone varchar(32),
  amount numeric(12,2) NOT NULL DEFAULT 0,
  promises jsonb NOT NULL DEFAULT '[]'::jsonb,  -- [{text, done}]: what the host owes the sponsor
  note varchar(500),
  status varchar(16) NOT NULL DEFAULT 'talking' CHECK (status IN ('talking', 'agreed', 'paid', 'declined')),
  token uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_tournament_sponsors_event ON tournament_sponsors (event_id);

-- What hosts pay Hash through Razorpay. Nothing from players or sponsors.
CREATE TABLE IF NOT EXISTS tournament_payments (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  organizer_id bigint NOT NULL REFERENCES organizers(id) ON DELETE RESTRICT,
  event_id uuid REFERENCES events(id) ON DELETE SET NULL,
  purpose varchar(16) NOT NULL CHECK (purpose IN ('verification', 'platform')),
  description varchar(200),
  amount numeric(12,2) NOT NULL CHECK (amount > 0),
  status varchar(16) NOT NULL DEFAULT 'created' CHECK (status IN ('created', 'paid', 'refund_due', 'refunded')),
  order_id varchar(64) NOT NULL UNIQUE,
  payment_id varchar(64) UNIQUE,
  refund_id varchar(64),
  problem varchar(300),
  checked_at timestamptz,
  paid_at timestamptz,
  refunded_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_tournament_payments_event ON tournament_payments (event_id, status);
CREATE INDEX IF NOT EXISTS ix_tournament_payments_organizer ON tournament_payments (organizer_id, purpose, status);

CREATE TABLE IF NOT EXISTS tournament_passes (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  registration_id uuid NOT NULL REFERENCES registrations(id) ON DELETE CASCADE,
  user_id bigint,
  name varchar(120) NOT NULL,
  token varchar(32) NOT NULL UNIQUE DEFAULT replace(gen_random_uuid()::text, '-', ''),
  checked_in_at timestamptz,
  checked_in_by varchar(254),
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_tournament_passes_user ON tournament_passes (registration_id, user_id) WHERE user_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_tournament_passes_registration ON tournament_passes (registration_id);

-- open -> decided by the host -> escalated (the team complained to Hash) -> closed when Hash has answered.
CREATE TABLE IF NOT EXISTS tournament_disputes (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  organizer_id bigint NOT NULL REFERENCES organizers(id) ON DELETE CASCADE,
  event_id uuid NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  registration_id uuid NOT NULL REFERENCES registrations(id) ON DELETE CASCADE,
  topic varchar(16) NOT NULL CHECK (topic IN ('result', 'cheating', 'prize', 'payment', 'other')),
  body varchar(1500) NOT NULL,
  proof_url text,
  status varchar(16) NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'decided', 'escalated', 'closed')),
  decision varchar(1500),
  decided_by varchar(254),
  decided_at timestamptz,
  appeal varchar(1500),
  escalated_at timestamptz,
  final_decision varchar(1500),
  closed_by varchar(160),
  closed_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_tournament_disputes_event ON tournament_disputes (event_id, status);
CREATE INDEX IF NOT EXISTS ix_tournament_disputes_status ON tournament_disputes (status, escalated_at);

COMMIT;
