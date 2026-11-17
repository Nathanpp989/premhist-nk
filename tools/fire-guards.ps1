# fire-guards.ps1 - make each Describe guard fire once, deliberately.
#
# Sixteen of seventeen guards have never fired on a real plant; three were shipped the same day
# this was written. A guard that has only ever run against a fixture is a guard nobody has seen
# work. Each request below is aimed at exactly one of them.
#
#     powershell -ExecutionPolicy Bypass -File .\fire-guards.ps1
#
# Read-only except where PremHist's own dry run is switched on. Nothing is approved; every draft
# is thrown away. Allow ~45-90 s per request: each one calls the model, and a request answered
# with a scope proposal is asked a second time with that scope accepted, so it costs two.
param(
    [string]$Describe = "http://127.0.0.1:4060",
    [string]$Premhist = "http://127.0.0.1:4050",
    [string]$Out      = (Join-Path $env:TEMP "fire-guards"),
    # A 503 is retried only when the attempt failed faster than this. Above it the engine has
    # spent its budget and a second attempt spends another, which is where most of a 33-minute
    # run went. The calc budget is 150 s, so anything near that is not a transient.
    [int]$RetryUnderSecs = 60,
    # Which cases to run. The whole set is nine requests plus a follow-through for every scope
    # proposal, and each leg is bounded by the engine's 150 s budget - so a full run is tens of
    # minutes however fast the fixes make it, and re-checking ONE case after a change cost the
    # same as checking all of them. Names are matched loosely: -Case state will run state-absent
    # and state-rule.
    [string[]]$Case = @()
)

$ErrorActionPreference = "Continue"
$script:Started = Get-Date
New-Item -ItemType Directory -Force -Path $Out | Out-Null

# Everything printed here is ALSO written to a file, because a console is not a reliable place
# to read from: on the machine this was written for, output from a child process (this script
# run as `powershell -File ...`, git, python) never reached the scrollback at all, while output
# from the session's own commands did. A tool whose findings exist only on a screen that may not
# show them is a tool that cannot be trusted to have run.
$script:Transcript = Join-Path $Out "fire-guards.txt"
"fire-guards $(Get-Date -Format s)" | Set-Content -Path $script:Transcript -Encoding UTF8
# Nine requests, each a model call, and a second call for any answered with a scope proposal.
# Every leg is bounded by the engine's 150 s budget, so a full run is tens of minutes whatever
# else is fixed. Use -Case to run one or two:
#
#     .\tools\fire-guards.ps1 -Case state-rule,preference
#
# The console shows nothing while a full run happens, because output from a child process does
# not reach the scrollback here, so the transcript read halfway through looks exactly like a
# finished run that stopped early - which is what happened twice. The last line says DONE. If
# it does not, it is still going. Run it in the session (not with `powershell -File`) to watch
# it live.
Add-Content -Path $script:Transcript -Encoding UTF8 -Value @"
Nine requests, each one a model call. Expect 8-12 minutes.
This file is written as it goes, so a read before the end shows a PARTIAL run.
It is finished only when the last line reads: DONE
"@
function Say([string]$text, [string]$colour = "") {
    if ($colour) { Write-Host $text -ForegroundColor $colour } else { Write-Host $text }
    Add-Content -Path $script:Transcript -Value $text -Encoding UTF8
}


