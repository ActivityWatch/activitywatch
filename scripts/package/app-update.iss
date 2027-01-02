// Inno [Code] for updates that the app itself installs, included from aw-tauri.iss after [Code].
//
// Tauri's updater starts this installer and ends the app at once. It passes /UPDATE, and
// from aw-tauri's tauri.conf.json (plugins.updater.windows.installerArgs) the switches for
// a silent install. Versions without those switches show the normal wizard instead.

function IsSilentAppUpdate: Boolean;
var
  I: Integer;
begin
  Result := False;
  for I := 1 to ParamCount do
    if CompareText(ParamStr(I), '/UPDATE') = 0 then
      Result := WizardSilent;
end;

function InstalledExe: String;
begin
  Result := '';
  if RegQueryStringValue(HKA,
    'Software\Microsoft\Windows\CurrentVersion\Uninstall\{#Copy(SetupSetting("AppId"), 2)}_is1',
    'Inno Setup: App Path', Result) then
    Result := AddBackslash(Result) + '{#MyAppExeName}';
  if not FileExists(Result) then
    Result := '';
end;

function InitializeSetup: Boolean;
begin
  Result := True;
  // The app also runs from the zip, and then there is no installation to update.
  if IsSilentAppUpdate and (InstalledExe = '') then
    Result := MsgBox('This copy of {#MyAppName} was not installed with the installer, so it cannot update itself.' + #13#10#13#10 +
      'Install version {#MyAppVersion} now? Your recorded data is kept.', mbConfirmation, MB_YESNO) = IDYES;
end;

// Runs after a failed install too: the version that is still there then goes on recording.
procedure DeinitializeSetup;
var
  ResultCode: Integer;
begin
  if not IsSilentAppUpdate or (InstalledExe = '') then
    Exit;
  // As the signed-in user: an installation for all users runs Setup elevated.
  if not ExecAsOriginalUser(InstalledExe, '', ExtractFileDir(InstalledExe), SW_SHOWNORMAL, ewNoWait, ResultCode) then
    Log('Could not start {#MyAppName}: ' + SysErrorMessage(ResultCode));
end;
