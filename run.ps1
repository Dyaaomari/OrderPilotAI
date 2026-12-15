# OrderPilot AI - one command to run the demo on Windows (PowerShell):
#     .\run.ps1
# Resets the database (fresh synthetic data, seed 42), starts the courier sandbox
# API on port 8001 in the background, then starts the Streamlit UI.
# Stop with Ctrl+C; the courier API is stopped too.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$py = if (Test-Path ".venv\Scripts\python.exe") { ".venv\Scripts\python.exe" } else { "python" }
if (-not (Test-Path ".env")) { Write-Warning ".env not found: copy .env.example to .env and set GOOGLE_API_KEY (the UI will tell you it is missing)." }

& $py -m db.reset
if ($LASTEXITCODE -ne 0) { throw "db.reset failed" }

$api = Start-Process -FilePath $py -ArgumentList "-m", "uvicorn", "courier_api.main:app", "--port", "8001" -PassThru -NoNewWindow
try {
    Start-Sleep -Seconds 2
    & $py -m streamlit run ui/app.py
}
finally {
    if ($api -and -not $api.HasExited) { Stop-Process -Id $api.Id -Force }
}