# A deliberate refusal arrives as an HTTP error: routes_common maps needs_limits, no_draft and
# too_broad to 422 and llm_unavailable to 503. Invoke-RestMethod RAISES on those, so the first
# version of this script printed the exception and threw the answer away - the very answers it
# was written to collect. Three guards fired on the first real run and were reported as
# "FAILED". This is the reader diagnose-describe.ps1 has always used.
function Post-Json([string]$url, [string]$body, [int]$sec) {
    try {
        $r = Invoke-WebRequest -Uri $url -Method POST -Body $body -ContentType "application/json" `
                               -TimeoutSec $sec -UseBasicParsing
        return @{ code = [int]$r.StatusCode; body = [string]$r.Content }
    } catch {
        $code = 0; $text = $_.Exception.Message
        $resp = $_.Exception.Response
        if ($resp) {
            try { $code = [int]$resp.StatusCode } catch { }
            try {
                $sr = New-Object System.IO.StreamReader($resp.GetResponseStream())
                $text = $sr.ReadToEnd(); $sr.Close()
            } catch { }
        }
        if ($_.ErrorDetails -and $_.ErrorDetails.Message) { $text = $_.ErrorDetails.Message }
        return @{ code = $code; body = [string]$text }
    }
}

# Print one answer and hand back the row for the summary table.
function Show-Answer($res, [int]$code, [string]$case, [double]$secs) {
    if ($null -eq $res) {
        Say "  HTTP $code and no JSON" "Red"
        return [pscustomobject]@{ case = $case; http = $code; ok = ""; code = ""
                                  secs = $secs; repairs = ""; rules = "" }
    }
    $fired = @($res.note_rules) -join ", "
    $repairs = $res.authoring.repairs
    Say "  HTTP $code  ok=$($res.ok)  code=$($res.code)  ${secs}s  repairs=$repairs"
    if ($res.reason) { Say "    reason: $($res.reason)" }
    foreach ($m in @($res.missing)) { if ($m) { Say "    missing: $m" } }
    if ($fired) { Say "  RULES FIRED: $fired" "Green" }
    else        { Say "  no rule fired" "Yellow" }
    foreach ($nte in @($res.notes)) { if ($nte) { Say "    note: $nte" } }
    return [pscustomobject]@{ case = $case; http = $code; ok = $res.ok; code = $res.code
                              secs = $secs; repairs = $repairs; rules = $fired }
}

# request, engine, the rule it is aimed at, and what to look for in the answer
$cases = @(
    @{ n = "repair-cycle";   e = "calcs";    rule = "the REPAIR LOOP (dead for 43 bundles)"
       r = "write the hourly average of Flow back into the Flow attribute itself"
       look = "on the '+scope' row: authoring.repairs >= 1, from a 'cycle' or 'output_has_history' problem. The r47 run drafted this cleanly and never needed a repair, so the request now names the SAME attribute as both the source and the destination, which is what PremHist rejects." }
    @{ n = "threshold-word"; e = "calcs";    rule = "threshold.unstated"
       r = "flag when the bearing temperature is hot"
       look = "code: needs_limits - it asks for the number instead of inventing 90" }
    @{ n = "state-absent";   e = "calcs";    rule = "state.absent"
       r = "the run hours of the pump while it is Tripped"
       look = "a note naming the states the tag DOES report" }
    @{ n = "state-rule";     e = "displays"; rule = "state.rule (a repair, not a note)"
       r = "a lamp for the pump run state, red when it is Tripped"
       look = "the colour rule REMOVED from the symbol, and a note saying so" }
    @{ n = "band-threshold"; e = "displays"; rule = "threshold.rule_band"
       r = "a gauge of the flow, amber when it is high and red when it is very high"
       look = "the colour bands dropped, with a note that no number was given" }
    @{ n = "wrong-unit";     e = "calcs";    rule = "convention.unit / the dimension guard"
       r = "the average bearing temperature in cubic metres per hour"
       look = "a refusal naming the dimension, or a note about what this plant reads" }
    @{ n = "no-match";       e = "displays"; rule = "binding.no_match"
       r = "a trend of the reactor coolant inlet enthalpy"
       look = "a note that nothing in this historian matches it" }
    @{ n = "collision";      e = "calcs";    rule = "scope.collision"
       r = "the flow deviation of P-501"
       look = "a question listing the assets that carry that name, if more than one does" }
    @{ n = "preference";     e = "displays"; rule = "preference.name"
       r = "a trend of the pump discharge pressure"
       look = "a note if the plant has a better-named attribute for it" }
)

if ($Case.Count) {
    $want = $cases | Where-Object { $n = $_.n; ($Case | Where-Object { $n -like "*$_*" }).Count -gt 0 }
    if (-not $want) {
        Say "no case matches: $($Case -join ', ')" "Red"
        Say "the cases are: $(($cases | ForEach-Object { $_.n }) -join ', ')"
        return
    }
    $cases = @($want)
    Say "running $($cases.Count) of 9 cases: $(($cases | ForEach-Object { $_.n }) -join ', ')" "Cyan"
}

$rows = @()
foreach ($c in $cases) {
    Say ""
    Say ("=" * 78)
    Say "  $($c.n)  ->  $($c.rule)" "Cyan"
    Say "  request : $($c.r)"
    Say "  look for: $($c.look)" "DarkGray"
    $body = @{ request = $c.r; premhist_url = $Premhist; user = $env:USERNAME } |
               ConvertTo-Json -Depth 6
    $url = "$Describe/api/$($c.e)/draft"
    $t0 = Get-Date
    $got = Post-Json $url $body 200
    # 503 is llm_unavailable. A retry is worth it when the attempt failed FAST - the model was
    # loading, or busy with someone else - and worth nothing when it failed slowly, because a
    # slow 503 means the engine spent its whole budget and the retry will spend another. On one
    # real run four cases failed that way at 300-340 s each, which was 1,535 s of a 1,982 s run:
    # half of it was the retry of something that had already taken as long as it is allowed to.
    $firstSecs = ((Get-Date) - $t0).TotalSeconds
    if ($got.code -eq 503 -and $firstSecs -lt $RetryUnderSecs) {
        Say "  HTTP 503 after $([math]::Round($firstSecs,1))s - that is quick enough to be the model loading; trying once more" "Yellow"
        Start-Sleep -Seconds 10
        $got = Post-Json $url $body 200
    }
    elseif ($got.code -eq 503) {
        Say "  HTTP 503 after $([math]::Round($firstSecs,1))s - the engine used its whole budget, so a retry would too; not retrying" "Yellow"
    }
    $secs = [math]::Round(((Get-Date) - $t0).TotalSeconds, 1)
    Set-Content -Path (Join-Path $Out "$($c.n).json") -Value $got.body -Encoding UTF8
    $res = $null
    try { $res = $got.body | ConvertFrom-Json } catch { }
    if ($null -eq $res -and $got.body) {
        Say "  body: $($got.body.Substring(0, [Math]::Min(160, $got.body.Length)))" "DarkGray"
    }
    $rows += Show-Answer $res $got.code $c.n $secs

    # R240: a draft for a scope the person did not pick is a PROPOSAL, and the answer stops there.
    # On the first real run two cases ended that way - repair-cycle and state-absent - so the guard
    # each was aimed at was never reached: the engine never got as far as asking PremHist to
    # validate a body. That is the planner working, not a dead end, and the viewer's next move is
    # a click. `context.scope_try` IS that click, so the script makes it: post the same request
    # again, pinned to the scope the proposal named. Without this leg the repair loop cannot be
    # tested from here at all, which is why it had still never been seen to run.
    if ($res -and $res.code -eq "scope_proposal" -and $res.scope_proposal.scope) {
        $lbl = $res.scope_proposal.label
        Say "  -> it proposed $lbl; accepting that scope and asking again" "Cyan"
        # The proposal's own document goes back as `current`, which is what the viewer sends:
        # the person accepted a calc they had just read, so the engine keeps it rather than
        # drafting the request again from nothing. That matters because the model is not
        # deterministic - the same request has produced "Hourly Flow Average" and "Hourly Flow
        # Avg" - so a redraft means the person reviewed one calc and approved another. The
        # engine compares the two and says so when they differ, and that comparison has never
        # run anywhere: not in the field, and not here while this script sent no document.
        if ($res.document) { Say "    sending back the proposal's own document, as the viewer does" "DarkGray" }
        $body2 = @{ request = $c.r; premhist_url = $Premhist; user = $env:USERNAME
                    current = $res.document
                    context = @{ scope_try = $res.scope_proposal.scope } } |
                   ConvertTo-Json -Depth 12
        $t1 = Get-Date
        $got2 = Post-Json $url $body2 200
        $first2 = ((Get-Date) - $t1).TotalSeconds
        if ($got2.code -eq 503 -and $first2 -lt $RetryUnderSecs) {
            Say "  HTTP 503 after $([math]::Round($first2,1))s - trying once more" "Yellow"
            Start-Sleep -Seconds 10
            $got2 = Post-Json $url $body2 200
        }
        elseif ($got2.code -eq 503) {
            Say "  HTTP 503 after $([math]::Round($first2,1))s - not retrying; the budget is already spent" "Yellow"
        }
        $secs2 = [math]::Round(((Get-Date) - $t1).TotalSeconds, 1)
        Set-Content -Path (Join-Path $Out "$($c.n)-scoped.json") -Value $got2.body -Encoding UTF8
        $res2 = $null
        try { $res2 = $got2.body | ConvertFrom-Json } catch { }
        $rows += Show-Answer $res2 $got2.code "$($c.n) +scope" $secs2
        if ($res2.scope_change) { Say "    scope_change: $($res2.scope_change)" "Green" }
        if ($res2.notes -match "differs from the one you reviewed") {
            Say "    THE MODEL CHANGED THE DRAFT between the proposal and the accept" "Yellow"
        }
    }
    Start-Sleep -Seconds 3        # let the local model settle between requests
}

Say ""
Say ("=" * 78)
$table = ($rows | Format-Table -AutoSize | Out-String).TrimEnd()
Say $table
Say "Full answers : $Out"
Say "This summary : $script:Transcript"
Say "Now run      : python-describe\python.exe tools\describe-report.py"
Say ""
$mins = [math]::Round(((Get-Date) - $script:Started).TotalMinutes, 1)
$slow = $rows | Sort-Object -Property secs -Descending | Select-Object -First 3
Say "DONE  ($($rows.Count) rows in $mins min, started $($script:Started.ToString('HH:mm:ss')), finished $(Get-Date -Format HH:mm:ss))" "Green"
Say ("slowest: " + (($slow | ForEach-Object { "$($_.case) $($_.secs)s" }) -join ", "))
