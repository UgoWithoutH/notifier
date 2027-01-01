<#
Runs the manual-login helpers for Mintos, Lande, Twino and Iuvo, one
after the other. The first three also run in the "Diversification Reports (anti-bot)"
workflow; use this script for a local run or if a platform fails there.
Iuvo's reCAPTCHA has to be ticked by hand here (its own GitHub job ticks it).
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

Set-Location $PSScriptRoot

if (-not $StartMonth -and -not $EndMonth) {
    $StartMonth = Read-Host "Mois de début (MM/AAAA), ou laissez vide pour le mois en cours"
    if ($StartMonth) {
        $EndMonth = Read-Host "Mois de fin (MM/AAAA, inclus), ou laissez vide pour ne traiter que le mois de début"
    }
}

# A single month passed either way is a valid 1-month range.
if ($StartMonth -and -not $EndMonth) { $EndMonth = $StartMonth }
if ($EndMonth -and -not $StartMonth) { $StartMonth = $EndMonth }

function Invoke-Platforms {
    Write-Host "=== Mintos ===" -ForegroundColor Cyan
    .\.venv\Scripts\python.exe -m diversification.mintos_get_session
    $script:mintosExit = $LASTEXITCODE

    Write-Host "`n=== Lande ===" -ForegroundColor Cyan
    .\.venv\Scripts\python.exe -m diversification.lande_get_session
    $script:landeExit = $LASTEXITCODE

    Write-Host "`n=== Twino ===" -ForegroundColor Cyan
    .\.venv\Scripts\python.exe -m diversification.twino_get_session
    $script:twinoExit = $LASTEXITCODE

    Write-Host "`n=== Iuvo ===" -ForegroundColor Cyan
    # No REPORT_DATE_MONTHS handling: one run per month (the session is reused while still valid).
    $script:iuvoExit = 0
    $months = if ($reportDates) { $reportDates } else { @($null) }
    foreach ($date in $months) {
        if ($date) { $env:REPORT_DATE = $date }
        .\.venv\Scripts\python.exe -m diversification.iuvo_diversification
        if ($LASTEXITCODE -ne 0) { $script:iuvoExit = $LASTEXITCODE }
    }
}

if (-not $StartMonth -and -not $EndMonth) {
    Remove-Item Env:\REPORT_DATE -ErrorAction SilentlyContinue
    Invoke-Platforms

    Write-Host "`n=== Summary ===" -ForegroundColor Cyan
    Write-Host ("Mintos: {0}" -f $(if ($mintosExit -eq 0) { "OK" } else { "FAILED (exit $mintosExit)" }))
    Write-Host ("Lande:  {0}" -f $(if ($landeExit -eq 0) { "OK" } else { "FAILED (exit $landeExit)" }))
    Write-Host ("Twino:  {0}" -f $(if ($twinoExit -eq 0) { "OK" } else { "FAILED (exit $twinoExit)" }))
    Write-Host ("Iuvo:   {0}" -f $(if ($iuvoExit -eq 0) { "OK" } else { "FAILED (exit $iuvoExit)" }))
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

Write-Host "`n=== Summary ===" -ForegroundColor Cyan
Write-Host ("Mintos: {0}" -f $(if ($mintosExit -eq 0) { "OK" } else { "FAILED (exit $mintosExit)" }))
Write-Host ("Lande:  {0}" -f $(if ($landeExit -eq 0) { "OK" } else { "FAILED (exit $landeExit)" }))
Write-Host ("Twino:  {0}" -f $(if ($twinoExit -eq 0) { "OK" } else { "FAILED (exit $twinoExit)" }))
Write-Host ("Iuvo:   {0}" -f $(if ($iuvoExit -eq 0) { "OK" } else { "FAILED (exit $iuvoExit)" }))
