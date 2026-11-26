#!/usr/bin/env pwsh
<#
.SYNOPSIS
    Package Relay Manager release tarball with integrity verification.

.DESCRIPTION
    Creates a reproducible release tarball from a Git commit with:
    - Normalized LF line endings for cross-platform consistency
    - SHA256 checksum verification of critical files
    - Only production files included (no tests, docs, dev configs)

.PARAMETER Commit
    Git commit SHA to package (default: HEAD)

.PARAMETER OutputDir
    Output directory for tarball and checksum (default: dist)

.EXAMPLE
    .\scripts\package-release.ps1 -Commit deeb143
#>

param(
    [Parameter(Position=0)]
    [string]$Commit = "HEAD",

    [Parameter()]
    [string]$OutputDir = "dist"
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

# Navigate to repo root
$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot

try {
    # Resolve commit to full SHA
    $FullCommit = git rev-parse --verify "$Commit^{commit}" 2>$null
    if (-not $FullCommit) {
        throw "Invalid commit: $Commit"
    }
    $ShortCommit = $FullCommit.Substring(0, 7)

    Write-Host "Packaging commit: $ShortCommit ($FullCommit)" -ForegroundColor Cyan

    # Read version from commit
    $VersionContent = git show "${FullCommit}:VERSION" 2>$null
    if (-not $VersionContent) {
        throw "VERSION file not found in commit $ShortCommit"
    }
    $Version = $VersionContent.Trim()
    Write-Host "Version: $Version" -ForegroundColor Cyan

    # Create temp directory for archive staging
    $TempDir = New-Item -ItemType Directory -Path ([System.IO.Path]::GetTempPath()) -Name "relay-manager-build-$([Guid]::NewGuid())" -Force
    $ArchiveDir = Join-Path $TempDir "relay-manager"
    New-Item -ItemType Directory -Path $ArchiveDir -Force | Out-Null

    Write-Host "Exporting files from Git..." -ForegroundColor Yellow

    # Git archive with production files only
    $ArchiveFiles = @(
        "VERSION"
        "app"
        "updater"
        "templates"
        "static"
        "requirements.txt"
    )

    # Create intermediate tarball using shell redirection
    $TempTar = Join-Path $TempDir "source.tar"
    $GitArchiveArgs = @("archive", "--format=tar", $FullCommit) + $ArchiveFiles

    & git archive --format=tar "--output=$TempTar" $FullCommit @ArchiveFiles
    if ($LASTEXITCODE -ne 0) {
        throw "Git archive command failed"
    }

    if (-not (Test-Path $TempTar) -or (Get-Item $TempTar).Length -eq 0) {
        throw "Git archive produced no output"
    }

    # Extract tar in target directory using relative path
    $TempTarName = Split-Path $TempTar -Leaf
    Push-Location $TempDir
    try {
        & tar -xf $TempTarName -C "relay-manager"
        if ($LASTEXITCODE -ne 0) {
            throw "Tar extraction failed"
        }
    } finally {
        Pop-Location
    }

    Remove-Item $TempTar -Force -ErrorAction SilentlyContinue

    if (-not (Test-Path (Join-Path $ArchiveDir "VERSION"))) {
        throw "Git archive failed: VERSION not extracted"
    }

    Write-Host "Normalizing line endings to LF..." -ForegroundColor Yellow

    # Critical files that must have LF endings and exact checksums
    $CriticalFiles = @(
        @{Path="app/monitor.py"; SHA256="77a8c47770e187c0296b532b13381a1ab1428f10acff3ade8d418966f29920f3"},
        @{Path="app/remote_worker.py"; SHA256="74237ac52d9d57ac529254f3e152b6d79557058d16e8a12853d98e62af7ed6e2"},
        @{Path="app/register_server.py"; SHA256="be41af5a8b4009966fd96cfaf1bf967f52185435a1a3195500b825427daf575a"}
    )

    # Normalize CRLF -> LF for critical Python files
    foreach ($FileInfo in $CriticalFiles) {
        $FilePath = Join-Path $ArchiveDir $FileInfo.Path
        if (Test-Path $FilePath) {
            $Content = [System.IO.File]::ReadAllText($FilePath)
            $Content = $Content -replace "`r`n", "`n"
            [System.IO.File]::WriteAllText($FilePath, $Content, [System.Text.UTF8Encoding]::new($false))
        }
    }

    Write-Host "Verifying SHA256 checksums..." -ForegroundColor Yellow

    # Verify critical file checksums
    foreach ($FileInfo in $CriticalFiles) {
        $FilePath = Join-Path $ArchiveDir $FileInfo.Path
        if (-not (Test-Path $FilePath)) {
            throw "Critical file missing: $($FileInfo.Path)"
        }

        $Hash = (Get-FileHash -Path $FilePath -Algorithm SHA256).Hash.ToLower()
        $Expected = $FileInfo.SHA256.ToLower()

        if ($Hash -ne $Expected) {
            Write-Host "CHECKSUM MISMATCH: $($FileInfo.Path)" -ForegroundColor Red
            Write-Host "  Expected: $Expected" -ForegroundColor Red
            Write-Host "  Got:      $Hash" -ForegroundColor Red
            throw "SHA256 verification failed for $($FileInfo.Path)"
        }

        Write-Host "  OK $($FileInfo.Path)" -ForegroundColor Green
    }

    # Verify requirements.txt checksum (must be byte-identical)
    $RequirementsPath = Join-Path $ArchiveDir "requirements.txt"
    $RequirementsHash = (Get-FileHash -Path $RequirementsPath -Algorithm SHA256).Hash.ToLower()
    $RequirementsExpected = "2e8c5955a3c8b9f796bd2e403fb38c5179cbd50b9f626ae6f2fbfb163d57b7bd"

    if ($RequirementsHash -ne $RequirementsExpected) {
        Write-Host "CHECKSUM MISMATCH: requirements.txt" -ForegroundColor Red
        Write-Host "  Expected: $RequirementsExpected" -ForegroundColor Red
        Write-Host "  Got:      $RequirementsHash" -ForegroundColor Red
        throw "SHA256 verification failed for requirements.txt"
    }
    Write-Host "  OK requirements.txt" -ForegroundColor Green

    # Create output directory
    $OutputDirPath = Join-Path $RepoRoot $OutputDir
    New-Item -ItemType Directory -Path $OutputDirPath -Force | Out-Null
    $TarballName = "relay-manager-$Version.tar.gz"
    $TarballPath = Join-Path $OutputDirPath $TarballName
    $ChecksumPath = Join-Path $OutputDirPath "$TarballName.sha256"

    Write-Host "Creating tarball: $TarballName" -ForegroundColor Yellow

    # Create tar.gz in temp directory first, then move to output
    $TempTarball = Join-Path $TempDir $TarballName
    Push-Location $TempDir
    try {
        & tar -czf $TarballName "relay-manager"
        if ($LASTEXITCODE -ne 0) {
            throw "Tar creation failed"
        }
    } finally {
        Pop-Location
    }

    if (-not (Test-Path $TempTarball)) {
        throw "Tarball creation failed: $TempTarball not found"
    }

    # Move to output directory
    Move-Item -Path $TempTarball -Destination $TarballPath -Force

    # Generate SHA256 checksum file
    $TarballHash = (Get-FileHash -Path $TarballPath -Algorithm SHA256).Hash.ToLower()
    "$TarballHash  $TarballName" | Out-File -FilePath $ChecksumPath -Encoding ASCII -NoNewline

    # Verify archive contents (list tarball from temp directory)
    Write-Host "Verifying archive contents..." -ForegroundColor Yellow
    Push-Location (Split-Path $TarballPath -Parent)
    try {
        $ArchiveList = & tar -tzf $TarballName 2>&1
        if ($LASTEXITCODE -ne 0) {
            throw "Archive verification failed: $ArchiveList"
        }
    } finally {
        Pop-Location
    }

    $ExpectedPaths = @(
        "relay-manager/VERSION",
        "relay-manager/requirements.txt",
        "relay-manager/app/",
        "relay-manager/updater/",
        "relay-manager/templates/",
        "relay-manager/static/"
    )

    foreach ($ExpectedPath in $ExpectedPaths) {
        if (-not ($ArchiveList -match [regex]::Escape($ExpectedPath))) {
            throw "Archive missing expected path: $ExpectedPath"
        }
    }

    Write-Host "`nPackage created successfully" -ForegroundColor Green
    Write-Host "  Tarball:  $TarballPath" -ForegroundColor Cyan
    Write-Host "  Checksum: $ChecksumPath" -ForegroundColor Cyan
    Write-Host "  SHA256:   $TarballHash" -ForegroundColor Cyan

    # Cleanup temp directory
    Remove-Item -Path $TempDir -Recurse -Force

} catch {
    Write-Host "`nPackage creation failed: $_" -ForegroundColor Red
    exit 1
} finally {
    Pop-Location
}
