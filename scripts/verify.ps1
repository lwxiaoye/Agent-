$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
$Python = '.venv\Scripts\python.exe'

if (-not (Test-Path $Python)) {
    throw 'Virtual environment not found. Run scripts/install.ps1 first.'
}
& $Python -m compileall -q .
& $Python -m pytest -q --cov=. --cov-report=term-missing
& $Python -m pip check
docker compose config --quiet
git diff --check
