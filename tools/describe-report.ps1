# describe-report.ps1 - run the Describe report so that its output can actually be READ.
#
# Run it IN the session, not with -File:
#
#     .\tools\describe-report.ps1
#     .\tools\describe-report.ps1 --since 2026-11-01
#     .\tools\describe-report.ps1 --engine displays --full
#
# WHY THIS EXISTS
# On the machine this package is for, output from a CHILD PROCESS never reaches the scrollback.
# `python-describe\python.exe tools\describe-report.py` is a child process, so running it prints
# one blank line and nothing else - the tool works perfectly and shows you nothing. That has now
# cost three separate occasions: fire-guards in r45, the report in r57, and the report again in
# r62, when the first real run of it printed nothing at all.
#
# tools\describe-report.cmd does not help: a .cmd is a child process too, and so is this file if
# you start it with `powershell -File`. What works is this script running INSIDE the session,
# capturing the interpreter's output and re-emitting it with Write-Host - output from the
# session's own commands does reach the scrollback. That is the same mechanism that makes
# fire-guards.ps1 readable.
#
# The report also writes itself to logs\describe-report.txt regardless, so `Get-Content` on that
# file is always available as a fallback.
#
# No param block ON PURPOSE. The report's own flags are `--since`, `--engine`, `--full` and the
# like, and PowerShell tries to bind anything starting with a dash to a parameter of THIS script
# before it ever reaches the interpreter - so a declared parameter turns `--engine displays` into
# a binding error about a parameter named "-engine". With no parameters declared there is nothing
# to bind to and everything lands in $args, which is forwarded untouched.

$ErrorActionPreference = "Continue"

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$root = Split-Path -Parent $here

$py = Join-Path $root "python-describe\python.exe"
if (-not (Test-Path $py)) { $py = Join-Path $root "python-mcp\python.exe" }
if (-not (Test-Path $py)) {
    Write-Host "Could not find the bundled Python in this install." -ForegroundColor Yellow
    Write-Host "Looked under $root for python-describe and python-mcp."
    Write-Host "Any Python 3 will do:  python tools\describe-report.py"
    exit 1
}

$reportPy = Join-Path $here "describe-report.py"
if (-not (Test-Path $reportPy)) {
    Write-Host "describe-report.py is not next to this script ($here)." -ForegroundColor Yellow
    exit 1
}

$call = @("-X", "utf8", "-B", $reportPy)
if ($args) { $call += $args }

# The interpreter is run with -X utf8, so what comes back is UTF-8 bytes. PowerShell decodes a
# native command's output with [Console]::OutputEncoding, which on this machine is the legacy
# code page - so the engine's own em dash arrived as three mis-decoded characters in the first
# field run. The file the report writes was always correct; only the console was wrong. Restored
# afterwards, because this setting belongs to the session and not to this script.
#
# This comment originally quoted the mangled characters. The suite's ASCII-only rule for .ps1
# files rejected it, correctly: PowerShell 5.1 mis-decodes a non-ASCII script, which is the very
# failure being described. A guard catching its own author is the guard working.
$prevOut = [Console]::OutputEncoding
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
try {
    # 2>&1 so a traceback is shown too. Without it a crash is as silent as the success was: the
    # interpreter writes to stderr, stderr is a child process's, and nothing reaches the screen.
    $lines = & $py @call 2>&1
    $code = $LASTEXITCODE
}
finally {
    try { [Console]::OutputEncoding = $prevOut } catch { }
}

foreach ($line in $lines) { Write-Host $line }

if ($code -ne 0) {
    Write-Host ""
    Write-Host "describe-report.py exited with code $code." -ForegroundColor Yellow
}
if (-not $lines) {
    # Nothing came back at all, which is not the swallowing problem - that is what this script
    # fixes - so say where to look rather than leaving another silent run to interpret.
    Write-Host "The report produced no output." -ForegroundColor Yellow
    Write-Host "Check that logs\ has calc_describe_log.jsonl or display_describe_log.jsonl in it:"
    Write-Host "    Get-ChildItem (Join-Path '$root' 'logs') -Filter *.jsonl"
}

exit $code
