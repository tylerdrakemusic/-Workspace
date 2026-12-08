#!/usr/bin/env pwsh
# install-hooks.ps1 — Set core.hooksPath in all 6 workspace repos
# FR-20260513-hooks-setup
#
# Usage: pwsh -File .github\hooks\install-hooks.ps1 (from the Workspace checkout)
#
# Resolves the canonical .github/hooks/scripts directory from this checkout
# and sets core.hooksPath in the six intended workspace repos.

$ErrorActionPreference = "Stop"

$WORKTREE_ROOT = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..\..")).Path
$gitCommonDirValue = & git -C $WORKTREE_ROOT rev-parse --git-common-dir 2>$null
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($gitCommonDirValue)) {
    Write-Host "[FAIL] Could not resolve the canonical Workspace Git directory from this checkout." -ForegroundColor Red
    exit 1
}
$gitCommonDirPath = ([string]$gitCommonDirValue).Trim()
if (-not [System.IO.Path]::IsPathRooted($gitCommonDirPath)) {
    $gitCommonDirPath = Join-Path $WORKTREE_ROOT $gitCommonDirPath
}
try {
    $gitCommonDirPath = (Resolve-Path -LiteralPath $gitCommonDirPath).Path
    $WORKSPACE_ROOT = (Resolve-Path -LiteralPath (Join-Path $gitCommonDirPath "..")).Path
} catch {
    Write-Host "[FAIL] Could not resolve the canonical Workspace checkout root." -ForegroundColor Red
    exit 1
}
$CANONICAL_HOOKS_DIR = Join-Path $WORKSPACE_ROOT ".github\hooks\scripts"
if (-not (Test-Path -LiteralPath $CANONICAL_HOOKS_DIR -PathType Container)) {
    Write-Host "[FAIL] Canonical hook directory is missing or invalid: $CANONICAL_HOOKS_DIR" -ForegroundColor Red
    exit 1
}

