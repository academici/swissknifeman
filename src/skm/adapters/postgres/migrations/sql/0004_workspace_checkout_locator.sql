-- A checkout has one marker and one set of client hooks. Keep one live binding
-- for a locator of this repository, even when two projects bind it concurrently.
-- The fixed-size key also supports the full 4096-character locator contract.
CREATE UNIQUE INDEX uq_checkout_bindings__host_repo_locator_live
    ON skm_workspace.checkout_bindings (host_id, repository_id, md5(local_locator))
    WHERE state <> 'removed';
