# Persist the installer opt-out of automatic GitHub update checks.
# Mirrors scripts/package/apply_update_check_opt_out.py (the tested spec).
# Windows PowerShell 5.1 compatible (powershell.exe from Inno Setup).
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("qt", "tauri")]
    [string]$Bundle,

    [string]$LocalAppData = $env:LOCALAPPDATA,
    [string]$AppData = $env:APPDATA
)

$ErrorActionPreference = "Stop"
$Utf8NoBom = New-Object System.Text.UTF8Encoding $false

function Write-Utf8NoBom([string]$Path, [string]$Text) {
    [System.IO.File]::WriteAllText($Path, $Text, $Utf8NoBom)
}

function Apply-QtSettings([string]$Root) {
    $path = Join-Path $Root "activitywatch\aw-server\settings.json"
    $dir = Split-Path $path
    New-Item -ItemType Directory -Force -Path $dir | Out-Null

    $obj = $null
    if (Test-Path $path) {
        try {
            $raw = Get-Content -Raw -Path $path
            if ($raw -and $raw.Trim().Length -gt 0) {
                $obj = $raw | ConvertFrom-Json
            }
        } catch {
            $obj = $null
        }
    }
    if ($null -eq $obj) {
        $obj = New-Object PSObject
    }

    $nrc = $obj.newReleaseCheckData
    if ($null -eq $nrc) {
        $nrc = New-Object PSObject
        Add-Member -InputObject $nrc -NotePropertyName howOftenToCheck -NotePropertyValue 86400
        Add-Member -InputObject $nrc -NotePropertyName timesChecked -NotePropertyValue 0
        Add-Member -InputObject $nrc -NotePropertyName nextCheckTime -NotePropertyValue "1970-01-01T00:00:00.000Z"
        Add-Member -InputObject $nrc -NotePropertyName isEnabled -NotePropertyValue $false
    } else {
        $nrc | Add-Member -NotePropertyName isEnabled -NotePropertyValue $false -Force
        $names = @($nrc.PSObject.Properties.Name)
        if ($names -notcontains "howOftenToCheck") {
            $nrc | Add-Member -NotePropertyName howOftenToCheck -NotePropertyValue 86400
        }
        if ($names -notcontains "timesChecked") {
            $nrc | Add-Member -NotePropertyName timesChecked -NotePropertyValue 0
        }
        if ($names -notcontains "nextCheckTime") {
            $nrc | Add-Member -NotePropertyName nextCheckTime -NotePropertyValue "1970-01-01T00:00:00.000Z"
        }
    }
    $obj | Add-Member -NotePropertyName newReleaseCheckData -NotePropertyValue $nrc -Force
    Write-Utf8NoBom $path (($obj | ConvertTo-Json -Depth 8) + "`n")
}

function Apply-TauriOptOut([string]$Root) {
    $dir = Join-Path $Root "activitywatch\aw-tauri"
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    Write-Utf8NoBom (Join-Path $dir "disable-update-check") "true`n"

    $configPath = Join-Path $dir "config.toml"
    if (-not (Test-Path $configPath)) {
        return
    }
    $text = Get-Content -Raw -Path $configPath
    if ($text -match "(?im)^check\s*=\s*(true|false)\s*$") {
        $text = [regex]::Replace($text, "(?im)^check\s*=\s*(true|false)\s*$", "check = false", 1)
    } elseif ($text -match "(?im)^\[updates\]\s*$") {
        $text = [regex]::Replace($text, "(?im)^\[updates\]\s*$", "[updates]`ncheck = false", 1)
    } else {
        if ($text.Length -gt 0 -and -not $text.EndsWith("`n")) {
            $text += "`n"
        }
        $text += "`n[updates]`ncheck = false`n"
    }
    Write-Utf8NoBom $configPath $text
}

if ($Bundle -eq "qt") {
    if ([string]::IsNullOrEmpty($LocalAppData)) {
        throw "LOCALAPPDATA is empty"
    }
    Apply-QtSettings $LocalAppData
} else {
    if ([string]::IsNullOrEmpty($AppData)) {
        throw "APPDATA is empty"
    }
    Apply-TauriOptOut $AppData
}