$workspaceRootPrefix = $WORKSPACE_ROOT + [System.IO.Path]::DirectorySeparatorChar
$canonicalHooksResolvedPath = (Resolve-Path -LiteralPath $CANONICAL_HOOKS_DIR).Path
if (-not $canonicalHooksResolvedPath.StartsWith($workspaceRootPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
    Write-Host "[FAIL] Canonical hook directory resolves outside the Workspace root: $canonicalHooksResolvedPath" -ForegroundColor Red
    exit 1
}
foreach ($directoryPath in @(
    $CANONICAL_HOOKS_DIR,
    (Join-Path $WORKSPACE_ROOT ".github\hooks"),
    (Join-Path $WORKSPACE_ROOT ".github"),
    $WORKSPACE_ROOT
)) {
    $directoryAttributes = [System.IO.File]::GetAttributes($directoryPath)
    if ($directoryAttributes -band [System.IO.FileAttributes]::ReparsePoint) {
        Write-Host "[FAIL] Canonical hook directory is a reparse point: $directoryPath" -ForegroundColor Red
        exit 1
    }
}

$HOOKS_PATH = (Resolve-Path -LiteralPath $CANONICAL_HOOKS_DIR).Path.Replace("\", "/")

$VISIBILITY_CONFIG = Join-Path $WORKSPACE_ROOT "src\config\repo_visibility.json"
if (-not (Test-Path -LiteralPath $VISIBILITY_CONFIG -PathType Leaf)) {
    Write-Host "[FAIL] Repository visibility configuration is missing: $VISIBILITY_CONFIG" -ForegroundColor Red
    exit 1
}

try {
    $visibilityConfig = Get-Content -LiteralPath $VISIBILITY_CONFIG -Raw -Encoding UTF8 | ConvertFrom-Json
} catch {
    Write-Host "[FAIL] Repository visibility configuration is invalid: $VISIBILITY_CONFIG" -ForegroundColor Red
    exit 1
}
if (-not $visibilityConfig.repos) {
    Write-Host "[FAIL] Repository visibility configuration has no repositories." -ForegroundColor Red
    exit 1
}
if (@($visibilityConfig.repos.PSObject.Properties).Count -ne 6) {
    Write-Host "[FAIL] Expected six repository visibility entries; configuration is incomplete or unexpected." -ForegroundColor Red
    exit 1
}

$expectedRepositoryMapping = @{
    "∞Life" = [PSCustomObject]@{ Slug = "tylerdrakemusic/life"; Visibility = "private" }
    "❤Music" = [PSCustomObject]@{ Slug = "tylerdrakemusic/music"; Visibility = "public" }
    "⟨ψ⟩Quantum" = [PSCustomObject]@{ Slug = "tylerdrakemusic/quantum"; Visibility = "public" }
    "👁AI-Manifest" = [PSCustomObject]@{ Slug = "tylerdrakemusic/ai-manifest"; Visibility = "public" }
    "⊕Workspace" = [PSCustomObject]@{ Slug = "tylerdrakemusic/-workspace"; Visibility = "public" }
    "ΣCapital" = [PSCustomObject]@{ Slug = "tylerdrakemusic/capital"; Visibility = "private" }
}

$protectedPrivateSlugs = @("tylerdrakemusic/life", "tylerdrakemusic/capital")

function Get-GitHubSlug {
    param([Parameter(Mandatory)][string]$RepositoryPath)

    $remote = & git -C $RepositoryPath config --get remote.origin.url 2>$null
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($remote)) {
        return $null
    }

    $normalizedRemote = ([string]$remote).Trim() -replace '\.git$', ''
    if ($normalizedRemote -match '^(?:(?:https?|ssh)://)?(?:[^@]+@)?github\.com[:/](?<slug>[^/]+/[^/]+)$') {
        return $Matches.slug.ToLowerInvariant()
    }
    return $null
}

$repositorySearchRoot = Split-Path -Parent $WORKSPACE_ROOT
$repositorySearchRoot = (Resolve-Path -LiteralPath $repositorySearchRoot).Path
$repos = @()
$configuredSlugs = @{}
$configuredPaths = @{}
$configuredProjects = @{}
foreach ($repoProperty in $visibilityConfig.repos.PSObject.Properties) {
    $repo = $repoProperty.Value
    $slug = ([string]$repo.github_slug).ToLowerInvariant()
    $projectName = [string]$repo.project
    $invalidProjectName = [string]::IsNullOrWhiteSpace($projectName) -or ($projectName -in @(".", "..")) -or ([System.IO.Path]::GetFileName($projectName) -ne $projectName)
    if (-not $slug -or $invalidProjectName -or $repo.visibility -notin @("public", "private")) {
        Write-Host "[FAIL] Repository visibility entry is incomplete or invalid: $($repoProperty.Name)" -ForegroundColor Red
        exit 1
    }
    if (-not $expectedRepositoryMapping.ContainsKey($projectName)) {
        Write-Host "[FAIL] Repository visibility config contains a noncanonical repository mapping: '$projectName'." -ForegroundColor Red
        exit 1
    }
    $expectedRepository = $expectedRepositoryMapping[$projectName]
    if ($slug -ne $expectedRepository.Slug -or $repo.visibility -ne $expectedRepository.Visibility) {
        Write-Host "[FAIL] Repository identity/visibility does not match the canonical mapping for '$projectName'." -ForegroundColor Red
        exit 1
    }
    if ($configuredProjects.ContainsKey($projectName)) {
        Write-Host "[FAIL] Duplicate canonical project entry: '$projectName'." -ForegroundColor Red
        exit 1
    }
    $configuredProjects[$projectName] = $true
    if ($configuredSlugs.ContainsKey($slug)) {
        Write-Host "[FAIL] Duplicate repository origin in visibility config: $slug" -ForegroundColor Red
        exit 1
    }
    $configuredSlugs[$slug] = $true
    $isProtectedPrivateRepo = $slug -in $protectedPrivateSlugs
    if ($isProtectedPrivateRepo -and $repo.visibility -ne "private") {
        Write-Host "[FAIL] Protected private repository '$slug' cannot be classified as public." -ForegroundColor Red
        exit 1
    }
    $repoCandidate = Join-Path $repositorySearchRoot $projectName
    if (-not (Test-Path -LiteralPath $repoCandidate -PathType Container)) {
        Write-Host "[FAIL] Could not discover repository '$projectName' beside the canonical Workspace root." -ForegroundColor Red
        exit 1
    }
    $repoAttributes = [System.IO.File]::GetAttributes($repoCandidate)
    if ($repoAttributes -band [System.IO.FileAttributes]::ReparsePoint) {
        Write-Host "[FAIL] Repository root is a reparse point: '$projectName'." -ForegroundColor Red
        exit 1
    }
    try {
        $repoPath = (Resolve-Path -LiteralPath $repoCandidate).Path
    } catch {
        Write-Host "[FAIL] Could not resolve repository root for '$projectName'." -ForegroundColor Red
        exit 1
    }
    if ((Split-Path -Parent $repoPath) -ne $repositorySearchRoot) {
        Write-Host "[FAIL] Repository root escapes the discovered project directory: '$projectName'." -ForegroundColor Red
        exit 1
    }
    if ($configuredPaths.ContainsKey($repoPath)) {
        Write-Host "[FAIL] Multiple visibility entries resolve to the same repository root: '$projectName'." -ForegroundColor Red
        exit 1
    }
    $configuredPaths[$repoPath] = $true
    if (-not (Test-Path -LiteralPath (Join-Path $repoPath "AGENT_STARTUP.md") -PathType Leaf)) {
        Write-Host "[FAIL] Could not discover repository '$projectName' beside the canonical Workspace root." -ForegroundColor Red
        exit 1
    }
    $discoveredSlug = Get-GitHubSlug -RepositoryPath $repoPath
    if ($discoveredSlug -ne $slug) {
        Write-Host "[FAIL] Could not discover repository '$($repo.project)' from its origin URL: $($repo.github_slug)" -ForegroundColor Red
        exit 1
    }
    $repos += [PSCustomObject]@{
        Name = $projectName
        Slug = $slug
        Visibility = $repo.visibility
        Path = $repoPath
    }
}

function Get-PrivatePrePushGuardPath {
    param([Parameter(Mandatory)][string]$RepositoryPath)

    $hooksPathConfiguration = & git -C $RepositoryPath config --show-scope --path --get core.hooksPath 2>$null
    $configurationExitCode = $LASTEXITCODE
    if ($configurationExitCode -eq 0 -and -not [string]::IsNullOrWhiteSpace($hooksPathConfiguration)) {
        $configuration = ([string]$hooksPathConfiguration).Trim()
        $scopeSeparator = $configuration.IndexOf([char]9)
        if ($scopeSeparator -lt 1) {
            return $null
        }
        $configurationScope = $configuration.Substring(0, $scopeSeparator)
        if ($configurationScope -notin @("local", "worktree")) {
            return $null
        }
        $hooksRoot = $configuration.Substring($scopeSeparator + 1).Trim()
        if ([string]::IsNullOrWhiteSpace($hooksRoot)) {
            return $null
        }
        if (-not [System.IO.Path]::IsPathRooted($hooksRoot)) {
            $hooksRoot = Join-Path $RepositoryPath $hooksRoot
        }
    } elseif ($configurationExitCode -eq 1) {
        $hooksRoot = & git -C $RepositoryPath rev-parse --git-path hooks 2>$null
        if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($hooksRoot)) {
            return $null
        }
        $hooksRoot = ([string]$hooksRoot).Trim()
        if (-not [System.IO.Path]::IsPathRooted($hooksRoot)) {
            $hooksRoot = Join-Path $RepositoryPath $hooksRoot
        }
    } else {
        return $null
    }
    return Join-Path ([string]$hooksRoot).Trim() "pre-push"
}

