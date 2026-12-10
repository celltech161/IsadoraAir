"""Resolve an optional historical release for the contract tests."""


def optional_release_commit(git, checkout_root, manifest_path, commits):
    if len(commits) > 1:
        raise AssertionError(f"{manifest_path} was introduced more than once: {commits!r}")
    if commits:
        return commits[0]
    if git("ls-tree", "--name-only", "HEAD", "--", manifest_path) or (checkout_root / manifest_path).exists():
        raise AssertionError(
            f"{manifest_path} exists, but no commit introduces it in HEAD history"
        )
    return None
