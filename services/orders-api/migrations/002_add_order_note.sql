-- The previous version inserts orders without this column, so it needs a default.
ALTER TABLE orders ADD COLUMN note text NOT NULL DEFAULT '';
