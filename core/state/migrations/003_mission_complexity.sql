-- 003 — w6.1: kolom kompleksitas misi (complexity routing).
-- Diisi saat plan() oleh classify_complexity (decision-8b, gate ensembles).
-- Nilai: easy | medium | hard | critical (NULL = pra-w6 / gate off -> medium).
-- Dipakai worker untuk memilih kebijakan test-time-compute (n_samples, MoA).
ALTER TABLE missions ADD COLUMN complexity TEXT;
