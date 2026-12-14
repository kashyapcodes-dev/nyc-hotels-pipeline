-- Spec 09: stop re-billing a hotel whose summary run produced nothing.
-- v_queue_summary (schema.sql) lists a published hotel while it has no summary or a stale one.
-- A run that publishes nothing (zero surviving statements) leaves it listed, so every
-- `hotels run` would repeat the paid agents. A hotel now waits for new facts once a
-- summarizer run has finished successfully after its latest accepted-claim change.
-- A run that ended `failed` (or never finished) does not suppress: transient failures are
-- retried by the next run, at the cost of the calls that failed.
CREATE OR REPLACE VIEW pipeline.v_queue_summary AS
SELECT h.id AS hotel_id
  FROM core.hotels h
  LEFT JOIN content.hotel_summaries s ON s.hotel_id = h.id AND s.status = 'published'
 WHERE h.status = 'published'
   AND (s.id IS NULL OR s.created_at < (
         SELECT max(c.updated_at) FROM evidence.claims c
          WHERE c.hotel_id = h.id AND c.status = 'accepted'))
   AND NOT COALESCE((
         SELECT ar.status = 'succeeded'
                AND ar.started_at > COALESCE((SELECT max(c.updated_at) FROM evidence.claims c
                                               WHERE c.hotel_id = h.id AND c.status = 'accepted'),
                                             '-infinity')
           FROM pipeline.agent_runs ar
          WHERE ar.hotel_id = h.id AND ar.agent_role = 'summarizer'
          ORDER BY ar.started_at DESC LIMIT 1), false);
