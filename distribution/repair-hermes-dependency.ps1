Add-Type -AssemblyName System.Windows.Forms
$repairPicker = New-Object System.Windows.Forms.FolderBrowserDialog
$repairPicker.Description = '选择音响的原安装目录（包含 launch.py、runtime、app、data、hermes）'
$repairPicker.SelectedPath = Join-Path $env:LOCALAPPDATA 'FerrofluidSpeaker\音响'
if ($repairPicker.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) { exit 0 }
$repairRoot = $repairPicker.SelectedPath
$repairPython = Join-Path $repairRoot 'runtime\python\python.exe'
if (-not (Test-Path -LiteralPath $repairPython -PathType Leaf)) {
    Write-Host '未找到音响安装环境。请重新选择安装目录。'
    exit 2
}
$env:PYTHONUTF8 = '1'
& $repairPython -I -B (Join-Path $PSScriptRoot 'hermes_dependency_repair.py') --root $repairRoot --payload $PSScriptRoot
exit $LASTEXITCODE
