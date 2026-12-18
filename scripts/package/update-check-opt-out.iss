// Shared Inno [Code] for the update-check opt-out.
// Included from activitywatch-setup.iss and aw-tauri.iss after [Code].
// Requires:
//   #define AWUpdateCheckBundle "qt"   or "tauri"
//   a [Tasks] entry named "updatecheck" (checked by default)
//   Source: "apply-update-check-opt-out.ps1" in [Files] with Flags: dontcopy

procedure ApplyUpdateCheckOptOut;
var
  ScriptPath, Params: String;
  ResultCode: Integer;
begin
  if WizardIsTaskSelected('updatecheck') then
    Exit;

  ExtractTemporaryFile('apply-update-check-opt-out.ps1');
  ScriptPath := ExpandConstant('{tmp}\apply-update-check-opt-out.ps1');
  Params := '-NoProfile -ExecutionPolicy Bypass -File "' + ScriptPath + '" -Bundle {#AWUpdateCheckBundle}';
  if not ExecAsOriginalUser('powershell.exe', Params, '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
  begin
    Log('Failed to launch update-check opt-out helper');
    SuppressibleMsgBox('Could not save your update-check opt-out (the helper did not start). Disable it later in Settings > Check for new releases.', mbError, MB_OK, IDOK);
    Exit;
  end;
  if ResultCode <> 0 then
  begin
    Log('Update-check opt-out helper exited with code ' + IntToStr(ResultCode));
    SuppressibleMsgBox('Could not save your update-check opt-out (exit code ' + IntToStr(ResultCode) + '). Disable it later in Settings > Check for new releases.', mbError, MB_OK, IDOK);
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
    ApplyUpdateCheckOptOut;
end;
