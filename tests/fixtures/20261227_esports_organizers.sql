-- Verified esports organizers: their accounts, team, tournaments, groups and lobbies, and prize record.
-- Needs 20261226_cafe_tournaments.sql first. Run BEFORE deploying hfg-dashboard, hfg-user-onboard and hfg-onboard.
-- Additive and safe to run twice. Undo with 20261227_esports_organizers_rollback.sql.
BEGIN;

CREATE TABLE IF NOT EXISTS organizers (
  id bigserial PRIMARY KEY,
  name varchar(120) NOT NULL DEFAULT '',
  slug varchar(80) UNIQUE,
  kind varchar(24) NOT NULL DEFAULT 'community',
  contact_name varchar(120),
  phone varchar(32),
  city varchar(80),
  about text,
  logo_url text,
  website_url text,
  instagram_url text,
  discord_url text,
  youtube_url text,
  games jsonb NOT NULL DEFAULT '[]'::jsonb,
  experience text,
  registration_number varchar(40),
  -- draft -> submitted -> verified | rejected; verified <-> suspended
  status varchar(16) NOT NULL DEFAULT 'draft'
    CHECK (status IN ('draft', 'submitted', 'verified', 'rejected', 'suspended')),
  review_note text,  -- shown to the organizer
  admin_note text,   -- only for Hash staff
  submitted_at timestamptz,
  verified_at timestamptz,
  reviewed_at timestamptz,
  reviewed_by varchar(160),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_organizers_status ON organizers (status, submitted_at);

CREATE TABLE IF NOT EXISTS organizer_members (
  id bigserial PRIMARY KEY,
  organizer_id bigint NOT NULL REFERENCES organizers(id) ON DELETE CASCADE,
  email varchar(254) NOT NULL,
  name varchar(120),
  role varchar(16) NOT NULL DEFAULT 'referee' CHECK (role IN ('owner', 'manager', 'referee')),
  -- Raised to sign a member out everywhere.
  session_version integer NOT NULL DEFAULT 1,
  last_login_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now()
);
-- One email belongs to one organizer, so signing in never has to ask which.
CREATE UNIQUE INDEX IF NOT EXISTS uq_organizer_members_email ON organizer_members (lower(email));
CREATE INDEX IF NOT EXISTS ix_organizer_members_organizer ON organizer_members (organizer_id);

CREATE TABLE IF NOT EXISTS organizer_login_codes (
  id bigserial PRIMARY KEY,
  email varchar(254) NOT NULL,
  code_hash varchar(64) NOT NULL,
  ip varchar(64),
  attempts integer NOT NULL DEFAULT 0,
  used_at timestamptz,
  expires_at timestamptz NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_organizer_login_codes_email ON organizer_login_codes (email, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_organizer_login_codes_ip ON organizer_login_codes (ip, created_at DESC);

-- A tournament belongs to a cafe or to an organizer, never both.
ALTER TABLE events ALTER COLUMN vendor_id DROP NOT NULL;
ALTER TABLE events
  ADD COLUMN IF NOT EXISTS organizer_id bigint REFERENCES organizers(id) ON DELETE RESTRICT,
  ADD COLUMN IF NOT EXISTS venue_type varchar(16) NOT NULL DEFAULT 'venue',
  ADD COLUMN IF NOT EXISTS venue varchar(300),
  ADD COLUMN IF NOT EXISTS stream_url text,
  ADD COLUMN IF NOT EXISTS discord_url text,
  ADD COLUMN IF NOT EXISTS entry_approval boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS points_system jsonb;
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_events_one_host' AND conrelid = 'events'::regclass) THEN
    ALTER TABLE events ADD CONSTRAINT ck_events_one_host CHECK (num_nonnulls(vendor_id, organizer_id) = 1);
  END IF;
END $$;
CREATE INDEX IF NOT EXISTS ix_events_organizer ON events (organizer_id, start_at DESC) WHERE organizer_id IS NOT NULL;

ALTER TABLE provisional_results ALTER COLUMN submitted_by_vendor DROP NOT NULL;

CREATE TABLE IF NOT EXISTS organizer_activity (
  id bigserial PRIMARY KEY,
  organizer_id bigint NOT NULL REFERENCES organizers(id) ON DELETE CASCADE,
  event_id uuid REFERENCES events(id) ON DELETE SET NULL,
  actor varchar(254) NOT NULL,
  action varchar(300) NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_organizer_activity ON organizer_activity (organizer_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_organizer_activity_event ON organizer_activity (event_id, created_at DESC);

-- Lobby games (BGMI, Free Fire): a stage has groups, a group plays several matches in one room each.
CREATE TABLE IF NOT EXISTS tournament_stages (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  event_id uuid NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  position integer NOT NULL,
  name varchar(60) NOT NULL,
  group_count integer NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (event_id, position)
);
CREATE TABLE IF NOT EXISTS tournament_stage_entries (
  stage_id uuid NOT NULL REFERENCES tournament_stages(id) ON DELETE CASCADE,
  registration_id uuid NOT NULL REFERENCES registrations(id) ON DELETE CASCADE,
  group_number integer NOT NULL,
  slot_number integer NOT NULL,
  PRIMARY KEY (stage_id, registration_id)
);
CREATE INDEX IF NOT EXISTS ix_stage_entries_registration ON tournament_stage_entries (registration_id);
CREATE TABLE IF NOT EXISTS tournament_lobbies (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  event_id uuid NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  stage_id uuid NOT NULL REFERENCES tournament_stages(id) ON DELETE CASCADE,
  group_number integer NOT NULL,
  match_number integer NOT NULL,
  map_name varchar(80),
  scheduled_at timestamptz,
  room_id varchar(80),
  room_password varchar(80),
  room_released_at timestamptz,
  results_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (stage_id, group_number, match_number)
);
CREATE INDEX IF NOT EXISTS ix_tournament_lobbies_event ON tournament_lobbies (event_id);
CREATE TABLE IF NOT EXISTS tournament_lobby_results (
  lobby_id uuid NOT NULL REFERENCES tournament_lobbies(id) ON DELETE CASCADE,
  registration_id uuid NOT NULL REFERENCES registrations(id) ON DELETE CASCADE,
  placement integer NOT NULL,
  kills integer NOT NULL DEFAULT 0,
  penalty numeric(8,2) NOT NULL DEFAULT 0,
  placement_points numeric(8,2) NOT NULL DEFAULT 0,
  points numeric(8,2) NOT NULL DEFAULT 0,
  PRIMARY KEY (lobby_id, registration_id),
  UNIQUE (lobby_id, placement)
);

ALTER TABLE tournament_matches
  ADD COLUMN IF NOT EXISTS room_id varchar(80),
  ADD COLUMN IF NOT EXISTS room_password varchar(80),
  ADD COLUMN IF NOT EXISTS room_released_at timestamptz;

-- The organizer's record of handing over each prize. Hash never holds prize money.
ALTER TABLE winners
  ADD COLUMN IF NOT EXISTS prize_paid_at timestamptz,
  ADD COLUMN IF NOT EXISTS prize_reference varchar(120),
  ADD COLUMN IF NOT EXISTS prize_confirmed_at timestamptz;

CREATE TABLE IF NOT EXISTS tournament_announcements (
  id bigserial PRIMARY KEY,
  event_id uuid NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  body varchar(1000) NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_tournament_announcements ON tournament_announcements (event_id, created_at DESC);

COMMIT;
