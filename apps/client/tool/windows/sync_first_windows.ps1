# Spec #62 acceptance row 6 on the Windows seat (Feature #29): the candidate
# engine, built from -Source, with the Windows root boundary (the release
# bundle's anj_rootfs.dll). Every engine run is a one-shot RunLevel Limited
# task in the console session, unelevated as the client runs (native_test.ps1
# does the same); the SSH session only prepares, holds handles and kills.
#
#   -Mode purge   row 2: tool/sync_first_seed.dart seeds an incident-shaped
#                 profile, the first open is killed (TerminateProcess, the
#                 SIGKILL of tool/sync_first_purge.sh) after its first
#                 committed chunk, a second open finishes, verify checks it.
#   -Mode held    the purge with two staging names it must remove held open
#                 by another process without delete sharing: the rows go at
#                 once, the names wait on the pending list, nothing asks for
#                 attention; after release the next pass removes them.
#   -Mode live    rows 1 and the held-open pass on a live stack:
#                 tool/sync_first_windows_fixture.dart -Config (written by
#                 deploy/sync_first_windows_fixture.py).
#   -Mode test    flutter test -Tests (default test/sync_cleanup_test.dart)
#                 against the bundle's anj_rootfs.dll, with TEMP and TMP in
#                 -Work so that nothing is written outside C:\anj.
#
# -Work must be absent (disposable, under C:\anj); it is removed afterwards
# unless -Keep. Evidence (every step's output, sequence.txt with timestamps)
# goes to -Evidence. Exits 1 unless every claim passed.
param(
  [Parameter(Mandatory)][ValidateSet('purge', 'held', 'live', 'test')][string]$Mode,
  [string]$Source = 'C:\anj\work\client',
  [string]$Work = 'C:\anj\work\f29\run',
  [string]$Evidence = 'C:\anj\evidence\f29win\run',
  [string]$Config = '',
  [int]$Terminal = 1000,
  [int]$Downloads = 600,
  [int]$Timeout = 1800,
  [string[]]$Tests = @('test/sync_cleanup_test.dart'),
  [switch]$Keep
)
$ErrorActionPreference = 'Stop'
if (-not $Work.StartsWith('C:\anj\', 'OrdinalIgnoreCase') -or -not $Evidence.StartsWith('C:\anj\', 'OrdinalIgnoreCase')) {
  throw 'Work and Evidence must be under C:\anj'
}
$dart = 'C:\anj\toolchains\flutter-3.47.9\bin\cache\dart-sdk\bin\dart.exe'
$dll = Join-Path $Source 'build\windows\x64\runner\Release\anj_rootfs.dll'
foreach ($need in $dart, $dll) { if (-not (Test-Path $need)) { throw "missing $need (run build.ps1)" } }
if (Test-Path $Work) { throw "Work must not exist: $Work" }
New-Item -ItemType Directory -Force $Evidence | Out-Null
Get-ChildItem $Evidence -File | Remove-Item -Force
New-Item -ItemType Directory -Force (Split-Path $Work) | Out-Null
$taskPath = '\anj\'
$sequence = Join-Path $Evidence 'sequence.txt'
$script:failed = @()

function Note([string]$Text) {
  $line = '{0}  {1}' -f (Get-Date).ToString('yyyy-MM-ddTHH:mm:ss.fffzzz'), $Text
  Add-Content -Encoding utf8 $sequence $line
  # Never the pipeline: functions below return values.
  [Console]::Out.WriteLine($line)
}
function Claim([string]$Name, [bool]$Passed, $Detail) {
  $text = if ($null -ne $Detail) { " -- $(ConvertTo-Json -Compress -Depth 6 $Detail)" } else { '' }
  if ($Passed) { Note "PASS $Name$text" } else { Note "FAIL $Name$text"; $script:failed += $Name }
}

# The last lines of a file as plain strings (Get-Content's carry provider
# properties, which ConvertTo-Json would serialize).
function Tail-Text([string]$Path, [int]$Lines) {
  return ,@(Get-Content $Path -Tail $Lines | ForEach-Object { "$_" })
}

# The seed tool or the live fixture in a one-shot Limited task; returns the
# task name. Output goes to <Evidence>\<Name>.out.
function Start-Engine([string]$Name, [string]$Arguments) {
  $log = Join-Path $Evidence "$Name.out"
  return Start-Limited $Name ("set ANJ_ROOTFS_LIBRARY=$dll&& set PUB_CACHE=C:\anj\pub-cache&& set DART_SUPPRESS_ANALYTICS=true&& " +
    "`"$dart`" run $Arguments > `"$log`" 2>&1") "dart run $Arguments"
}
# A one-shot Limited task running [cmd] (a cmd.exe line) in -Source.
function Start-Limited([string]$Name, [string]$cmd, [string]$Label) {
  $a = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/d /c `"$cmd`"" -WorkingDirectory $Source
  $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
  $p = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
  $s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Seconds ($Timeout + 60))
  $task = "anj-f29-$Name"
  Register-ScheduledTask -TaskName $task -TaskPath $taskPath -Action $a -Principal $p -Settings $s -Force | Out-Null
  Start-ScheduledTask -TaskPath $taskPath -TaskName $task
  Note "started $Name (unelevated task): $Label"
  return $task
}
# Waits for the task; returns its exit code (the cmd line's).
function Wait-Engine([string]$Task, [int]$Seconds = $Timeout) {
  $deadline = (Get-Date).AddSeconds($Seconds)
  Start-Sleep 1
  while ((Get-ScheduledTask -TaskPath $taskPath -TaskName $Task).State -in 'Running', 'Queued') {
    if ((Get-Date) -gt $deadline) { Stop-ScheduledTask -TaskPath $taskPath -TaskName $Task; Note "TIMEOUT $Task"; break }
    Start-Sleep -Milliseconds 300
  }
  $code = (Get-ScheduledTaskInfo -TaskPath $taskPath -TaskName $Task).LastTaskResult
  Unregister-ScheduledTask -TaskPath $taskPath -TaskName $Task -Confirm:$false
  Note "finished $Task exit $code"
  return $code
}
function Run-Engine([string]$Name, [string]$Arguments) {
  return Wait-Engine (Start-Engine $Name $Arguments)
}
# The dart processes of this run (their command line names the work folder
# or the config): only those, never anything else on the seat.
function Get-OurDart {
  $marks = @($Work, $Config) | Where-Object { $_ }
  Get-CimInstance Win32_Process -Filter "Name = 'dart.exe' or Name = 'dartvm.exe' or Name = 'dartaotruntime.exe'" |
    Where-Object { $cl = $_.CommandLine; $cl -and ($marks | Where-Object { $cl.Contains($_) }) }
}
# The last JSON object an engine run printed (a line may start with
# `dart run`'s "Running build hooks..." before it).
function Read-Json([string]$Name) {
  $line = Get-Content (Join-Path $Evidence "$Name.out") | Where-Object { $_ -match '\{".*\}\s*$' } | Select-Object -Last 1
  if (-not $line) { return $null }
  return $line.Substring($line.IndexOf('{"')) | ConvertFrom-Json
}

# A second process holding [paths] open with FileShare.None (no delete
# sharing): Windows refuses every unlink of those files until it closes.
function Start-Holder([string[]]$Paths, [string]$Tag) {
  $ready = Join-Path $Evidence "holder-$Tag.ready"
  $release = Join-Path $Evidence "holder-$Tag.release"
  $done = Join-Path $Evidence "holder-$Tag.done"
  Remove-Item $ready, $release, $done -ErrorAction SilentlyContinue
  $list = ($Paths | ForEach-Object { "'" + $_.Replace("'", "''") + "'" }) -join ','
  $body = "`$h = foreach (`$p in @($list)) { [System.IO.File]::Open(`$p, 'Open', 'Read', 'None') }; " +
    "Set-Content -Encoding utf8 '$ready' ((Get-Date).ToString('o') + ' pid ' + `$PID); " +
    "while (-not (Test-Path '$release')) { Start-Sleep -Milliseconds 100 }; " +
    "`$h | ForEach-Object { `$_.Close() }; Set-Content -Encoding utf8 '$done' (Get-Date).ToString('o')"
  # Start-Process does not quote its arguments: the script goes encoded.
  $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes("# anj-f29-holder`n$body"))
  $proc = Start-Process powershell.exe -ArgumentList '-NoProfile', '-NonInteractive', '-EncodedCommand', $encoded -PassThru -WindowStyle Hidden
  $deadline = (Get-Date).AddSeconds(30)
  while (-not (Test-Path $ready)) {
    if ($proc.HasExited -or (Get-Date) -gt $deadline) { throw "holder $Tag did not open its files" }
    Start-Sleep -Milliseconds 100
  }
  Note "holder $Tag (pid $($proc.Id)) holds open with FileShare.None: $($Paths -join ', ')"
  foreach ($p in $Paths) {
    # The hold is real: deleting the name now is refused by Windows.
    try { [System.IO.File]::Delete($p); $refused = $false; $why = 'deleted' }
    catch { $refused = $true; $why = $_.Exception.InnerException.Message; if (-not $why) { $why = $_.Exception.Message } }
    Claim "held: Windows refuses to delete $(Split-Path $p -Leaf)" ($refused -and (Test-Path $p)) $why
  }
  return @{ Process = $proc; Release = $release; Done = $done; Tag = $Tag }
}
function Stop-Holder($Holder) {
  Set-Content $Holder.Release 'release'
  if (-not $Holder.Process.WaitForExit(30000)) { $Holder.Process.Kill(); throw "holder $($Holder.Tag) did not exit" }
  Note "holder $($Holder.Tag) released (closed at $(Get-Content $Holder.Done))"
}

