CREATE TABLE IF NOT EXISTS nexus.events (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, resource text NOT NULL
);
CREATE INDEX IF NOT EXISTS events_resource ON nexus.events(resource,id DESC);
CREATE TABLE IF NOT EXISTS nexus.schedule_ticks (name text PRIMARY KEY, last_slot bigint NOT NULL);
ALTER TABLE nexus.state ADD COLUMN IF NOT EXISTS release_target text NOT NULL DEFAULT 'production';
