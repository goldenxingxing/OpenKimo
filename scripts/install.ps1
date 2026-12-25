# The documented entry point is `Invoke-RestMethod ... | Invoke-Expression`,
# which evaluates this script in the caller's interactive scope. Run everything
# inside a child script block so `$ErrorActionPreference`, the helper functions
# and the temporary variables do not leak into (and alter) the user's session.
# The `$env:PATH` update below is process-level, so it still takes effect.
& {
  $ErrorActionPreference = "Stop"

  function Install-Uv {
    # Pin the installer release and verify its SHA-256 before executing it.
    $installerUrl = "https://astral.sh/uv/0.13.15/install.ps1"
    $expectedSha256 = "ab1a3b4b52f2dd7637847cfab4e04f8d83b3b9f300e343dca89b69e1d67263ee"

    # Download the raw bytes and hash those bytes. The payload is deliberately
    # not written to a temp .ps1 and re-read: re-encoding it changes the bytes
    # (Windows PowerShell 5.1 adds a BOM, PowerShell 7 writes CRLF) so no
    # pinned hash could match, a fixed temp filename races between concurrent
    # runs, and a script file is blocked by the default Restricted execution
    # policy even though the outer in-memory `iex` was allowed. Running the
    # verified text in memory keeps hash and execution on the same bytes.
    $webClient = New-Object System.Net.WebClient
    try {
      $installerBytes = $webClient.DownloadData($installerUrl)
    } finally {
      $webClient.Dispose()
    }
    if (-not $installerBytes -or $installerBytes.Length -lt 100) {
      throw "Refusing to run an unexpected uv installer payload"
    }

    $sha256 = [System.Security.Cryptography.SHA256]::Create()
    try {
      $hashBytes = $sha256.ComputeHash($installerBytes)
    } finally {
      $sha256.Dispose()
    }
    $actualSha256 = ([System.BitConverter]::ToString($hashBytes) -replace "-", "").ToLowerInvariant()
    if ($actualSha256 -ne $expectedSha256) {
      throw "uv installer SHA-256 mismatch (expected $expectedSha256, got $actualSha256)"
    }

    $installerScript = [System.Text.Encoding]::UTF8.GetString($installerBytes).TrimStart([char]0xFEFF)
    if ($installerScript -notmatch "uv") {
      throw "Refusing to run an unexpected uv installer payload"
    }
    & ([scriptblock]::Create($installerScript))

    # Refresh the PATH of the current session from Machine + User so a newly
    # installed uv is found without reopening the shell.
    $MachinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
    if (-not $MachinePath) { $MachinePath = "" }
    $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if (-not $UserPath) { $UserPath = "" }
    # Preserve entries already set on this process (e.g. by CI); rebuilding from
    # Machine + User alone drops them, though the uv dir is normally in User.
    $ProcessPath = [Environment]::GetEnvironmentVariable("Path", "Process")
    if (-not $ProcessPath) { $ProcessPath = "" }
    $env:PATH = "$($ProcessPath.TrimEnd(';'));$($MachinePath.TrimEnd(';'));$($UserPath.TrimEnd(';'))".Split(';', [System.StringSplitOptions]::RemoveEmptyEntries) -join ';'
  }

  function Add-UvToolBinToPath {
    # `uv tool install` never edits PATH, so without this `kimo` is installed
    # but not discoverable (uv from pip/cargo/WinGet, or a stale shell PATH).
    $toolBin = $null
    try {
      $toolBin = & $uvBin tool dir --bin 2>$null | Select-Object -First 1
    } catch {
      $toolBin = $null
    }
    if ($toolBin) { $toolBin = "$toolBin".Trim() }
    if (-not $toolBin) {
      $toolBin = Join-Path $HOME ".local\bin"
    }

    $ProcessPath = [Environment]::GetEnvironmentVariable("Path", "Process")
    if (-not $ProcessPath) { $ProcessPath = "" }
    $entries = $ProcessPath.Split(';', [System.StringSplitOptions]::RemoveEmptyEntries)
    if ($entries -notcontains $toolBin) {
      $env:PATH = "$toolBin;$ProcessPath"
    }

    # Persist the entry for future shells through uv itself (it knows the
    # right profile/registry location and does not truncate a long PATH).
    $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if (-not $UserPath) { $UserPath = "" }
    $userEntries = $UserPath.Split(';', [System.StringSplitOptions]::RemoveEmptyEntries)
    if ($userEntries -notcontains $toolBin) {
      try {
        & $uvBin tool update-shell 2>$null | Out-Null
      } catch {
        [Console]::Error.WriteLine("Warning: could not persist '$toolBin' to PATH; add it manually if 'kimo' is not found in new shells.")
      }
    }
  }

  $uvBin = "uv"
  $exitCode = 0
  $failureMessage = $null
  try {
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
      Install-Uv
    }

    if (-not (Get-Command $uvBin -ErrorAction SilentlyContinue)) {
      throw "uv not found after installation."
    }

    try {
      & $uvBin tool install --python 3.13 kimo-cli
    } catch {
      # PowerShell 7.3+ may turn a non-zero native exit code into a terminating
      # error; keep uv's real exit code for the report below.
      if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) {
        $exitCode = $LASTEXITCODE
      }
      throw
    }
    if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) {
      $exitCode = $LASTEXITCODE
      throw "uv tool install failed (exit $LASTEXITCODE)."
    }

    Add-UvToolBinToPath
    if (-not (Get-Command kimo -ErrorAction SilentlyContinue)) {
      [Console]::Error.WriteLine("Warning: kimo was installed but is not on PATH yet; add the uv tool bin directory (run 'uv tool dir --bin') to PATH and reopen the shell.")
    }
  } catch {
    if ($exitCode -eq 0) { $exitCode = 1 }
    $failureMessage = $_.Exception.Message
  }

  if ($failureMessage) {
    if ($PSCommandPath) {
      # Running as a script file (e.g. `powershell -File`): report the failure
      # and exit with the preserved exit code.
      [Console]::Error.WriteLine("Error: $failureMessage")
      exit $exitCode
    }
    # Evaluated in the caller's session (`irm | iex`): throw so the caller sees
    # the error without `exit` terminating the interactive PowerShell process.
    throw $failureMessage
  }
}
