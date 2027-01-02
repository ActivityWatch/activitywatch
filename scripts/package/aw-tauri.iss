; Inno Setup script for ActivityWatch (Tauri edition)
;
; This is separate from activitywatch-setup.iss (aw-qt) to avoid
; installation collisions. Uses a different AppId, install directory,
; and display name.

#define MyAppName "ActivityWatch (Tauri)"
#define MyAppVersion GetEnv('AW_VERSION')
#define MyAppPublisher "ActivityWatch Contributors"
#define MyAppURL "https://activitywatch.net/"
#define MyAppExeName "aw-tauri.exe"
#define MyAutostartName "aw-tauri"
#define RootDir "..\.."
#define DistDir "..\..\dist"
#define AWUpdateCheckBundle "tauri"

#pragma verboselevel 9

[Setup]
; IMPORTANT: Different AppId from aw-qt to allow side-by-side installation
AppId={{983D0855-08C8-46BD-AEFB-3924581C6703}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL="https://github.com/ActivityWatch/activitywatch/issues"
AppUpdatesURL="https://github.com/ActivityWatch/activitywatch/releases"
DefaultDirName={autopf}\ActivityWatch-Tauri
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir={#DistDir}
OutputBaseFilename=activitywatch-setup
SetupIconFile="{#RootDir}\aw-tauri\src-tauri\icons\icon.ico"
UninstallDisplayName={#MyAppName}
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma
SolidCompression=yes
WizardStyle=modern
InfoBeforeFile=privacy-before-install-tauri.txt

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "updatecheck"; Description: "Check for updates automatically"; GroupDescription: "Privacy";

[Files]
Source: "{#DistDir}\activitywatch\aw-tauri.exe"; DestDir: "{app}\aw-tauri"; Flags: ignoreversion
Source: "{#DistDir}\activitywatch\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "apply-update-check-opt-out.ps1"; Flags: dontcopy

[Icons]
; The app sends toasts under its Tauri identifier. Windows only shows toasts from
; an AppUserModelID that a Start Menu shortcut registers, and drops others silently.
; Must match "identifier" in aw-tauri/src-tauri/tauri.conf.json.
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; AppUserModelID: "net.activitywatch.tauri"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[InstallDelete]
; aw-tauri registers its own login item (HKCU Run value, "Start at login" in the tray).
; Installers up to v0.14.4 also added this shortcut, which the tray toggle cannot remove.
Type: files; Name: "{userstartup}\{#MyAppName}.lnk"; Check: not RunsAsSystem

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

[Code]
// aw-tauri registers its own login item at runtime (tauri-plugin-autostart), so the
// installer never created these values and would leave them behind. MyAutostartName
// matches the runtime name; the Research Edition build patches it to its own identity.
// Delete only when the Run command points at this installation (either installed copy
// of the executable, see [Files]): a portable copy that registered the same name keeps
// launching at sign-in. StartupApproved holds Task Manager's enabled/disabled flag for
// the same value. If autostart was turned off, the Run value is gone and nothing shows
// which copy owns a leftover StartupApproved flag, so it is left in place; without a
// Run value it launches nothing.
// HKCU cleanup covers only the account running the uninstaller, not other users of an
// all-users install. Named-profile login items are also outside this cleanup.
const
  RunKey = 'Software\Microsoft\Windows\CurrentVersion\Run';
  StartupApprovedKey = 'Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run';
  AutostartName = '{#MyAutostartName}';

function PointsAtThisInstall(Command: String): Boolean;
begin
  Command := Lowercase(Command);
  Result := (Pos(Lowercase(ExpandConstant('{app}\{#MyAppExeName}')), Command) > 0) or
            (Pos(Lowercase(ExpandConstant('{app}\aw-tauri\aw-tauri.exe')), Command) > 0);
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Command: String;
begin
  if CurUninstallStep <> usUninstall then
    Exit;
  if RegQueryStringValue(HKCU, RunKey, AutostartName, Command) and
     PointsAtThisInstall(Command) then
  begin
    RegDeleteValue(HKCU, RunKey, AutostartName);
    RegDeleteValue(HKCU, StartupApprovedKey, AutostartName);
  end;
end;

#include "update-check-opt-out.iss"
#include "system-account.iss"
#include "app-update.iss"
