-- Spec 22: ops.retro_findings, the retro agent's output. Findings are proposals: the owner accepts
-- or dismisses each; nothing here is read back into prompts, config or policy.
CREATE TABLE ops.retro_findings (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  batch               text NOT NULL,
  category            text NOT NULL CHECK (category IN
                        ('prompt', 'source_tier', 'comparator', 'threshold', 'eval_case', 'other')),
  title               text NOT NULL,
  recommendation      text NOT NULL,
  evidence            jsonb NOT NULL,                -- {signal_ids: [...], trace_ids: [...]}
  eval_case_skeleton  jsonb,                         -- fictional failure pattern only
  status              text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'accepted', 'dismissed')),
  decided_at          timestamptz,
  note                text,
  applied_commit      text,
  agent_run_id        uuid,
  created_at          timestamptz NOT NULL DEFAULT now(),
  CHECK (jsonb_array_length(evidence->'signal_ids') >= 1)
);
CREATE INDEX retro_findings_batch_status_idx ON ops.retro_findings (batch, status);

-- Decided rows are never deleted; the content columns never change after insert.
CREATE FUNCTION ops.retro_findings_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF OLD.status <> 'open' THEN
      RAISE EXCEPTION 'retro_findings: a decided finding cannot be deleted';
    END IF;
    RETURN OLD;
  END IF;
  IF NEW.batch IS DISTINCT FROM OLD.batch
     OR NEW.category IS DISTINCT FROM OLD.category
     OR NEW.title IS DISTINCT FROM OLD.title
     OR NEW.recommendation IS DISTINCT FROM OLD.recommendation
     OR NEW.evidence IS DISTINCT FROM OLD.evidence
     OR NEW.eval_case_skeleton IS DISTINCT FROM OLD.eval_case_skeleton THEN
    RAISE EXCEPTION 'retro_findings: content columns are immutable';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER retro_findings_guard BEFORE UPDATE OR DELETE ON ops.retro_findings
  FOR EACH ROW EXECUTE FUNCTION ops.retro_findings_guard();

-- app_pipeline writes it (the CLI runs as the owner today); app_web gets nothing (ops is not granted).
GRANT SELECT, INSERT, DELETE ON ops.retro_findings TO app_pipeline;
GRANT UPDATE (status, decided_at, note, applied_commit) ON ops.retro_findings TO app_pipeline;
