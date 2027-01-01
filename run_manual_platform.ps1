<#
Runs the manual-login helpers listed in $platforms below (Mintos, Lande,
Twino and Iuvo), one after the other. They also run in the "Diversification Reports (anti-bot)"
workflow; use this script for a local run or if a platform fails there.
Iuvo's reCAPTCHA has to be ticked by hand here (the workflow ticks it).
They open a real browser window and may need you to solve a
CAPTCHA/Turnstile challenge by hand - just follow the on-screen prompts.
Each platform still runs even if another one fails.

By default (nothing passed, or everything left blank at the prompt),
fetches the CURRENT month. To backfill a single past/future month, or a
range of several months (mirrors those GitHub
workflows' start_month/end_month inputs), pass -StartMonth/-EndMonth
(MM/AAAA, inclusive range) - each platform logs in/opens the
browser only ONCE, then reuses that same session for every month in the
range (REPORT_DATE set to the LAST day of each month in turn). Passing
just one of the two treats it as a single month.

Usage: .\run_manual_platform.ps1
       .\run_manual_platform.ps1 -StartMonth "06/2026"
       .\run_manual_platform.ps1 -StartMonth "01/2026" -EndMonth "06/2026"
#>

# ---------------------------------------------------------------------------
# FALLBACK: the other platforms, if one of them breaks in the GitHub workflow.
# Not run by this script - copy ONE line into the terminal (from this folder).
# Credentials are read from .env. To target a past month, first set
# Without a .venv folder, type `python` instead of .\.venv\Scripts\python.exe.
# $env:REPORT_DATE = "30/06/2026" (last day of the month, dd/MM/yyyy), then
# clear it with: Remove-Item Env:\REPORT_DATE
#
# .\.venv\Scripts\python.exe -m diversification.swaper_diversification              # Swaper
# .\.venv\Scripts\python.exe -m diversification.afranga_diversification             # Afranga
# .\.venv\Scripts\python.exe -m diversification.bienpreter_diversification          # Bienpreter
# .\.venv\Scripts\python.exe -m diversification.lendermarket_diversification        # Lendermarket
# .\.venv\Scripts\python.exe -m diversification.loanch_diversification               # Loanch
# .\.venv\Scripts\python.exe -m diversification.monefit_diversification              # Monefit
# .\.venv\Scripts\python.exe -m diversification.peerberry_diversification            # Peerberry
# .\.venv\Scripts\python.exe -m diversification.goandgrow_diversification            # Go&Grow
# .\.venv\Scripts\python.exe -m diversification.bricks_diversification               # Bricks
# .\.venv\Scripts\python.exe -m diversification.nectaro_diversification              # Nectaro
# .\.venv\Scripts\python.exe -m diversification.debitum_diversification              # Debitum
# .\.venv\Scripts\python.exe -m diversification.income_marketplace_diversification   # Income Marketplace
#
# Mintos, Lande and Twino (below) go through their *_get_session helper, which
# logs in with a real browser, then runs the matching *_diversification module.
# ---------------------------------------------------------------------------

param(
    [string]$StartMonth = "",
    [string]$EndMonth = ""
)

# ===========================================================================
# PLATEFORMES LANCÉES, dans cet ordre : ajoutez # devant une ligne pour la
# désactiver, retirez-le pour la réactiver.
# ===========================================================================
$platforms = [ordered]@{
#    Mintos = "diversification.mintos_get_session"
    Lande  = "diversification.lande_get_session"
    Twino  = "diversification.twino_get_session"
#    Iuvo   = "diversification.iuvo_diversification"
}

Set-Location $PSScriptRoot

$python = ".\.venv\Scripts\python.exe"
if (-not (Test-Path $python)) { $python = "python" }

if (-not $StartMonth -and -not $EndMonth) {
    $StartMonth = Read-Host "Mois de début (MM/AAAA), ou laissez vide pour le mois en cours"
    if ($StartMonth) {
        $EndMonth = Read-Host "Mois de fin (MM/AAAA, inclus), ou laissez vide pour ne traiter que le mois de début"
    }
}

# A single month passed either way is a valid 1-month range.
if ($StartMonth -and -not $EndMonth) { $EndMonth = $StartMonth }
if ($EndMonth -and -not $StartMonth) { $StartMonth = $EndMonth }

$exitCodes = @{}

function Invoke-Platforms {
    foreach ($name in $platforms.Keys) {
        Write-Host "`n=== $name ===" -ForegroundColor Cyan
        if ($name -ne "Iuvo") {
            & $python -m $platforms[$name]
            $exitCodes[$name] = $LASTEXITCODE
            continue
        }
        # No REPORT_DATE_MONTHS handling: one run per month (the session is reused while still valid).
        $exitCodes[$name] = 0
        $months = if ($reportDates) { $reportDates } else { @($null) }
        foreach ($date in $months) {
            if ($date) { $env:REPORT_DATE = $date }
            & $python -m $platforms[$name]
            if ($LASTEXITCODE -ne 0) { $exitCodes[$name] = $LASTEXITCODE }
        }
    }
}

function Show-Summary {
    Write-Host "`n=== Summary ===" -ForegroundColor Cyan
    foreach ($name in $platforms.Keys) {
        $code = $exitCodes[$name]
        Write-Host ("{0,-7} {1}" -f "${name}:", $(if ($code -eq 0) { "OK" } else { "FAILED (exit $code)" }))
    }
}

if (-not $StartMonth -and -not $EndMonth) {
    Remove-Item Env:\REPORT_DATE -ErrorAction SilentlyContinue
    Invoke-Platforms
    Show-Summary
    exit 0
}

$monthPattern = '^(0[1-9]|1[0-2])/\d{4}$'
if ($StartMonth -notmatch $monthPattern) {
    Write-Host "StartMonth '$StartMonth' n'est pas au format MM/AAAA." -ForegroundColor Red
    exit 1
}
if ($EndMonth -notmatch $monthPattern) {
    Write-Host "EndMonth '$EndMonth' n'est pas au format MM/AAAA." -ForegroundColor Red
    exit 1
}

$startParts = $StartMonth -split '/'
$endParts = $EndMonth -split '/'
$current = Get-Date -Year ([int]$startParts[1]) -Month ([int]$startParts[0]) -Day 1
$end = Get-Date -Year ([int]$endParts[1]) -Month ([int]$endParts[0]) -Day 1

if ($current -gt $end) {
    Write-Host "StartMonth ($StartMonth) est après EndMonth ($EndMonth)." -ForegroundColor Red
    exit 1
}

$reportDates = @()
while ($current -le $end) {
    $lastDay = $current.AddMonths(1).AddDays(-1)
    $reportDates += $lastDay.ToString("dd/MM/yyyy")
    $current = $current.AddMonths(1)
}

# One login/browser session, reused for every month (see mintos_get_session.py/
# lande_get_session.py's REPORT_DATE_MONTHS handling) instead of relaunching
# the browser and logging in again for each month.
$env:REPORT_DATE_MONTHS = $reportDates -join ","
Write-Host "`n=== $($reportDates.Count) mois ($StartMonth -> $EndMonth), une seule connexion réutilisée ===" -ForegroundColor Yellow
Invoke-Platforms

Remove-Item Env:\REPORT_DATE_MONTHS -ErrorAction SilentlyContinue
Remove-Item Env:\REPORT_DATE -ErrorAction SilentlyContinue

Show-Summary
