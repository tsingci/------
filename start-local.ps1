param(
    [int] $Port = 8872
)

$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    $chartLocalPython = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
    if (-not (Test-Path -LiteralPath $chartLocalPython -PathType Leaf)) {
        $chartLocalPython = 'python'
    }
    if (-not (Test-Path -LiteralPath 'frontend/dist/index.html' -PathType Leaf)) {
        Push-Location -LiteralPath 'frontend'
        try {
            if (-not (Test-Path -LiteralPath 'node_modules' -PathType Container)) {
                npm.cmd ci
                if ($LASTEXITCODE) { throw 'Installing frontend dependencies failed.' }
            }
            npm.cmd run build
            if ($LASTEXITCODE) { throw 'Building the frontend failed.' }
        } finally {
            Pop-Location
        }
    }
    & $chartLocalPython run_local.py --port $Port
    if ($LASTEXITCODE) { throw 'ChartAudit server exited with an error.' }
} finally {
    Pop-Location
}
