$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

if (-not (Test-Path '.venv\Scripts\python.exe')) {
    throw 'Virtual environment not found. Run scripts/install.ps1 first.'
}
& '.venv\Scripts\python.exe' 'scripts/index_knowledge.py'
