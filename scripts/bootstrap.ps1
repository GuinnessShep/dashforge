param(
    [string]$Resource = "C:\Users\quiz\Desktop\dashscope_forge_resources.txt",
    [int]$Seconds = 900
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot\..
$env:PYTHONIOENCODING = "utf-8"

python -m pip install -e .
python -m dashforge init --from $Resource
python -m dashforge doctor
python -m dashforge run --seconds $Seconds
python -m dashforge status
