# 自动化工作流命令行入口。用法示例：
#   .\workflow.ps1 run --root "D:\素材\A产品" --script 台词.txt --variants 3
#   .\workflow.ps1 watch
#   .\workflow.ps1 jobs
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location (Join-Path $root "backend")
$ffmpegBin = Join-Path $root "tools\ffmpeg\bin"
if (Test-Path $ffmpegBin) { $env:Path = "$ffmpegBin;$env:Path" }
$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { $py = (Get-Command python).Source }
$env:PYTHONIOENCODING = "utf-8"
& $py -m app.cli @args
exit $LASTEXITCODE
