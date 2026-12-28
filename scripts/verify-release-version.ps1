param(
    [Parameter(Mandatory = $true)]
    [string]$Tag
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$expected = $Tag.Trim()
if ($expected.StartsWith("v")) {
    $expected = $expected.Substring(1)
}
if ($expected -notmatch '^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$') {
    throw "发布标签格式无效：$Tag"
}

$packageVersion = (Get-Content -LiteralPath (Join-Path $projectRoot "package.json") -Raw -Encoding utf8 |
    ConvertFrom-Json).version
$pyproject = Get-Content -LiteralPath (Join-Path $projectRoot "pyproject.toml") -Raw -Encoding utf8
$versionMatch = [regex]::Match($pyproject, '(?m)^version\s*=\s*"([^"]+)"')
if (-not $versionMatch.Success) {
    throw "pyproject.toml 中未找到 version"
}
$pythonVersion = $versionMatch.Groups[1].Value

if ($packageVersion -ne $expected -or $pythonVersion -ne $expected) {
    throw "版本不一致：tag=$expected, package.json=$packageVersion, pyproject.toml=$pythonVersion"
}
Write-Host "Release version verified: $expected" -ForegroundColor Green