$privatePrePushPaths = @{}
$privateGuardFailures = @()
foreach ($repo in $repos | Where-Object { $_.Visibility -eq "private" }) {
    $prePushPath = Get-PrivatePrePushGuardPath -RepositoryPath $repo.Path
    if ($prePushPath -and (Test-Path -LiteralPath $prePushPath -PathType Leaf)) {
        $privatePrePushPaths[$repo.Slug] = $prePushPath
    } else {
        $privateGuardFailures += $repo.Name
    }
}
if ($privateGuardFailures.Count -gt 0) {
    Write-Host "[FAIL] Private repo pre-push guard preflight failed; no shared hook settings were changed." -ForegroundColor Red
    foreach ($repoName in $privateGuardFailures) {
        Write-Host "  [FAIL] $repoName has no local pre-push guard."
    }
    exit 1
}

function Restore-PublicHookPath {
    param([Parameter(Mandatory)]$Plan)

    $null = & git -C $Plan.Path config --local --unset-all core.hooksPath 2>$null
    $unsetExitCode = $LASTEXITCODE
    if ($unsetExitCode -notin @(0, 5)) {
        return $false
    }
    foreach ($oldValue in $Plan.PreviousValues) {
        $null = & git -C $Plan.Path config --local --add core.hooksPath $oldValue 2>$null
        if ($LASTEXITCODE -ne 0) {
            return $false
        }
    }

    $restoredValues = @(& git -C $Plan.Path config --local --get-all core.hooksPath 2>$null)
    $verifyExitCode = $LASTEXITCODE
    if ($Plan.PreviousValues.Count -eq 0) {
        return $verifyExitCode -eq 1
    }
    if ($verifyExitCode -ne 0 -or $restoredValues.Count -ne $Plan.PreviousValues.Count) {
        return $false
    }
    for ($index = 0; $index -lt $Plan.PreviousValues.Count; $index++) {
        if ([string]$restoredValues[$index] -cne [string]$Plan.PreviousValues[$index]) {
            return $false
        }
    }
    return $true
}

