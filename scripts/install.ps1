$ErrorActionPreference = "Stop"

function Install-Uv {
  # Save the installer to disk first so the exact payload can be audited, and
  # refuse an empty or unexpected response. Piping a live network response
  # straight into Invoke-Expression runs whatever the endpoint returns.
  $installer = Join-Path $env:TEMP "uv-install.ps1"
  # Pin the installer release and verify its SHA-256 before executing.
  $installerUrl = "https://astral.sh/uv/0.13.15/install.ps1"
  $expectedSha256 = "ab1a3b4b52f2dd7637847cfab4e04f8d83b3b9f300e343dca89b69e1d67263ee"
  $installerScript = Invoke-RestMethod -Uri $installerUrl
  if (-not $installerScript -or $installerScript.Length -lt 100 -or $installerScript -notmatch 'uv') {
    throw "Refusing to run an unexpected uv installer payload"
  }
  Set-Content -Path $installer -Value $installerScript -Encoding UTF8
  try {
    $actualSha256 = (Get-FileHash -Path $installer -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actualSha256 -ne $expectedSha256) {
      throw "uv installer SHA-256 mismatch (expected $expectedSha256, got $actualSha256)"
    }
    & $installer
  } finally {
    Remove-Item -Path $installer -Force -ErrorAction SilentlyContinue
  }

  # Update the PATH environment variable for the current session
  $MachinePath = [Environment]::GetEnvironmentVariable('Path', 'Machine')
  if (-not $MachinePath) { $MachinePath = '' }
  $UserPath = [Environment]::GetEnvironmentVariable('Path', 'User')
  if (-not $UserPath) { $UserPath = '' }
  # Preserve entries already set on this process (e.g. by CI); rebuilding from
  # Machine + User alone drops them, though the uv dir is normally in User.
  $ProcessPath = [Environment]::GetEnvironmentVariable('Path', 'Process')
  if (-not $ProcessPath) { $ProcessPath = '' }
  $env:PATH = "$($ProcessPath.TrimEnd(';'));$($MachinePath.TrimEnd(';'));$($UserPath.TrimEnd(';'))".Split(';', [System.StringSplitOptions]::RemoveEmptyEntries) -join ';'
}

if (Get-Command uv -ErrorAction SilentlyContinue) {
  $uvBin = "uv"
} else {
  Install-Uv
  $uvBin = "uv"
}

if (-not (Get-Command $uvBin -ErrorAction SilentlyContinue)) {
  Write-Error "Error: uv not found after installation."
  exit 1
}

& $uvBin tool install --python 3.13 kimo-cli
if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) {
  Write-Error "uv tool install failed (exit $LASTEXITCODE)."
  exit $LASTEXITCODE
}