$holders = @()
try {
  Note "mode $Mode, source $Source, dll $dll, dart $dart"
  Note "dll sha256 $((Get-FileHash $dll -Algorithm SHA256).Hash.ToLower())"
  switch ($Mode) {
    'purge' {
      $code = Run-Engine 'seed' "tool/sync_first_seed.dart seed $Work --terminal $Terminal --downloads $Downloads"
      if ($code -ne 0) { throw "seed failed ($code)" }
      Copy-Item (Join-Path $Work 'seed.json') $Evidence
      $staged = (Get-ChildItem (Join-Path $Work 'profile\staging') -Force).Count
      Note "seeded: $staged staging files"
      # First open: 3 s pause after each committed chunk; killed after the first.
      $task = Start-Engine 'open-1' "tool/sync_first_seed.dart open $Work --pause-ms 3000"
      $out = Join-Path $Evidence 'open-1.out'
      $deadline = (Get-Date).AddSeconds(600)
      # "chunk <step> <rows>" after each committed chunk; the first line may
      # follow dart run's "Running build hooks..." on the same line.
      while (-not ((Test-Path $out) -and (Select-String -Quiet -Pattern 'chunk \w+ \d+' $out))) {
        if ((Get-Date) -gt $deadline -or (Get-ScheduledTask -TaskPath $taskPath -TaskName $task).State -notin 'Running', 'Queued') { break }
        Start-Sleep -Milliseconds 100
      }
      $killed = $false
      if ((Test-Path $out) -and (Select-String -Quiet -Pattern 'chunk terminal \d+' $out)) {
        # Each of this run's dart processes and their children
        # (TerminateProcess, as SIGKILL on Linux).
        $victims = @(Get-OurDart)
        $all = Get-CimInstance Win32_Process
        $tree = @($victims)
        for ($i = 0; $i -lt $tree.Count; $i++) {
          $tree += @($all | Where-Object { $_.ParentProcessId -eq $tree[$i].ProcessId -and $_.ProcessId -notin $tree.ProcessId })
        }
        foreach ($v in $tree) { Stop-Process -Id $v.ProcessId -Force -ErrorAction SilentlyContinue }
        $killed = $victims.Count -gt 0
        Note "killed (Stop-Process -Force, $(($tree | ForEach-Object { "$($_.Name) $($_.ProcessId)" }) -join ', ')) after '$((Select-String -Pattern 'chunk \w+ \d+' $out | Select-Object -Last 1).Line)'"
      }
      $null = Wait-Engine $task 60
      Claim 'the first open was killed mid-purge' $killed (Tail-Text $out 5)
      # The manifest as the kill left it, for reading on the VM host.
      New-Item -ItemType Directory -Force (Join-Path $Evidence 'after-kill') | Out-Null
      Copy-Item (Join-Path $Work 'profile\manifest.sqlite*') (Join-Path $Evidence 'after-kill')
      $code = Run-Engine 'open-2' "tool/sync_first_seed.dart open $Work"
      Claim 'the second open finished' ($code -eq 0) (Tail-Text (Join-Path $Evidence 'open-2.out') 3)
      $code = Run-Engine 'verify' "tool/sync_first_seed.dart verify $Work"
      $verdict = Read-Json 'verify'
      if ($verdict) { $verdict | ConvertTo-Json -Compress -Depth 8 | Set-Content -Encoding utf8 (Join-Path $Evidence 'verify.json') }
      Claim 'verify: every claim passed' (($code -eq 0) -and $verdict -and -not $verdict.failed) $verdict.failed
    }
    'held' {
      $code = Run-Engine 'seed' "tool/sync_first_seed.dart seed $Work --terminal $Terminal --downloads $Downloads"
      if ($code -ne 0) { throw "seed failed ($code)" }
      Copy-Item (Join-Path $Work 'seed.json') $Evidence
      $seed = Get-Content (Join-Path $Work 'seed.json') | ConvertFrom-Json
      # A terminal row's download (cleanup rule, purge step 1) and an orphan
      # (step 3): both names the purge must remove.
      $terminalName = 'download-' + ('{0:x32}' -f 1)
      $orphanName = $seed.orphans[0]
      $stage = Join-Path $Work 'profile\staging'
      $held = @((Join-Path $stage $terminalName), (Join-Path $stage $orphanName))
      $holder = Start-Holder $held 'purge'; $holders += $holder
      $code = Run-Engine 'open-held' "tool/sync_first_seed.dart open $Work"
      Claim 'purge with names held open: the open finished' ($code -eq 0) (Tail-Text (Join-Path $Evidence 'open-held.out') 2)
      $code = Run-Engine 'state-held' "tool/sync_first_seed.dart state $Work"
      $s = Read-Json 'state-held'
      Claim 'held: the purge finished' ($s.purge.step -eq 'done') $s.purge
      Claim 'held: 0 terminal entries (the rows went at once)' ($s.terminalEntries -eq 0 -and $s.rowsUnderDeletedFolder -eq 0) $s.terminalEntries
      Claim 'held: both held names wait on the pending unlink list' (($s.pending -contains $terminalName) -and ($s.pending -contains $orphanName)) $s.pending
      Claim 'held: both held names are still in staging' (($s.stillInStaging -contains $terminalName) -and ($s.stillInStaging -contains $orphanName)) $s.stillInStaging
      Claim 'held: nothing needs attention' (@($s.attention).Count -eq 0 -and $s.header -ne 'Needs attention') @{ attention = $s.attention; header = $s.header }
      # A pass while still held: the names stay pending, nothing else changes.
      $code = Run-Engine 'pass-held' "tool/sync_first_seed.dart pass $Work"
      $s = Read-Json 'pass-held'
      Claim 'held: a pass while held keeps them pending, no row, no attention' (($code -eq 0) -and ($s.pending -contains $terminalName) -and $s.terminalEntries -eq 0 -and @($s.attention).Count -eq 0) @{ pending = $s.pending; header = $s.header }
      Stop-Holder $holder; $holders = @()
      $code = Run-Engine 'pass-released' "tool/sync_first_seed.dart pass $Work"
      $s = Read-Json 'pass-released'
      Claim 'released: the next pass removes both names; the pending list is empty' (($code -eq 0) -and @($s.pending).Count -eq 0 -and @($s.stillInStaging).Count -eq 0 -and -not (Test-Path $held[0]) -and -not (Test-Path $held[1])) @{ pending = $s.pending; stillInStaging = $s.stillInStaging }
      $code = Run-Engine 'verify' "tool/sync_first_seed.dart verify $Work"
      $verdict = Read-Json 'verify'
      if ($verdict) { $verdict | ConvertTo-Json -Compress -Depth 8 | Set-Content -Encoding utf8 (Join-Path $Evidence 'verify.json') }
      Claim 'released: verify passes every claim' (($code -eq 0) -and $verdict -and -not $verdict.failed) $verdict.failed
    }
    'test' {
      New-Item -ItemType Directory -Force $Work | Out-Null
      $flutter = 'C:\anj\toolchains\flutter-3.47.9\bin\flutter.bat'
      $log = Join-Path $Evidence 'test.out'
      $list = $Tests -join ' '
      $task = Start-Limited 'test' ("set TEMP=$Work&& set TMP=$Work&& set ANJ_ROOTFS_LIBRARY=$dll&& set PUB_CACHE=C:\anj\pub-cache&& " +
        "set FLUTTER_SUPPRESS_ANALYTICS=true&& call `"$flutter`" --suppress-analytics test --no-pub --concurrency=1 $list > `"$log`" 2>&1") "flutter test $list"
      $code = Wait-Engine $task
      $tail = Tail-Text $log 1
      Claim "flutter test $list" ($code -eq 0) $tail
    }
    'live' {
      if (-not $Config -or -not (Test-Path $Config)) { throw "missing -Config $Config" }
      $code = Run-Engine 'live' "tool/sync_first_windows_fixture.dart $Config"
      $result = Read-Json 'live'
      if ($result) { $result | ConvertTo-Json -Compress -Depth 10 | Set-Content -Encoding utf8 (Join-Path $Evidence 'client-result.json') }
      Claim 'live fixture: every claim passed' (($code -eq 0) -and $result -and -not $result.failed) $result.failed
    }
  }
} catch {
  Note "ERROR $($_.Exception.Message)"
  $script:failed += 'error'
} finally {
  foreach ($h in $holders) { try { Stop-Holder $h } catch { Note "holder cleanup: $($_.Exception.Message)" } }
  Get-OurDart | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; Note "stopped leftover $($_.Name) $($_.ProcessId)" }
  Get-ScheduledTask -TaskPath $taskPath -ErrorAction SilentlyContinue | Where-Object TaskName -like 'anj-f29-*' |
    Unregister-ScheduledTask -Confirm:$false -ErrorAction SilentlyContinue
  $sched = New-Object -ComObject Schedule.Service; $sched.Connect()
  try { $sched.GetFolder('\').DeleteFolder('anj', 0) } catch {}
  if (-not $Keep -and (Test-Path $Work)) {
    # Plain files and folders only (the seed makes no links that leave Work).
    cmd /d /c "rmdir /s /q `"$Work`"" | Out-Null
    Note "removed ${Work}: $(-not (Test-Path $Work))"
  }
}
if ($script:failed.Count) { Note "RESULT FAIL: $($script:failed -join '; ')"; exit 1 }
Note 'RESULT PASS'
