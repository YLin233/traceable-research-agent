param(
    [switch]$CheckOnly,
    [switch]$ApiOnly,
    [ValidateRange(1,65535)][int]$Port = 8000,
    [string]$Python = (Join-Path $PSScriptRoot '.venv\Scripts\python.exe')
)
$ErrorActionPreference = 'Stop'
if (-not (Test-Path -LiteralPath $Python)) {
    throw 'Create .venv and install dependencies first, or pass -Python with your interpreter path.'
}
$taskArguments = @('-X', 'utf8', (Join-Path $PSScriptRoot 'scripts\start_local.py'), '--port', "$Port")
if ($CheckOnly) { $taskArguments += '--check-only' }
if ($ApiOnly) { $taskArguments += '--api-only' }
& $Python @taskArguments
if ($LASTEXITCODE -ne 0) { throw "Startup failed with exit code $LASTEXITCODE" }
