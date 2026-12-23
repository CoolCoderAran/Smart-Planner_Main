-- 0007_sample_rules: the sample semester brings scheduling rules of its own; "Clear sample data" finds them by this mark.
ALTER TABLE symbolic_rules ADD COLUMN IF NOT EXISTS is_sample BOOLEAN NOT NULL DEFAULT FALSE;
