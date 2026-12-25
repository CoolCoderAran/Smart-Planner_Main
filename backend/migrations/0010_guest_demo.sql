-- 0010_guest_demo: accounts of the guest demo (backend/demo.py). Additive only.

ALTER TABLE users ADD COLUMN IF NOT EXISTS is_demo BOOLEAN NOT NULL DEFAULT FALSE;

-- A guest has no address that mail could reach, no password and no Google sign-in, whatever a bug may try. And the other way
-- round: a student with a real address can never be marked as a guest, so the cleanup can never delete one.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'users_demo_check') THEN
        ALTER TABLE users ADD CONSTRAINT users_demo_check
            CHECK (NOT is_demo OR (COALESCE(email, '') LIKE '%@demo.invalid' AND NOT password_set AND google_sub IS NULL));
    END IF;
END $$;

-- The cleanup finds the old ones here, without reading the students.
CREATE INDEX IF NOT EXISTS idx_users_demo ON users (created_at) WHERE is_demo;

-- What a guest writes under "Feedback" is kept without the account, which is gone a day later.
ALTER TABLE user_feedback ALTER COLUMN user_id DROP NOT NULL;
