if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
  Start-Process powershell -Verb RunAs -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File',"`"$PSCommandPath`""
  exit
}

$ErrorActionPreference = 'Stop'

# Server paths and service settings (edit these if the server layout differs).
$nssm = 'C:\Users\OTCS\Documents\tools\nssm\win64\nssm.exe'
$svc = 'SapMcp'
$dir = 'C:\Services\sapmcp'
$py = Join-Path $dir '.venv\Scripts\python.exe'
$listenHost = '127.0.0.1'
$port = 8090
$serviceLog = Join-Path $dir 'service.log'

if (-not (Test-Path -LiteralPath $dir -PathType Container)) {
  throw "Service directory not found: $dir"
}
Start-Transcript -Path (Join-Path $dir 'install.log') -Force | Out-Null

function Read-DotEnv {
  param([string]$Path)
  $values = @{}
  if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
    return $values
  }
  foreach ($rawLine in Get-Content -LiteralPath $Path -Encoding UTF8) {
    if ($rawLine.Length -gt 0 -and $rawLine[0] -eq [char]0xFEFF) {
      $rawLine = $rawLine.Substring(1)
    }
    $line = $rawLine.Trim()
    if ($line.Length -eq 0 -or $line.StartsWith('#')) {
      continue
    }
    $equals = $line.IndexOf('=')
    if ($equals -lt 1) {
      continue
    }
    $key = $line.Substring(0, $equals).Trim()
    $value = $line.Substring($equals + 1).Trim()
    if ($value.Length -ge 2) {
      $first = $value[0]
      $last = $value[$value.Length - 1]
      if (($first -eq '"' -and $last -eq '"') -or ($first -eq "'" -and $last -eq "'")) {
        $value = $value.Substring(1, $value.Length - 2)
        if ($first -eq '"') {
          $value = $value.Replace('\\', '\').Replace('\"', '"').Replace('\n', "`n").Replace('\r', "`r")
        }
      } else {
        $comment = [regex]::Match($value, '\s+#')
        if ($comment.Success) {
          $value = $value.Substring(0, $comment.Index).TrimEnd()
        }
      }
    }
    $values[$key] = $value
  }
  return $values
}

try {
  if (-not (Test-Path -LiteralPath $nssm -PathType Leaf)) {
    throw "nssm.exe not found: $nssm"
  }
  if (-not (Test-Path -LiteralPath $py -PathType Leaf)) {
    throw "python.exe not found: $py. Run 'uv sync' in $dir first."
  }

  $dotenv = Read-DotEnv -Path (Join-Path $dir '.env')
  $envValues = @("HOST=$listenHost", "PORT=$port")
  foreach ($name in @('MSSQL_PASSWORD', 'SAP_MCP_TOKENS')) {
    $value = [Environment]::GetEnvironmentVariable($name, 'Process')
    if ([string]::IsNullOrEmpty($value) -and $dotenv.ContainsKey($name)) {
      $value = [string]$dotenv[$name]
    }
    if ($name -eq 'MSSQL_PASSWORD' -and [string]::IsNullOrEmpty($value)) {
      throw "MSSQL_PASSWORD is missing. Set it in $dir\.env or in the current process environment."
    }
    if (-not [string]::IsNullOrEmpty($value)) {
      $envValues += "$name=$value"
    }
  }
  $envValues += 'PYTHONUNBUFFERED=1'
  $envValues += 'PYTHONIOENCODING=utf-8'

  & sc.exe query $svc *> $null
  if ($LASTEXITCODE -ne 0) {
    & $nssm install $svc $py
    if ($LASTEXITCODE -ne 0) {
      throw "nssm install failed: $LASTEXITCODE"
    }
  }

  & $nssm set $svc Application $py
  & $nssm set $svc AppParameters "-m uvicorn app.main:app --host $listenHost --port $port --workers 1"
  & $nssm set $svc AppDirectory $dir
  & $nssm set $svc Start SERVICE_AUTO_START
  & $nssm set $svc AppStdout $serviceLog
  & $nssm set $svc AppStderr $serviceLog
  & $nssm set $svc AppRotateFiles 1
  & $nssm set $svc AppRotateOnline 1
  & $nssm set $svc AppRotateBytes 10485760
  & $nssm set $svc AppExit Default Restart
  & $nssm set $svc AppRestartDelay 5000
  & $nssm set $svc Description 'Factory Agent SAP MCP service (read-only SAP data)'
  & $nssm set $svc AppEnvironmentExtra @envValues

  & $nssm restart $svc
  Start-Sleep -Seconds 3
  $status = & $nssm status $svc
  $status
  if ("$status" -notmatch 'SERVICE_RUNNING') {
    if (Test-Path -LiteralPath $serviceLog -PathType Leaf) {
      Get-Content -LiteralPath $serviceLog -Tail 20
    }
    throw "service not running: $status"
  }
} catch {
  Write-Output "ERROR: $_"
  exit 1
} finally {
  Stop-Transcript | Out-Null
}
