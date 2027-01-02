// Inno [Code] for updates that the app itself installs, included from aw-tauri.iss after [Code].
//
// On Windows, Tauri's updater downloads this installer, starts it with the switches of its
// own NSIS installers (/P /R /UPDATE /ARGS ...) and exits at once. Inno ignores those, so
// the user would get the whole wizard, and ActivityWatch would stay closed afterwards.
//
// With /UPDATE, Setup runs itself again with Inno's silent switches, waits, and starts
// ActivityWatch. A failed install starts the version that is still there.

function IsAppUpdate: Boolean;
var
  I: Integer;
begin
  Result := False;
  for I := 1 to ParamCount do
    if CompareText(ParamStr(I), '/UPDATE') = 0 then
      Result := True;
end;

function InitializeSetup: Boolean;
var
  AppDir, AppExe: String;
  ResultCode: Integer;
begin
  Result := True;
  if not IsAppUpdate then
    Exit;

  // The app also runs from the zip. There is nothing to replace then, so show the wizard.
  if not RegQueryStringValue(HKA,
    'Software\Microsoft\Windows\CurrentVersion\Uninstall\{#Copy(SetupSetting("AppId"), 2)}_is1',
    'Inno Setup: App Path', AppDir) then
    Exit;
  AppExe := AddBackslash(AppDir) + '{#MyAppExeName}';
  if not FileExists(AppExe) then
    Exit;

  // Without /UPDATE, or this would repeat forever. The directory, the tasks and "for all
  // users" are taken from the previous installation. /LOG leaves a log in %TEMP%.
  Result := False;
  if not Exec(ExpandConstant('{srcexe}'),
    '/SILENT /SUPPRESSMSGBOXES /NORESTART /FORCECLOSEAPPLICATIONS /NORESTARTAPPLICATIONS /LOG',
    '', SW_SHOW, ewWaitUntilTerminated, ResultCode) then
    Log('Could not start the silent update: ' + SysErrorMessage(ResultCode))
  else
    Log('The silent update exited with code ' + IntToStr(ResultCode));

  // As the signed-in user: an installation for all users runs this elevated.
  if not ExecAsOriginalUser(AppExe, '', AppDir, SW_SHOWNORMAL, ewNoWait, ResultCode) then
    Log('Could not start ActivityWatch: ' + SysErrorMessage(ResultCode));
end;
