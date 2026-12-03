-- Adds app.employments.tracking_policy, the tracking policy of a Membership, and the unique index of (person_id, org_name, start_date) that the employment upsert relies on.
-- backward-compatible: yes
--
-- A Membership is one row of app.employments: a person's time at an
-- organisation, from its start date to its end date. Its tracking policy
-- says how the publications of that person are to enter the canonical list:
--
--   when_mentioned  a publication counts when its metadata names the
--                   institution, as the attribution rules decide. It is the
--                   default, so every Membership keeps the rules it had.
--   always          every publication the person wrote within the
--                   Membership's dates counts, also one whose metadata does
--                   not name the institution.
--
-- The roster sets the policy, one Membership at a time
-- (people_pubs.sync.add_people, column employment_tracking_policy); a write
-- that states no policy, such as an ORCID profile refresh, keeps the stored
-- one. Adding the column changes nothing in the canonical list: every
-- existing Membership gets when_mentioned.
--
-- The employment upsert of the roster import and of the ORCID profile
-- refresh writes a dated Membership with ON CONFLICT (person_id, org_name,
-- start_date), which needs a unique index of exactly these columns. The
-- baseline has none, so no dated Membership could be stored. A Membership
-- without a start date stays outside the index's uniqueness (NULLs are
-- distinct); the upsert finds it by its own UPDATE. The index cannot be built
-- while two dated Memberships share person, organisation and start date,
-- which PubDex itself cannot have written.

CREATE UNIQUE INDEX ux_employments_person_org_start
  ON app.employments (person_id, org_name, start_date);

ALTER TABLE app.employments
  ADD COLUMN tracking_policy text NOT NULL DEFAULT 'when_mentioned'
  CONSTRAINT employments_tracking_policy_chk CHECK (tracking_policy IN ('always', 'when_mentioned'));

COMMENT ON COLUMN app.employments.tracking_policy IS
  'The tracking policy of this Membership: when_mentioned (default), a publication counts when its metadata '
  'names the institution; always, every publication within the Membership''s dates counts. Set from the roster '
  'by people_pubs.sync.add_people; a write that states no policy keeps it.';

-- Only the always Memberships are looked up by their policy, and they are few.
CREATE INDEX idx_employments_tracking_always
  ON app.employments (person_id, start_date, end_date)
  WHERE tracking_policy = 'always';
