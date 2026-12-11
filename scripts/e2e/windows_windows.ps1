# Windows window-focus driver for scripts/e2e/bundle_e2e.py (--drive-windows).
#
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File windows_windows.ps1 DWELL ROUNDS TITLE...
#
# Creates one top-level WinForms window per TITLE, focuses each in turn for
# DWELL seconds, ROUNDS times over, and prints the log as JSON on stdout:
# [{"title": "...", "at": <epoch seconds>}, ..., {"title": null, "at": ...}].
# A focus is logged only once GetForegroundWindow() is that window, so the log
# reflects focus the watcher can actually see, never an attempt.
param(
    [double]$Dwell,
    [int]$Rounds,
    [Parameter(ValueFromRemainingArguments = $true)][string[]]$Titles
)
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Windows.Forms
Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class AwE2eWin {
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, IntPtr pid);
    [DllImport("user32.dll")] public static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool fAttach);
    [DllImport("kernel32.dll")] public static extern uint GetCurrentThreadId();
}
"@

function Get-Epoch { [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0 }

function Pump([double]$Seconds) {
    $end = [DateTime]::UtcNow.AddSeconds($Seconds)
    while ([DateTime]::UtcNow -lt $end) {
        [System.Windows.Forms.Application]::DoEvents()
        Start-Sleep -Milliseconds 50
    }
}

function Say([string]$m) { [Console]::Error.WriteLine("[driver] $m") }
Say "compiled; creating forms"
$forms = @{}
foreach ($t in $Titles) {
    $f = New-Object System.Windows.Forms.Form
    $f.Text = $t
    $f.Width = 400
    $f.Height = 200
    $f.StartPosition = "CenterScreen"
    $f.Show()
    $forms[$t] = $f
}
Say "forms shown"
Pump 1
Say "pumped"

function Focus-Window($form) {
    # A background process may not take the foreground directly: attach this
    # thread's input to the current foreground window's thread for the call.
    # (An Alt key event is the other known trick, but its release opens the
    # system menu's modal loop and hangs DoEvents.)
    $fg = [AwE2eWin]::GetForegroundWindow()
    $fgThread = [AwE2eWin]::GetWindowThreadProcessId($fg, [IntPtr]::Zero)
    $me = [AwE2eWin]::GetCurrentThreadId()
    $attached = $false
    if ($fgThread -ne 0 -and $fgThread -ne $me) {
        $attached = [AwE2eWin]::AttachThreadInput($me, $fgThread, $true)
    }
    try {
        $form.Activate()
        [void][AwE2eWin]::SetForegroundWindow($form.Handle)
    }
    finally {
        if ($attached) { [void][AwE2eWin]::AttachThreadInput($me, $fgThread, $false) }
    }
    $deadline = [DateTime]::UtcNow.AddSeconds(10)
    while ([DateTime]::UtcNow -lt $deadline) {
        [System.Windows.Forms.Application]::DoEvents()
        if ([AwE2eWin]::GetForegroundWindow() -eq $form.Handle) { return $true }
        Start-Sleep -Milliseconds 100
    }
    return $false
}

$log = @()
try {
    for ($r = 0; $r -lt $Rounds; $r++) {
        foreach ($t in $Titles) {
            if (-not (Focus-Window $forms[$t])) {
                [Console]::Error.WriteLine("window $t never became the foreground window")
                exit 3
            }
            Say "focused $t"
            $log += [pscustomobject]@{ title = $t; at = (Get-Epoch) }
            Pump $Dwell
        }
    }
    $log += [pscustomobject]@{ title = $null; at = (Get-Epoch) }
}
finally {
    foreach ($f in $forms.Values) { $f.Close() }
}
ConvertTo-Json -InputObject @($log) -Compress
