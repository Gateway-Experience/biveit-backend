-- ai_usage: the admin's project page reads one conversation's calls in order (services/agent/usage,
-- get_conversation_context) -- how full its context is and how many times it's been compacted.
CREATE INDEX IF NOT EXISTS idx_ai_usage_conversation ON ai_usage (conversation_id, id);
