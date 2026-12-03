-- Wave 3 index remediation: unindexed foreign keys, hot scheduler/sweeper/outbox partial indexes,
-- keyset pagination indexes, and DESC/DESC sort alignment.
-- Strictly transactional DDL (no CONCURRENTLY, no BEGIN/COMMIT, no grant_app()).

CREATE INDEX ix_memory_entries__supersedes_id
    ON skm_knowledge.memory_entries USING btree (supersedes_id)
    WHERE (supersedes_id IS NOT NULL);

CREATE INDEX ix_lessons__supersedes_id
    ON skm_knowledge.lessons USING btree (supersedes_id)
    WHERE (supersedes_id IS NOT NULL);

CREATE INDEX ix_candidate_proposals__source_candidate_id
    ON skm_learning.candidate_proposals USING btree (source_candidate_id)
    WHERE (source_candidate_id IS NOT NULL);

CREATE INDEX ix_candidate_reviews__proposal_id
    ON skm_learning.candidate_reviews USING btree (proposal_id)
    WHERE (proposal_id IS NOT NULL);

CREATE INDEX ix_incident_gates__task_id_created_at
    ON skm_execution.incident_gates USING btree (task_id, created_at, id);

CREATE INDEX ix_integration_slots__holder_attempt_id
    ON skm_execution.integration_slots USING btree (holder_attempt_id)
    WHERE (holder_attempt_id IS NOT NULL);

CREATE INDEX ix_budget_reservations__step_id_reserved
    ON skm_execution.budget_reservations USING btree (step_id, created_at, id)
    WHERE ((state = 'reserved'::text) AND (step_id IS NOT NULL));

CREATE INDEX ix_result_carry_forwards__target_run_id_created_at
    ON skm_execution.result_carry_forwards USING btree (target_run_id, created_at, id);

CREATE INDEX ix_material_bindings__revision_id_entity_id
    ON skm_planning.material_bindings USING btree (revision_id, entity_id);

CREATE INDEX ix_runs__active_created_at_id
    ON skm_execution.runs USING btree (created_at, id)
    WHERE (status <> ALL (ARRAY['succeeded'::text, 'failed'::text, 'cancelled'::text]));

CREATE INDEX ix_runs__revision_id_active_audit
    ON skm_execution.runs USING btree (revision_id)
    WHERE ((kind = 'readiness_audit'::text) AND (status <> ALL (ARRAY['succeeded'::text, 'failed'::text, 'cancelled'::text])));

CREATE INDEX ix_assignments__available_at_id
    ON skm_execution.assignments USING btree (available_at, id)
    WHERE (state = 'available'::text);

CREATE INDEX ix_assignments__workspace_available
    ON skm_execution.assignments USING btree (workspace_id, available_at, priority, id)
    WHERE (state = 'available'::text);

CREATE INDEX ix_execution_environments__removable
    ON skm_execution.execution_environments USING btree (host_id, COALESCE(discarded_at, created_at), id)
    WHERE (state = 'discarded'::text);

DROP INDEX skm_execution.ix_autopilot_states__active;

CREATE INDEX ix_autopilot_states__active
    ON skm_execution.autopilot_states USING btree (updated_at, project_id)
    WHERE (state = ANY (ARRAY['running'::text, 'paused'::text, 'draining'::text]));

CREATE INDEX ix_outbox__claim_due
    ON skm_core.outbox USING btree (destination COLLATE "C", available_at, id)
    WHERE (state = ANY (ARRAY['pending'::text, 'failed'::text]));

CREATE INDEX ix_outbox__dead_id_text
    ON skm_core.outbox USING btree ((id::text))
    WHERE (state = 'dead'::text);

CREATE INDEX ix_workers__live_heartbeat_due
    ON skm_workspace.workers USING btree (COALESCE(last_heartbeat_at, registered_at), id)
    WHERE (state = ANY (ARRAY['online'::text, 'draining'::text]));

CREATE INDEX ix_vault_notes__project_id_created_at
    ON skm_exports.vault_notes USING btree (project_id, created_at, id);

CREATE INDEX ix_vault_notes__pending_cutoff
    ON skm_exports.vault_notes USING btree (COALESCE(requeued_at, created_at), id)
    WHERE (state = 'pending'::text);

CREATE INDEX ix_vault_notes__purge_cutoff
    ON skm_exports.vault_notes USING btree (COALESCE(requeued_at, created_at), id)
    WHERE (state = ANY (ARRAY['written'::text, 'expired'::text, 'dropped'::text]));

CREATE INDEX ix_lessons__scope_state_updated
    ON skm_knowledge.lessons USING btree (scope_id, state, updated_at DESC, id DESC);

CREATE INDEX ix_memory_entries__scope_created_at
    ON skm_knowledge.memory_entries USING btree (scope_kind, scope_id, created_at DESC, id DESC);

CREATE INDEX ix_runs__project_id_created_at_id
    ON skm_execution.runs USING btree (project_id, created_at DESC, id DESC);

CREATE INDEX ix_decision_requests__run_id_created_at_id
    ON skm_execution.decision_requests USING btree (run_id, created_at DESC, id DESC);

CREATE INDEX ix_execution_environments__host_id_created_at_id
    ON skm_execution.execution_environments USING btree (host_id, created_at, id);

CREATE INDEX ix_plans__workspace_project_updated_at_id
    ON skm_planning.plans USING btree (workspace_id, project_id, updated_at DESC, id DESC)
    WHERE (purpose = 'standard'::text);

CREATE INDEX ix_candidates__scope_updated_at_id
    ON skm_learning.candidates USING btree (scope_id, updated_at DESC, id DESC);

CREATE INDEX ix_files__workspace_created_at_id
    ON skm_artifacts.files USING btree (workspace_id, created_at DESC, id DESC);

CREATE INDEX ix_external_sources__workspace_project_id
    ON skm_context.external_sources USING btree (workspace_id, project_id, id);
