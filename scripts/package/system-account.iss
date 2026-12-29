// Shared Inno [Code], included from activitywatch-setup.iss and aw-tauri.iss after [Code].

// Deployment tools (Intune, SCCM, Group Policy) run Setup as SYSTEM, for the people who
// sign in later. {userstartup} is then the Startup folder of SYSTEM, which never signs in,
// or it cannot be expanded at all and Setup stops with an error box, even with /VERYSILENT.
// The profile path, unlike the account name, is the same in every Windows language.
function RunsAsSystem: Boolean;
begin
  Result := Pos('\config\systemprofile', Lowercase(GetEnv('USERPROFILE'))) > 0;
end;
