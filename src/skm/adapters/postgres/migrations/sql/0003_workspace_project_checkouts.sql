-- A project can select its own checkout of a repository on the same host.
-- Legacy unscoped bindings remain the fallback for projects without a specific binding.
ALTER TABLE skm_workspace.checkout_bindings ADD COLUMN project_id uuid;
ALTER TABLE skm_workspace.checkout_bindings
    ADD CONSTRAINT fk_checkout_bindings__project
    FOREIGN KEY (workspace_id, project_id) REFERENCES skm_workspace.projects (workspace_id, id)
    ON DELETE RESTRICT;
DROP INDEX skm_workspace.uq_checkout_bindings__host_id_repository_id_live;
CREATE UNIQUE INDEX uq_checkout_bindings__host_repo_project_live
    ON skm_workspace.checkout_bindings (host_id, repository_id, project_id) NULLS NOT DISTINCT
    WHERE state <> 'removed';
