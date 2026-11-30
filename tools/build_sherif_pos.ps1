param([string]$Python = 'python', [string]$OutputDir = 'build/pos_dist')
$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
Push-Location $project
try {
    $deps = Join-Path $project 'build/app_deps'
    $env:PYTHONPATH = if ($env:PYTHONPATH) { "$deps;$env:PYTHONPATH" } else { $deps }
    & $Python -m PyInstaller tools/SHERIF_onefile.spec --noconfirm --distpath $OutputDir --workpath build/pos_tmp --log-level WARN
    if ($LASTEXITCODE -ne 0) { throw "POS build failed: $LASTEXITCODE" }
} finally { Pop-Location }
