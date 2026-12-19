# One-time setup on Windows. From this folder in PowerShell:
#   powershell -ExecutionPolicy Bypass -File .\setup.ps1
# Re-running it is safe; it only installs what's missing and never overwrites .env.

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

# Python 3.11+ (the `py` launcher ships with the python.org installer)
$py = $null
foreach ($cand in @("py -3.13", "py -3.12", "py -3.11", "python")) {
    $exe, $arg = $cand.Split(" ", 2)
    if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { continue }
    $ver = & $exe $arg -c "import sys; print(sys.version_info >= (3, 11))" 2>$null
    if ($ver -eq "True") { $py = $cand; break }
}
if (-not $py) {
    Write-Host "Python 3.11 or newer is required. Install it from https://www.python.org/downloads/windows/ (tick 'Add python.exe to PATH'), then run this again." -ForegroundColor Red
    exit 1
}

if (-not (Test-Path ".venv")) {
    Write-Host "Creating virtual environment (.venv) with $py"
    $exe, $arg = $py.Split(" ", 2)
    & $exe $arg -m venv .venv
}
$venvPy = ".\.venv\Scripts\python.exe"

Write-Host "Installing meal agent and the NYT/HEB servers"
& $venvPy -m pip install --upgrade pip --quiet
& $venvPy -m pip install -e ".[live,dev]" --quiet
if ($LASTEXITCODE -ne 0) { Write-Host "pip install failed (git must be installed for the NYT server: https://git-scm.com/download/win)" -ForegroundColor Red; exit 1 }

Write-Host "Installing the browser HEB uses for sign-in"
& $venvPy -m playwright install chromium

if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "Created .env (set to use Claude; add your ANTHROPIC_API_KEY, or switch it to ollama)."
}

# Local model for ingredient parsing and product matching
if (Get-Command ollama -ErrorAction SilentlyContinue) {
    Write-Host "Downloading the local model (about 2.5 GB, once)"
    ollama pull qwen3:4b
} else {
    Write-Host "Install Ollama for the local model: winget install Ollama.Ollama  (or ollama.com), then run: ollama pull qwen3:4b" -ForegroundColor Yellow
}

Write-Host ""
Write-Host "Done. Next, in this folder:" -ForegroundColor Green
Write-Host "  .\.venv\Scripts\Activate.ps1"
Write-Host "  mealagent demo          # works right away"
Write-Host "  mealagent stores 78701  # your zip; put the id in .env as HEB_STORE_ID"
Write-Host "  mealagent login nyt"
Write-Host "  mealagent login heb"
Write-Host "  mealagent doctor        # confirms everything is connected"
