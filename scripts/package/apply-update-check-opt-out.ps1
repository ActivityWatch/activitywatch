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

function Read-Utf8NoBom([string]$Path) {
    return [System.IO.File]::ReadAllText($Path, $Utf8NoBom)
}

function Apply-QtSettings([string]$Root) {
    $path = Join-Path $Root "activitywatch\aw-server\settings.json"
    $dir = Split-Path $path
    New-Item -ItemType Directory -Force -Path $dir | Out-Null

    $obj = $null
    if (Test-Path $path) {
        $raw = Read-Utf8NoBom $path
        if ($raw -and $raw.Trim().Length -gt 0) {
            $obj = $raw | ConvertFrom-Json
        }
    }
    # Mirror the Python spec: a non-object root (array/scalar) is replaced.
    if ($null -eq $obj -or $obj -isnot [System.Management.Automation.PSCustomObject]) {
        $obj = New-Object PSObject
    }

    $nrc = $obj.newReleaseCheckData
    if ($null -eq $nrc -or $nrc -isnot [System.Management.Automation.PSCustomObject]) {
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

function Test-HasEntries([string]$Dir) {
    # A folder that can't be listed counts as empty, as in the Python spec.
    try {
        if (-not (Test-Path $Dir)) { return $false }
        $names = @(Get-ChildItem -Force -Path $Dir | ForEach-Object { $_.Name } |
            Where-Object { $_ -notmatch "\.(migrating|migrated|pre-migration)-" })
        return $names.Count -gt 0
    } catch {
        return $false
    }
}

# The folder aw-tauri reads its config from: %LOCALAPPDATA%, unless only the
# Roaming folder of v0.14.0 has content (then aw-tauri moves that over, and a
# marker in the empty new folder would make it skip the old config). Mirrors
# choose_tauri_config_dir in apply_update_check_opt_out.py.
function Get-TauriConfigDir([string]$Local, [string]$Roaming) {
    $target = Join-Path $Local "activitywatch\aw-tauri"
    if ($Roaming) {
        $misplaced = Join-Path $Roaming "activitywatch\aw-tauri"
        if ((Test-HasEntries $misplaced) -and -not (Test-HasEntries $target)) {
            return $misplaced
        }
    }
    return $target
}

# Bare and quoted spellings name the same TOML key.
$UpdatesKey = '(?:updates|"updates"|''updates'')'
$CheckKey = '(?:check|"check"|''check'')'
$TableKey = '(?:[A-Za-z0-9_-]+|"(?:[^"\\\r\n]|\\.)*"|''[^''\r\n]*'')'
$TablePath = "[ \t]*$TableKey(?:[ \t]*\.[ \t]*$TableKey)*[ \t]*"
$NextTable = "(?m)^[ \t]*(?:\[$TablePath\]|\[\[$TablePath\]\])[ \t]*(?:#[^\r\n]*)?\r?$"
# Consume headers, comments and strings before square brackets. Array elements
# can look exactly like table headers, even with no trailing comma.
$TomlTokens = $NextTable + '|(?s)#[^\r\n]*|(?<multi>"""(?:[^"\\]|\\.|"(?!""))*"""(?:"{0,2})|''''''[\s\S]*?''''''(?:''{0,2}))|"(?:[^"\\\r\n]|\\.)*"|''[^''\r\n]*''|(?<bracket>[\[\]])'
$InlineTokens = '(?:^|,)[ \t]*(?:"(?:[^"\\\r\n]|\\.)*"|''[^''\r\n]*'')[ \t]*=|(?<str>"(?:[^"\\\r\n]|\\.)*"|''[^''\r\n]*'')'

function Get-SearchableToml([string]$Text) {
    $state = @{ Depth = 0 }
    return [regex]::Replace($Text, $TomlTokens, [System.Text.RegularExpressions.MatchEvaluator]{
        param($Match)
        $insideArray = $state.Depth -gt 0
        if ($Match.Groups['bracket'].Value -eq '[') {
            $state.Depth += 1
        } elseif ($Match.Groups['bracket'].Value -eq ']') {
            $state.Depth = [Math]::Max(0, $state.Depth - 1)
        }
        if ($insideArray -or $state.Depth -gt 0 -or $Match.Groups['multi'].Success) {
            return [regex]::Replace($Match.Value, '[^\r\n]', ' ')
        }
        return $Match.Value
    })
}

function Get-SearchableInlineToml([string]$Text) {
    return [regex]::Replace($Text, $InlineTokens, [System.Text.RegularExpressions.MatchEvaluator]{
        param($Match)
        if ($Match.Groups['str'].Success) {
            return (' ' * $Match.Length)
        }
        return $Match.Value
    })
}

function Get-InlineTableEnd([string]$Text, [int]$Start) {
    # Consume quoted strings/keys before the brace token.
    $tokens = $InlineTokens + '|(?<brace>[{}])'
    $depth = 0
    foreach ($token in [regex]::Matches($Text.Substring($Start), $tokens)) {
        if ($token.Groups['brace'].Value -eq '{') {
            $depth += 1
        } elseif ($token.Groups['brace'].Value -eq '}') {
            $depth -= 1
            if ($depth -eq 0) {
                return $Start + $token.Index
            }
        }
    }
    return -1
}

function Apply-TauriOptOut([string]$Dir) {
    $dir = $Dir
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    Write-Utf8NoBom (Join-Path $dir "disable-update-check") "true`n"

    $configPath = Join-Path $dir "config.toml"
    if (-not (Test-Path $configPath)) {
        return
    }
    $text = Read-Utf8NoBom $configPath
    $searchable = Get-SearchableToml $text
    $header = [regex]::Match($searchable, "(?m)^[ \t]*\[[ \t]*$UpdatesKey[ \t]*\][ \t]*(?:#[^\r\n]*)?\r?$")
    if ($header.Success) {
        $start = $header.Index + $header.Length
        $nxt = [regex]::Match($searchable.Substring($start), $NextTable)
        $end = if ($nxt.Success) { $start + $nxt.Index } else { $text.Length }
        $body = $searchable.Substring($start, $end - $start)
        $check = [regex]::Match($body, "(?m)^([ \t]*$CheckKey[ \t]*=[ \t]*)(true|false)\b")
        if ($check.Success) {
            $abs = $start + $check.Groups[2].Index
            $len = $check.Groups[2].Length
            $text = $text.Substring(0, $abs) + "false" + $text.Substring($abs + $len)
        } else {
            $text = $text.Substring(0, $start) + "`ncheck = false" + $text.Substring($start)
        }
    } else {
        # An inline table (updates = { ... }) already defines the table; appending
        # [updates] would make the file invalid TOML. Patch it in place instead.
        $nxt = [regex]::Match($searchable, $NextTable)
        $root = if ($nxt.Success) { $searchable.Substring(0, $nxt.Index) } else { $searchable }
        $inline = [regex]::Match($root, "(?m)^[ \t]*$UpdatesKey[ \t]*=[ \t]*\{")
        if ($inline.Success) {
            $brace = $text.IndexOf("{", $inline.Index)
            $close = if ($brace -ge 0) { Get-InlineTableEnd $text $brace } else { -1 }
            if ($brace -ge 0 -and $close -gt $brace) {
                $inner = $text.Substring($brace + 1, $close - $brace - 1)
                $check = [regex]::Match((Get-SearchableInlineToml $inner), "(?:^|,)([ \t]*$CheckKey[ \t]*=[ \t]*)(true|false)\b")
                if ($check.Success) {
                    $abs = $brace + 1 + $check.Groups[2].Index
                    $text = $text.Substring(0, $abs) + "false" + $text.Substring($abs + $check.Groups[2].Length)
                } elseif ($inner.Trim().Length -gt 0) {
                    $text = $text.Substring(0, $brace + 1) + " check = false," + $text.Substring($brace + 1)
                } else {
                    $text = $text.Substring(0, $brace + 1) + " check = false " + $text.Substring($brace + 1)
                }
            }
        } else {
            # Dotted keys define the table too, but only above the first header.
            $check = [regex]::Match($root, "(?m)^[ \t]*$UpdatesKey[ \t]*\.[ \t]*$CheckKey[ \t]*=[ \t]*(true|false)\b")
            $dotted = [regex]::Match($root, "(?m)^[ \t]*$UpdatesKey[ \t]*\.")
            if ($check.Success) {
                $value = $check.Groups[1]
                $text = $text.Substring(0, $value.Index) + "false" + $text.Substring($value.Index + $value.Length)
            } elseif ($dotted.Success) {
                $text = $text.Insert($dotted.Index, "updates.check = false`n")
            } else {
                if ($text.Length -gt 0 -and -not $text.EndsWith("`n")) {
                    $text += "`n"
                }
                $text += "`n[updates]`ncheck = false`n"
            }
        }
    }
    Write-Utf8NoBom $configPath $text
}

if ([string]::IsNullOrEmpty($LocalAppData)) {
    throw "LOCALAPPDATA is empty"
}
if ($Bundle -eq "qt") {
    Apply-QtSettings $LocalAppData
} else {
    Apply-TauriOptOut (Get-TauriConfigDir $LocalAppData $AppData)
}
