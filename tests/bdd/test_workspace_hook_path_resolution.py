from __future__ import annotations

import os
import json
import shutil
import stat
import subprocess
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import pytest
from pytest_bdd import given, scenarios, then, when

PROJECT_ROOT = Path(__file__).resolve().parents[2]
INSTALLER = PROJECT_ROOT / ".github" / "hooks" / "install-hooks.ps1"
HOOK_SCRIPTS = PROJECT_ROOT / ".github" / "hooks" / "scripts"
REPOSITORY_NAMES = (
    "⊕Workspace",
    "∞Life",
    "❤Music",
    "⟨ψ⟩Quantum",
    "👁AI-Manifest",
    "ΣCapital",
)
scenarios("workspace_hook_path_resolution.feature")


@pytest.fixture
def hook_case() -> dict[str, Any]:
    return {}


def _git(repo_path: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_path), *arguments],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _make_checkout(
    root: Path,
    *,
    hooks_directory: str = "directory",
    copy_hooks: bool = False,
    previous_config: str | None = None,
) -> dict[str, Any]:
    root.mkdir(parents=True, exist_ok=True)
    projects_root = root / "relocated-projects"
    projects_root.mkdir()
    workspace_root = projects_root / "⊕Workspace"
    hooks_root = workspace_root / ".github" / "hooks"
    hooks_root.mkdir(parents=True)
    installer_copy = hooks_root / "install-hooks.ps1"
    source = INSTALLER.read_text(encoding="utf-8")

    repo_paths = {"⊕Workspace": workspace_root}
    for name in REPOSITORY_NAMES:
        repo_paths.setdefault(name, projects_root / name)
        source = source.replace(f'Path = "f:\\{name}"', f'Path = "{repo_paths[name]}"')
    installer_copy.write_text(source, encoding="utf-8")

    visibility_source = PROJECT_ROOT / "src" / "config" / "repo_visibility.json"
    visibility_config = json.loads(visibility_source.read_text(encoding="utf-8"))
    config_directory = workspace_root / "src" / "config"
    config_directory.mkdir(parents=True)
    (config_directory / "repo_visibility.json").write_text(
        json.dumps(visibility_config), encoding="utf-8"
    )
    for repo_path in repo_paths.values():
        repo_path.mkdir(parents=True, exist_ok=True)
        (repo_path / "AGENT_STARTUP.md").write_text("relocated fixture\n", encoding="utf-8")

    canonical_hooks = hooks_root / "scripts"
    if hooks_directory == "directory":
        canonical_hooks.mkdir()
        if copy_hooks:
            shutil.copytree(HOOK_SCRIPTS, canonical_hooks, dirs_exist_ok=True)
    elif hooks_directory == "file":
        canonical_hooks.write_text("not a directory", encoding="utf-8")

    repositories = repo_paths
    repo_config_by_project = {
        entry["project"]: entry for entry in visibility_config["repos"].values()
    }
    for project_name, repo_path in repositories.items():
        repo_path.mkdir(parents=True, exist_ok=True)
        _git(repo_path, "init", "--quiet")
        repo_config = repo_config_by_project[project_name]
        _git(
            repo_path,
            "config",
            "--local",
            "remote.origin.url",
            f"https://github.com/{repo_config['github_slug']}.git",
        )
        if previous_config is not None:
            _git(repo_path, "config", "--local", "core.hooksPath", previous_config)
        elif repo_config["visibility"] == "private":
            private_hooks = repo_path / "private-hooks"
            private_hooks.mkdir()
            if copy_hooks:
                shutil.copytree(HOOK_SCRIPTS, private_hooks, dirs_exist_ok=True)
            else:
                private_pre_push = private_hooks / "pre-push"
                private_pre_push.write_text(
                    "#!/bin/sh\necho 'private pre-push guard invoked'\nexit 1\n",
                    encoding="utf-8",
                )
                if os.name != "nt":
                    private_pre_push.chmod(0o755)
            _git(repo_path, "config", "--local", "core.hooksPath", "private-hooks")

    public_repositories = {
        project_name: repo_path
        for project_name, repo_path in repositories.items()
        if repo_config_by_project[project_name]["visibility"] == "public"
    }
    private_repositories = {
        project_name: repo_path
        for project_name, repo_path in repositories.items()
        if repo_config_by_project[project_name]["visibility"] == "private"
    }

    return {
        "workspace_root": workspace_root,
        "canonical_hooks": canonical_hooks,
        "installer": installer_copy,
        "repositories": repositories,
        "public_repositories": public_repositories,
        "private_repositories": private_repositories,
        "previous_config": previous_config,
    }


