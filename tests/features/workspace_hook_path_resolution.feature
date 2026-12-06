Feature: Workspace hook installation discovers the checkout and preserves private hooks

  Scenario: A relocated checkout configures public repositories and preserves private hooks
    Given a valid Workspace checkout with the canonical hook directory and six intended repositories
    When the hook installer runs for a valid checkout
    Then public repositories use the canonical hook directory and private hooks are preserved

  Scenario: A missing or invalid canonical hook directory fails before configuration changes
    Given the canonical hook directory is missing or is not a directory
    When the hook installer runs with an invalid canonical directory
    Then it fails without changing any repository hook configuration

  Scenario: Installed pre-commit hooks retain worktree, secret, and private-data checks
    Given the shared pre-commit hook is installed for public repositories and local private hooks are preserved
    When the installed pre-commit hook processes staged violations
    Then each existing safeguard rejects its matching violation