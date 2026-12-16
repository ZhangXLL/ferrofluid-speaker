param([string]$Version='0.16.61-public-wireless')
$ErrorActionPreference='Stop'
if (-not $env:IDF_PATH -or -not $env:IDF_PYTHON_ENV_PATH) { throw 'Open the ESP-IDF 6.0.2 PowerShell environment first.' }
$buildPython=Join-Path $env:IDF_PYTHON_ENV_PATH 'Scripts/python.exe'
$env:IDF_COMPONENT_MANAGER='0'
Set-Location -LiteralPath $PSScriptRoot
& $buildPython "$env:IDF_PATH/tools/idf.py" "-DPROJECT_VER=$Version" build
exit $LASTEXITCODE
