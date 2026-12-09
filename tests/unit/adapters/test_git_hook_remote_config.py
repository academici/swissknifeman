"""Remote metadata must not change the Git transport policy."""

from skm.adapters.git.hook_git_read import _network_config_allowed


def test_github_cli_remote_metadata_is_allowed_without_admitting_transport_overrides() -> None:
    entries = [
        ("remote.origin.url", "https://github.com/example/project.git"),
        ("remote.origin.gh-resolved", "base"),
    ]
    assert _network_config_allowed(entries, "origin", fetch=True, no_recurse=False)
    assert not _network_config_allowed(
        [*entries, ("remote.origin.uploadpack", "custom-helper")], "origin", fetch=True, no_recurse=False
    )
