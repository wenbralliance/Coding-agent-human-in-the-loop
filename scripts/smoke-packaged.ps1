param(
    [string]$PackageDir = ""
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $PackageDir) {
    $PackageDir = Get-ChildItem -LiteralPath (Join-Path $projectRoot "dist") -Directory |
        Where-Object { $_.Name -match '^CodingAgent-v.+-Windows-x64$' } |
        Sort-Object LastWriteTime -Descending |
        Select-Object -First 1 -ExpandProperty FullName
}
if (-not $PackageDir -or -not (Test-Path -LiteralPath $PackageDir)) {
    throw "未找到待验证的桌面包目录。"
}
$packageDirPath = (Resolve-Path -LiteralPath $PackageDir).Path
$zipPath = "$packageDirPath.zip"
$python = Join-Path $packageDirPath "resources\runtime\python.exe"
$backendSrc = Join-Path $packageDirPath "resources\backend\src"
$sitePackages = Join-Path $packageDirPath "resources\runtime\site-packages"
$bash = Join-Path $packageDirPath "resources\git-bash\bin\bash.exe"

foreach ($required in @($python, $backendSrc, $sitePackages, $bash, $zipPath)) {
    if (-not (Test-Path -LiteralPath $required)) {
        throw "桌面包缺少必要文件：$required"
    }
}

$smokeHome = Join-Path $env:TEMP ("coding-agent-packaged-smoke-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path $smokeHome | Out-Null
$oldHome = $env:CODING_AGENT_HOME
$oldBash = $env:CODING_AGENT_BASH_EXECUTABLE
$oldPythonPath = $env:PYTHONPATH
try {
    $env:CODING_AGENT_HOME = $smokeHome
    $env:CODING_AGENT_BASH_EXECUTABLE = $bash
    $env:PYTHONPATH = "$backendSrc;$sitePackages"
    $env:LANGSMITH_TRACING = "false"
    $code = @'
import os
from pathlib import Path
from fastapi.testclient import TestClient
from app.api.main import app

with TestClient(app) as client:
    response = client.get("/api/health")
    assert response.status_code == 200, response.text
    health = response.json()
    assert health["bash"]["available"] is True, health
    assert health["checkpoint"]["backend"] == "sqlite", health
    assert health["checkpoint"]["dedicated"] is True, health
    data_dir = Path(os.environ["CODING_AGENT_HOME"]) / "data"
    assert (data_dir / "coding_agent.db").is_file(), data_dir
    assert (data_dir / "checkpoints.db").is_file(), data_dir
    print("health=", response.status_code, "version=", health["version"], "bash=", health["bash"]["available"])
'@
    & $python -c $code
    if ($LASTEXITCODE -ne 0) {
        throw "打包后端健康检查失败。"
    }
    $zipCode = "import sys,zipfile; z=zipfile.ZipFile(sys.argv[1]); bad=z.testzip(); assert bad is None, bad; print('zip entries=', len(z.infolist()))"
    & $python -c $zipCode $zipPath
    if ($LASTEXITCODE -ne 0) {
        throw "ZIP 完整性检查失败。"
    }
}
finally {
    $env:CODING_AGENT_HOME = $oldHome
    $env:CODING_AGENT_BASH_EXECUTABLE = $oldBash
    $env:PYTHONPATH = $oldPythonPath
    $tempRoot = (Resolve-Path -LiteralPath $env:TEMP).Path
    $resolvedHome = (Resolve-Path -LiteralPath $smokeHome -ErrorAction SilentlyContinue).Path
    if ($resolvedHome -and $resolvedHome.StartsWith($tempRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
        Remove-Item -LiteralPath $resolvedHome -Recurse -Force
    }
}

Write-Host "Packaged backend, SQLite Checkpointer, bundled Git Bash and ZIP verified." -ForegroundColor Green
