CREATE INDEX IF NOT EXISTS idx_session_transcript_created ON session_transcript(created_at);
CREATE INDEX IF NOT EXISTS idx_feedback_log_created ON feedback_log(created_at);
CREATE INDEX IF NOT EXISTS idx_fragments_updated_at ON fragments(updated_at);
CREATE INDEX IF NOT EXISTS idx_associations_last_co_accessed ON associations(last_co_accessed_at);
INSERT OR IGNORE INTO schema_migrations(version) VALUES (18);
