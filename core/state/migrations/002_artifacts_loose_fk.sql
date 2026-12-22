-- 002_artifacts_loose_fk.sql — Lepas FK artifacts.task_id -> task_queue(id).
-- Alasan: baris task_queue bersifat TRANSIEN (dihapus saat pop_next/claim),
-- sehingga artifact yang dihasilkan TIDAK BISA merefer task id yang sudah hilang.
-- Relasi lineage artifact tetap via mission_id + node (worker mencatat node_id
-- di kolom validation JSON). Dibuat via migrasi resmi (SCHEMAS §4: perubahan
-- kolom wajib lewat schema_migrations, tidak diam-diam).

CREATE TABLE IF NOT EXISTS artifacts_new (
    id            TEXT PRIMARY KEY,
    task_id       TEXT,                            -- bebas FK (baris queue transien)
    mission_id    TEXT,
    kind          TEXT NOT NULL,
    path          TEXT NOT NULL,
    sha256        TEXT NOT NULL,
    bytes_size    INTEGER NOT NULL,
    validation    TEXT,
    created_at    TEXT NOT NULL,
    UNIQUE (task_id, kind)
);
INSERT INTO artifacts_new SELECT id, task_id, mission_id, kind, path, sha256, bytes_size, validation, created_at FROM artifacts;
DROP TABLE artifacts;
ALTER TABLE artifacts_new RENAME TO artifacts;