$publicPlansBySlug = @{}
foreach ($repo in $repos | Where-Object { $_.Visibility -eq "public" }) {
    $previousValues = @(& git -C $repo.Path config --local --get-all core.hooksPath 2>$null)
    $readExitCode = $LASTEXITCODE
    if ($readExitCode -notin @(0, 1)) {
        Write-Host "[FAIL] Could not snapshot hook configuration for '$($repo.Name)'; no changes were made." -ForegroundColor Red
        exit 1
    }
    if ($readExitCode -eq 1) {
        $previousValues = @()
    }
    $publicPlansBySlug[$repo.Slug] = [PSCustomObject]@{
        Name = $repo.Name
        Path = $repo.Path
        PreviousValues = @($previousValues | ForEach-Object { [string]$_ })
    }
}

Write-Host ""
Write-Host "=== install-hooks.ps1 — FR-20260513-hooks-setup ===" -ForegroundColor Cyan
Write-Host "    Workspace root: $WORKSPACE_ROOT"
Write-Host "    Shared hook path: $HOOKS_PATH"
Write-Host "    Public repos use the shared path; private repo-local hooks are preserved."
Write-Host ""

$results = @()
$attemptedPublicPlans = [System.Collections.Generic.List[object]]::new()
$configurationFailure = $false

foreach ($repo in $repos) {
    $status = "OK"
    $detail = ""
    if ($repo.Visibility -eq "private") {
        $detail = "private repo; preserved local pre-push guard -> $($privatePrePushPaths[$repo.Slug])"
        $status = "SKIP"
    } else {
        $plan = $publicPlansBySlug[$repo.Slug]
        $attemptedPublicPlans.Add($plan)
        $writeOutput = & git -C $repo.Path config --local --replace-all core.hooksPath $HOOKS_PATH 2>&1
        $writeExitCode = $LASTEXITCODE
        if ($writeExitCode -ne 0) {
            $status = "FAIL"
            $detail = "set failed (exit $writeExitCode)"
            if ($writeOutput) {
                $detail += ": $($writeOutput | Out-String -Width 400)"
            }
        } else {
            $effectiveHookPath = & git -C $repo.Path config --path --get core.hooksPath 2>$null
            $verifyExitCode = $LASTEXITCODE
            if ($verifyExitCode -eq 0 -and -not [string]::IsNullOrWhiteSpace($effectiveHookPath) -and ([string]$effectiveHookPath).Trim() -eq $HOOKS_PATH -and (Test-Path -LiteralPath $HOOKS_PATH -PathType Container)) {
                $detail = "set -> $HOOKS_PATH"
            } else {
                $status = "FAIL"
                $detail = "set verification failed (exit $verifyExitCode)"
            }
        }
    }
    $results += [PSCustomObject]@{ Status = $status; Repo = $repo.Name; Visibility = $repo.Visibility; Detail = $detail }

    $icon = switch ($status) {
        "OK"   { "[OK]  " }
        "SKIP" { "[SKIP]" }
        "FAIL" { "[FAIL]" }
        default { "[???] " }
    }
    Write-Host "  $icon  $($repo.Name.PadRight(20)) $detail"
    if ($status -eq "FAIL") {
        $configurationFailure = $true
        break
    }
}

Write-Host ""

$failed = $results | Where-Object { $_.Status -eq "FAIL" }
if ($configurationFailure) {
    $rollbackFailures = @()
    for ($index = $attemptedPublicPlans.Count - 1; $index -ge 0; $index--) {
        $plan = $attemptedPublicPlans[$index]
        if (Restore-PublicHookPath -Plan $plan) {
            Write-Host "[ROLLBACK]  $($plan.Name.PadRight(20)) restored previous local hooksPath values" -ForegroundColor Yellow
        } else {
            $rollbackFailures += $plan.Name
            Write-Host "[FAIL]  $($plan.Name.PadRight(20)) rollback failed; inspect local core.hooksPath" -ForegroundColor Red
        }
    }
    if ($rollbackFailures.Count -gt 0) {
        Write-Host "[FAIL] Configuration failed and rollback was incomplete for: $($rollbackFailures -join ', ')" -ForegroundColor Red
    } else {
        Write-Host "[FAIL] Configuration failed; all attempted public repo settings were rolled back." -ForegroundColor Red
    }
    exit 1
}

Write-Host "[OK]  $(@($results | Where-Object { $_.Status -eq 'OK' }).Count) public repo(s) configured; $(@($results | Where-Object { $_.Visibility -eq 'private' }).Count) private repo hook configuration(s) preserved." -ForegroundColor Green
Write-Host ""
Write-Host "    To verify repository hook paths:"
foreach ($repo in $repos) {
    Write-Host ('      {0}: git -C "{1}" config core.hooksPath' -f $repo.Name, $repo.Path)
}
Write-Host ""
