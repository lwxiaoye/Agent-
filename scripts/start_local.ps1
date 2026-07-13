$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

if (-not (Test-Path '.env')) {
    throw '.env not found. Copy .env.example to .env and configure secrets.'
}
if (-not (Test-Path '.venv\Scripts\python.exe')) {
    throw 'Virtual environment not found. Run scripts/install.ps1 first.'
}

docker compose up -d chroma
& '.venv\Scripts\python.exe' 'scripts/index_knowledge.py'
& '.venv\Scripts\python.exe' 'web_app.py'
