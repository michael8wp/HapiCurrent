$ErrorActionPreference = 'Stop'

$repoRoot = (Resolve-Path -LiteralPath $PSScriptRoot).Path
$topLevel = & git -C $repoRoot rev-parse --show-toplevel 2>$null
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace(($topLevel | Out-String))) {
    throw "No Git repository found at or above $repoRoot. This script only configures an existing repository."
}
$repoRoot = (Resolve-Path -LiteralPath ($topLevel | Out-String).Trim()).Path

$name = (Read-Host 'Git author name (for this repository only)').Trim()
$email = (Read-Host 'Git author email (for this repository only)').Trim()

if ([string]::IsNullOrWhiteSpace($name)) {
    throw 'Name cannot be empty; no Git configuration was changed.'
}
if ([string]::IsNullOrWhiteSpace($email) -or $email -notmatch '^[^\s@]+@[^\s@]+$') {
    throw 'Enter a non-empty email address; no Git configuration was changed.'
}

Write-Host "`nRepository: $repoRoot"
$confirmation = (Read-Host 'Set repository-local user.name and user.email? [y/N]').Trim()
if ($confirmation -notin @('y', 'Y', 'yes', 'YES', 'Yes')) {
    Write-Host 'Cancelled. No Git configuration was changed.'
    exit 0
}

& git -C $repoRoot config --local --replace-all user.name $name
if ($LASTEXITCODE -ne 0) { throw 'Could not set repository-local user.name.' }
& git -C $repoRoot config --local --replace-all user.email $email
if ($LASTEXITCODE -ne 0) { throw 'Could not set repository-local user.email.' }

$verifiedName = (& git -C $repoRoot config --local --get user.name | Out-String).Trim()
$verifiedEmail = (& git -C $repoRoot config --local --get user.email | Out-String).Trim()
if ($verifiedName -cne $name -or $verifiedEmail -cne $email) {
    throw 'Git returned identity values different from those entered; inspect local Git config.'
}

Write-Host 'Repository-local Git author identity configured and read back successfully.'
Write-Host 'No global Git config, staging, commit, or push was changed.'
Write-Host 'Verify with: git config --local --get user.name; git config --local --get user.email'