def _powershell() -> str:
    executable = shutil.which("pwsh") or shutil.which("powershell")
    if executable is None:
        pytest.skip("PowerShell is required to exercise install-hooks.ps1")
    return executable


def _run_installer(case: dict[str, Any]) -> subprocess.CompletedProcess[str]:
    installer_path = str(case["installer"]).replace("'", "''")
    command = (
        "$OutputEncoding = [System.Text.Encoding]::UTF8; "
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        f"& '{installer_path}'"
    )
    environment = case.get("environment")
    return subprocess.run(
        [_powershell(), "-NoLogo", "-NoProfile", "-Command", command],
        cwd=case["workspace_root"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=environment,
    )


def _configured_hooks(repo_path: Path) -> str | None:
    result = subprocess.run(
        ["git", "-C", str(repo_path), "config", "--local", "--get", "core.hooksPath"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result.stdout.strip() if result.returncode == 0 else None


def _effective_hooks(repo_path: Path) -> str | None:
    result = subprocess.run(
        ["git", "-C", str(repo_path), "config", "--path", "--get", "core.hooksPath"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result.stdout.strip() if result.returncode == 0 else None


@given(
    "a valid Workspace checkout with the canonical hook directory and six intended repositories",
    target_fixture="hook_case",
)
def valid_workspace_checkout(tmp_path: Path) -> dict[str, Any]:
    return _make_checkout(tmp_path / "valid")


@when("the hook installer runs for a valid checkout")
def run_hook_installer(hook_case: dict[str, Any]) -> None:
    hook_case["run"] = _run_installer(hook_case)


@then("public repositories use the canonical hook directory and private hooks are preserved")
def public_repositories_use_canonical_private_hooks_are_preserved(
    hook_case: dict[str, Any],
) -> None:
    run = hook_case["run"]
    assert run.returncode == 0, run.stdout + run.stderr
    expected = str(hook_case["canonical_hooks"].resolve())
    assert len(hook_case["public_repositories"]) == 4
    assert len(hook_case["private_repositories"]) == 2
    for repo_path in hook_case["public_repositories"].values():
        configured = _configured_hooks(repo_path)
        assert configured is not None
        assert Path(configured).resolve() == Path(expected)
        assert Path(configured).is_dir()
    for repo_path in hook_case["private_repositories"].values():
        assert _configured_hooks(repo_path) == "private-hooks"
    for repo_name, repo_path in hook_case["repositories"].items():
        expected_command = (
            f'{repo_name}: git -C "{repo_path.resolve()}" config core.hooksPath'
        )
        assert expected_command in run.stdout
    for repo_path in hook_case["private_repositories"].values():
        assert (repo_path / "private-hooks" / "pre-push").is_file()


def test_installer_resolves_canonical_roots_from_nested_workspace_worktree(
    tmp_path: Path,
) -> None:
    case = _make_checkout(tmp_path / "nested-worktree")
    workspace_root = case["workspace_root"]
    (case["canonical_hooks"] / "pre-commit").write_text(
        "#!/bin/sh\nexit 0\n", encoding="utf-8"
    )
    _git(workspace_root, "config", "user.name", "Workspace test")
    _git(workspace_root, "config", "user.email", "workspace-test@example.invalid")
    _git(
        workspace_root,
        "add",
        "--",
        "AGENT_STARTUP.md",
        ".github/hooks/install-hooks.ps1",
        ".github/hooks/scripts/pre-commit",
        "src/config/repo_visibility.json",
    )
    _git(workspace_root, "commit", "--quiet", "-m", "test fixture")

    worktree_root = workspace_root / ".worktrees" / "workspace-feature"
    worktree_root.parent.mkdir()
    _git(
        workspace_root,
        "worktree",
        "add",
        "--quiet",
        "-b",
        "workspace-feature",
        str(worktree_root),
    )
    case["workspace_root"] = worktree_root
    case["installer"] = worktree_root / ".github" / "hooks" / "install-hooks.ps1"

    run = _run_installer(case)

    assert run.returncode == 0, run.stdout + run.stderr
    expected = str(case["canonical_hooks"].resolve())
    for repo_path in case["public_repositories"].values():
        configured = _configured_hooks(repo_path)
        assert configured is not None
        assert Path(configured).resolve() == Path(expected)
    for repo_path in case["private_repositories"].values():
        assert _configured_hooks(repo_path) == "private-hooks"


def test_installer_rejects_private_repo_reclassified_as_public(
    tmp_path: Path,
) -> None:
    case = _make_checkout(tmp_path / "private-reclassification")
    config_path = case["workspace_root"] / "src" / "config" / "repo_visibility.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    life_config = next(
        repo for repo in config["repos"].values() if repo["project"] == "∞Life"
    )
    life_config["visibility"] = "public"
    config_path.write_text(json.dumps(config), encoding="utf-8")

    run = _run_installer(case)

    assert run.returncode != 0, run.stdout + run.stderr
    for repo_path in case["public_repositories"].values():
        assert _configured_hooks(repo_path) is None
    for repo_path in case["private_repositories"].values():
        assert _configured_hooks(repo_path) == "private-hooks"


def test_private_pre_push_guards_execute_after_installer(tmp_path: Path) -> None:
    case = _make_checkout(tmp_path / "private-guard-execution")
    run = _run_installer(case)
    assert run.returncode == 0, run.stdout + run.stderr

    for repo_path in case["private_repositories"].values():
        remote_path = tmp_path / f"{repo_path.name}-bare.git"
        subprocess.run(
            ["git", "init", "--bare", "--quiet", str(remote_path)],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        _git(repo_path, "config", "user.name", "Workspace test")
        _git(repo_path, "config", "user.email", "workspace-test@example.invalid")
        _git(repo_path, "config", "remote.origin.url", str(remote_path))
        (repo_path / "sentinel.txt").write_text("fixture\n", encoding="utf-8")
        _git(repo_path, "add", "--", "sentinel.txt")
        _git(repo_path, "commit", "--quiet", "-m", "private hook fixture")
        push = subprocess.run(
            ["git", "-C", str(repo_path), "push", "origin", "HEAD:main"],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

        assert push.returncode != 0, push.stdout + push.stderr
        assert "private pre-push guard invoked" in push.stdout + push.stderr


def test_installer_rejects_replaced_canonical_repository_mapping(
    tmp_path: Path,
) -> None:
    case = _make_checkout(tmp_path / "replaced-repository-mapping")
    config_path = case["workspace_root"] / "src" / "config" / "repo_visibility.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["repos"].pop("Capital")
    config["repos"]["Extra"] = {
        "project": "Extra",
        "github_slug": "tylerdrakemusic/extra",
        "visibility": "public",
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")

    extra_repository = case["workspace_root"].parent / "Extra"
    extra_repository.mkdir()
    (extra_repository / "AGENT_STARTUP.md").write_text(
        "extra fixture\n", encoding="utf-8"
    )
    _git(extra_repository, "init", "--quiet")
    _git(
        extra_repository,
        "config",
        "--local",
        "remote.origin.url",
        "https://github.com/tylerdrakemusic/extra.git",
    )

    run = _run_installer(case)

    assert run.returncode != 0, run.stdout + run.stderr
    assert "canonical repository mapping" in run.stdout.lower()
    for repo_path in case["public_repositories"].values():
        assert _configured_hooks(repo_path) is None
    for repo_path in case["private_repositories"].values():
        assert _configured_hooks(repo_path) == "private-hooks"


def test_installer_rejects_project_path_outside_discovered_root(
    tmp_path: Path,
) -> None:
    case = _make_checkout(tmp_path / "path-traversal")
    config_path = case["workspace_root"] / "src" / "config" / "repo_visibility.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    life_config = next(
        repo for repo in config["repos"].values() if repo["project"] == "∞Life"
    )
    life_config["project"] = "../outside"
    config_path.write_text(json.dumps(config), encoding="utf-8")

    outside_root = case["workspace_root"].parent.parent / "outside"
    outside_root.mkdir()
    (outside_root / "AGENT_STARTUP.md").write_text("outside fixture\n", encoding="utf-8")
    _git(outside_root, "init", "--quiet")
    _git(
        outside_root,
        "config",
        "--local",
        "remote.origin.url",
        "https://github.com/tylerdrakemusic/Life.git",
    )
    outside_hooks = outside_root / "private-hooks"
    outside_hooks.mkdir()
    (outside_hooks / "pre-push").write_text(
        "#!/bin/sh\nexit 1\n", encoding="utf-8"
    )
    _git(outside_root, "config", "--local", "core.hooksPath", "private-hooks")

    run = _run_installer(case)

    assert run.returncode != 0, run.stdout + run.stderr
    assert _configured_hooks(outside_root) == "private-hooks"


def test_installer_rejects_noncanonical_life_alias_before_hook_changes(
    tmp_path: Path,
) -> None:
    case = _make_checkout(tmp_path / "junction-repository")
    config_path = case["workspace_root"] / "src" / "config" / "repo_visibility.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    life_config = next(
        repo for repo in config["repos"].values() if repo["project"] == "∞Life"
    )
    life_config["project"] = "life-link"
    config_path.write_text(json.dumps(config), encoding="utf-8")

    projects_root = case["workspace_root"].parent
    alias_root = projects_root / "life-link"
    alias_root.mkdir()
    (alias_root / "AGENT_STARTUP.md").write_text("Life alias fixture\n", encoding="utf-8")
    _git(alias_root, "init", "--quiet")
    _git(
        alias_root,
        "config",
        "--local",
        "remote.origin.url",
        "https://github.com/tylerdrakemusic/Life.git",
    )
    alias_hooks = alias_root / "private-hooks"
    alias_hooks.mkdir()
    alias_pre_push = alias_hooks / "pre-push"
    alias_pre_push.write_text(
        "#!/bin/sh\nexit 1\n", encoding="utf-8"
    )
    if os.name != "nt":
        alias_pre_push.chmod(0o755)
    _git(alias_root, "config", "--local", "core.hooksPath", "private-hooks")

    run = _run_installer(case)

    assert run.returncode != 0, run.stdout + run.stderr
    assert "noncanonical repository mapping" in run.stdout.lower()
    for repo_path in case["public_repositories"].values():
        assert _configured_hooks(repo_path) is None
    for repo_path in case["private_repositories"].values():
        assert _configured_hooks(repo_path) == "private-hooks"


@pytest.mark.skipif(os.name != "nt", reason="Windows junction creation uses cmd and mklink")
def test_installer_rejects_reparse_canonical_hook_directory(
    tmp_path: Path,
) -> None:
    case = _make_checkout(tmp_path / "hook-directory-junction")
    case["canonical_hooks"].rmdir()
    outside_hooks = tmp_path / "outside-hooks"
    outside_hooks.mkdir()
    (outside_hooks / "pre-commit").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    link_run = subprocess.run(
        [
            "cmd",
            "/c",
            "mklink",
            "/J",
            str(case["canonical_hooks"]),
            str(outside_hooks),
        ],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if link_run.returncode != 0:
        pytest.skip(f"Windows directory junction unavailable: {link_run.stderr}")
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if not case["canonical_hooks"].lstat().st_file_attributes & reparse_flag:
        pytest.skip("Created hook-directory alias is not a Windows reparse point")

    run = _run_installer(case)

    assert run.returncode != 0, run.stdout + run.stderr
    assert "canonical hook directory is a reparse point" in run.stdout.lower()
    for repo_path in case["public_repositories"].values():
        assert _configured_hooks(repo_path) is None
    for repo_path in case["private_repositories"].values():
        assert _configured_hooks(repo_path) == "private-hooks"


@pytest.mark.skipif(os.name != "nt", reason="Windows junction creation uses cmd and mklink")
def test_installer_rejects_repository_junction_before_public_hook_changes(
    tmp_path: Path,
) -> None:
    case = _make_checkout(tmp_path / "junction-repository")
    projects_root = case["workspace_root"].parent
    life_root = case["private_repositories"]["∞Life"]
    shutil.rmtree(life_root)
    outside_root = tmp_path / "outside-life"
    outside_root.mkdir()
    (outside_root / "AGENT_STARTUP.md").write_text("outside fixture\n", encoding="utf-8")
    _git(outside_root, "init", "--quiet")
    _git(
        outside_root,
        "config",
        "--local",
        "remote.origin.url",
        "https://github.com/tylerdrakemusic/Life.git",
    )
    outside_hooks = outside_root / "private-hooks"
    outside_hooks.mkdir()
    (outside_hooks / "pre-push").write_text(
        "#!/bin/sh\nexit 1\n", encoding="utf-8"
    )
    _git(outside_root, "config", "--local", "core.hooksPath", "private-hooks")
    junction = projects_root / "∞Life"
    link_run = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(outside_root)],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if link_run.returncode != 0:
        pytest.skip(f"Windows directory junction unavailable: {link_run.stderr}")
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if not junction.lstat().st_file_attributes & reparse_flag:
        pytest.skip("Created directory alias is not a Windows reparse point")

    run = _run_installer(case)

    assert run.returncode != 0, run.stdout + run.stderr
    assert "[FAIL] Repository root is a reparse point" in run.stdout
    for repo_path in case["public_repositories"].values():
        assert _configured_hooks(repo_path) is None
    assert _configured_hooks(junction) == "private-hooks"


def test_missing_private_pre_push_guard_fails_before_public_hook_changes(
    tmp_path: Path,
) -> None:
    case = _make_checkout(tmp_path / "missing-private-guard")
    capital_repository = case["private_repositories"]["ΣCapital"]
    (capital_repository / "private-hooks" / "pre-push").unlink()

    run = _run_installer(case)

    assert run.returncode != 0, run.stdout + run.stderr
    for repo_path in case["public_repositories"].values():
        assert _configured_hooks(repo_path) is None
    for repo_path in case["private_repositories"].values():
        assert _configured_hooks(repo_path) == "private-hooks"


@pytest.mark.parametrize("configuration_scope", ("global", "system", "command"))
def test_non_local_pre_push_hook_cannot_substitute_for_private_repo_guard(
    tmp_path: Path, configuration_scope: str
) -> None:
    case = _make_checkout(tmp_path / f"{configuration_scope}-private-hook-override")
    capital_repository = case["private_repositories"]["ΣCapital"]
    _git(capital_repository, "config", "--local", "--unset-all", "core.hooksPath")
    (capital_repository / "private-hooks" / "pre-push").unlink()

    global_hooks = tmp_path / "global-hooks"
    global_hooks.mkdir()
    (global_hooks / "pre-push").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    environment = os.environ.copy()
    for name in tuple(environment):
        if name.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
            environment.pop(name)
    environment.pop("GIT_CONFIG_COUNT", None)
    environment.pop("GIT_CONFIG_NOSYSTEM", None)
    environment.pop("GIT_CONFIG_PARAMETERS", None)
    for scope in ("global", "system"):
        config_path = tmp_path / f"{scope}.gitconfig"
        config_path.write_text("", encoding="utf-8")
        environment[f"GIT_CONFIG_{scope.upper()}"] = str(config_path)
        if configuration_scope == scope:
            subprocess.run(
                ["git", "config", "--file", str(config_path), "core.hooksPath", str(global_hooks)],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
    if configuration_scope == "command":
        environment["GIT_CONFIG_COUNT"] = "1"
        environment["GIT_CONFIG_KEY_0"] = "core.hooksPath"
        environment["GIT_CONFIG_VALUE_0"] = str(global_hooks)
    case["environment"] = environment

    run = _run_installer(case)

    assert run.returncode != 0, run.stdout + run.stderr
    assert "private repo pre-push guard preflight failed" in run.stdout.lower()
    for repo_path in case["public_repositories"].values():
        assert _configured_hooks(repo_path) is None


def test_worktree_hook_override_blocks_silent_shared_hook_installation(
    tmp_path: Path,
) -> None:
    case = _make_checkout(tmp_path / "worktree-hooks-override")
    music_repository = case["public_repositories"]["❤Music"]
    worktree_hooks = tmp_path / "worktree-only-hooks"
    worktree_hooks.mkdir()
    _git(music_repository, "config", "--local", "extensions.worktreeConfig", "true")
    _git(
        music_repository,
        "config",
        "--worktree",
        "core.hooksPath",
        str(worktree_hooks),
    )

    run = _run_installer(case)

    assert run.returncode != 0, run.stdout + run.stderr
    assert _configured_hooks(music_repository) is None
    assert _effective_hooks(music_repository) == str(worktree_hooks)
    for repo_path in case["public_repositories"].values():
        assert _configured_hooks(repo_path) is None
    for repo_path in case["private_repositories"].values():
        assert _configured_hooks(repo_path) == "private-hooks"


def test_private_worktree_override_without_guard_blocks_public_writes(
    tmp_path: Path,
) -> None:
    case = _make_checkout(tmp_path / "private-worktree-hooks-override")
    life_repository = case["private_repositories"]["∞Life"]
    worktree_hooks = tmp_path / "unprotected-worktree-hooks"
    worktree_hooks.mkdir()
    _git(life_repository, "config", "--local", "extensions.worktreeConfig", "true")
    _git(
        life_repository,
        "config",
        "--worktree",
        "core.hooksPath",
        str(worktree_hooks),
    )

    run = _run_installer(case)

    assert run.returncode != 0, run.stdout + run.stderr
    assert "private repo pre-push guard preflight failed" in run.stdout.lower()
    assert _effective_hooks(life_repository) == str(worktree_hooks)
    for repo_path in case["public_repositories"].values():
        assert _configured_hooks(repo_path) is None
    assert _configured_hooks(life_repository) == "private-hooks"
    assert _configured_hooks(case["private_repositories"]["ΣCapital"]) == "private-hooks"


def test_late_public_hook_write_failure_rolls_back_earlier_repositories(
    tmp_path: Path,
) -> None:
    case = _make_checkout(tmp_path / "late-public-write-failure")
    git_executable = shutil.which("git")
    assert git_executable is not None
    shim_directory = tmp_path / "git-shim"
    shim_directory.mkdir()
    for repo_path in case["public_repositories"].values():
        _git(repo_path, "config", "--local", "core.hooksPath", "prior-public-hooks")
    if os.name == "nt":
        shim_path = shim_directory / "git.cmd"
        shim_path.write_text(
            "@echo off\r\n"
            "if /I \"%~3\"==\"config\" if /I \"%~2\"==\"%FAIL_GIT_REPO%\" (\r\n"
            "  if /I \"%~4\"==\"core.hooksPath\" exit /b 1\r\n"
            "  if /I \"%~5\"==\"--replace-all\" if /I \"%~6\"==\"core.hooksPath\" exit /b 1\r\n"
            ")\r\n"
            "\"%REAL_GIT_EXE%\" %*\r\n",
            encoding="utf-8",
        )
    else:
        shim_path = shim_directory / "git"
        shim_path.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "-C" ] && [ "$2" = "$FAIL_GIT_REPO" ] && '
            '[ "$3" = "config" ] && [ "$4" = "--local" ] && '
            '[ "$5" = "--replace-all" ] && [ "$6" = "core.hooksPath" ]; then\n'
            "  exit 1\n"
            "fi\n"
            'exec "$REAL_GIT_EXE" "$@"\n',
            encoding="utf-8",
        )
        shim_path.chmod(0o755)
    case["environment"] = os.environ.copy()
    case["environment"]["PATH"] = str(shim_directory) + os.pathsep + os.environ["PATH"]
    case["environment"]["REAL_GIT_EXE"] = git_executable
    case["environment"]["FAIL_GIT_REPO"] = str(
        case["public_repositories"]["⊕Workspace"]
    )

    run = _run_installer(case)

    assert run.returncode != 0, run.stdout + run.stderr
    for repo_path in case["public_repositories"].values():
        assert _configured_hooks(repo_path) == "prior-public-hooks"
    for repo_path in case["private_repositories"].values():
        assert _configured_hooks(repo_path) == "private-hooks"


@given(
    "the canonical hook directory is missing or is not a directory",
    target_fixture="hook_case",
)
def invalid_canonical_hooks(tmp_path: Path) -> dict[str, Any]:
    return {
        "cases": [
            _make_checkout(
                tmp_path / "missing", hooks_directory="missing", previous_config="old-hooks"
            ),
            _make_checkout(tmp_path / "file", hooks_directory="file", previous_config="old-hooks"),
        ]
    }


@when("the hook installer runs with an invalid canonical directory")
def run_installer_for_invalid_paths(hook_case: dict[str, Any]) -> None:
    hook_case["runs"] = [_run_installer(case) for case in hook_case["cases"]]


@then("it fails without changing any repository hook configuration")
def invalid_hooks_fail_before_configuration_changes(hook_case: dict[str, Any]) -> None:
    assert len(hook_case["runs"]) == 2
    for case, run in zip(hook_case["cases"], hook_case["runs"], strict=True):
        assert run.returncode != 0, run.stdout + run.stderr
        for repo_path in case["repositories"].values():
            assert _configured_hooks(repo_path) == case["previous_config"]


@given(
    "the shared pre-commit hook is installed for public repositories and local private hooks are preserved",
    target_fixture="hook_case",
)
def installed_canonical_hook(tmp_path: Path) -> dict[str, Any]:
    case = _make_checkout(tmp_path / "installed", copy_hooks=True)
    canonical_path = str(case["canonical_hooks"].resolve())
    for repo_path in case["public_repositories"].values():
        _git(repo_path, "config", "--local", "core.hooksPath", canonical_path)
    case["bash"] = _bash()
    return case


def _bash() -> str:
    if os.name == "nt":
        git_executable = shutil.which("git")
        if git_executable:
            git_bash = Path(git_executable).resolve().parent.parent / "bin" / "bash.exe"
            if git_bash.is_file():
                return str(git_bash)
    executable = shutil.which("bash")
    if executable is None:
        pytest.skip("Bash is required to exercise the pre-commit hook")
    return executable


def _git_bash_path(path: Path) -> str:
    resolved = path.resolve()
    if not resolved.drive:
        return resolved.as_posix()
    drive = resolved.drive[0].lower()
    return f"/{drive}/" + "/".join(resolved.parts[1:])


@pytest.mark.parametrize(
    ("resolved_path", "expected"),
    [
        (PurePosixPath("/home/runner/hooks/pre-commit"), "/home/runner/hooks/pre-commit"),
        (PureWindowsPath("F:\\workspace\\hooks\\pre-commit"), "/f/workspace/hooks/pre-commit"),
    ],
)
def test_git_bash_path_converts_windows_and_posix_paths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    resolved_path: PurePosixPath | PureWindowsPath,
    expected: str,
) -> None:
    monkeypatch.setattr(Path, "resolve", lambda _: resolved_path)

    assert _git_bash_path(tmp_path / "pre-commit") == expected


def test_precommit_entrypoint_is_tracked_executable() -> None:
    result = subprocess.run(
        [
            "git",
            "-C",
            str(PROJECT_ROOT),
            "ls-files",
            "--stage",
            "--",
            ".github/hooks/scripts/pre-commit",
        ],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )

    assert result.stdout.startswith("100755 "), result.stdout


@when("the installed pre-commit hook processes staged violations")
def run_existing_safeguards(hook_case: dict[str, Any]) -> None:
    scenarios = (
        ("⊕Workspace", ".worktrees/blocked.txt", "blocked", "worktree-guard"),
        ("❤Music", "credential.txt", "api_key = " + "A" * 20, "secret-scan"),
        ("∞Life", "data/genomics/blocked.txt", "blocked", "health-data-audit"),
    )
    hook_case["safeguard_runs"] = []
    for repo_name, staged_name, content, expected_check in scenarios:
        repo_path = hook_case["repositories"][repo_name]
        configured_hooks = _configured_hooks(repo_path)
        hook_path = (
            Path(configured_hooks)
            if configured_hooks and Path(configured_hooks).is_absolute()
            else repo_path / (configured_hooks or _git(repo_path, "rev-parse", "--git-path", "hooks").stdout.strip())
        )
        staged_path = repo_path / staged_name
        staged_path.parent.mkdir(parents=True, exist_ok=True)
        staged_path.write_text(content, encoding="utf-8")
        _git(repo_path, "add", "--", staged_name)
        run = subprocess.run(
            [
                hook_case["bash"],
                "-c",
                'exec "$@"',
                "pre-commit-test",
                _git_bash_path(hook_path / "pre-commit"),
            ],
            cwd=repo_path,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        hook_case["safeguard_runs"].append((expected_check, run))


@then("each existing safeguard rejects its matching violation")
def safeguards_reject_matching_violations(hook_case: dict[str, Any]) -> None:
    runs = hook_case["safeguard_runs"]
    assert len(runs) == 3
    for expected_check, run in runs:
        assert run.returncode != 0, run.stdout + run.stderr
        assert expected_check in run.stdout + run.stderr
