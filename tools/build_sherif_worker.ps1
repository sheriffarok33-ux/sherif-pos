param([string]$Python = 'python', [string]$OutputDir = 'build/worker_dist')
$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
Push-Location $project
try {
    & $Python -m PyInstaller --onefile --name sherif_update_worker --paths $project --distpath $OutputDir --workpath build/worker_tmp --specpath build --exclude-module streamlit --exclude-module pandas --exclude-module numpy --exclude-module matplotlib --exclude-module altair tools/sherif_update_worker.py --noconfirm --log-level WARN
    if ($LASTEXITCODE -ne 0) { throw "Worker build failed: $LASTEXITCODE" }
} finally { Pop-Location }
