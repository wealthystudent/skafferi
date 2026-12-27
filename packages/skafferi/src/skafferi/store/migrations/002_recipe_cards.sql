-- Recipe cards: recipe type and aliases, versioned structured cards, and the polish queue.

ALTER TABLE recipes ADD COLUMN recipe_type TEXT NOT NULL DEFAULT 'dinner'
    CHECK (recipe_type IN ('dinner', 'baking', 'breakfast', 'drink', 'other'));
ALTER TABLE recipes ADD COLUMN aliases_json TEXT NOT NULL DEFAULT '[]';

-- written_recipes rows become card versions. Legacy rows keep version NULL.
ALTER TABLE written_recipes ADD COLUMN version INTEGER CHECK (version IS NULL OR version >= 1);
ALTER TABLE written_recipes ADD COLUMN needs_rewrite INTEGER NOT NULL DEFAULT 0
    CHECK (needs_rewrite IN (0, 1));
ALTER TABLE written_recipes ADD COLUMN retired_at TEXT;

CREATE INDEX ix_written_recipes_version ON written_recipes (household_id, recipe_id, version);

CREATE TABLE recipe_jobs (
    job_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id    TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    recipe_id       TEXT NOT NULL,
    kind            TEXT NOT NULL CHECK (kind IN ('polish', 'new', 'edit', 'rewrite')),
    instruction     TEXT CHECK (instruction IS NULL OR length(instruction) <= 500),
    status          TEXT NOT NULL CHECK (status IN ('queued', 'running', 'done', 'failed')),
    attempts        INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    not_before      TEXT NOT NULL,
    last_error      TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    FOREIGN KEY (household_id, recipe_id) REFERENCES recipes(household_id, recipe_id)
) STRICT;

CREATE UNIQUE INDEX ux_recipe_jobs_open
    ON recipe_jobs (household_id, recipe_id) WHERE status = 'queued';
CREATE INDEX ix_recipe_jobs_status ON recipe_jobs (status, not_before);
