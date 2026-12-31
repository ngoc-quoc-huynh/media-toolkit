[Setup]
AppId=media-toolkit
AppName=Media Toolkit
AppVersion={#Version}
AppPublisher=Ngoc Quoc Huynh
PrivilegesRequired=lowest
DefaultDirName={localappdata}\Programs\Media Toolkit
DisableDirPage=yes
DisableProgramGroupPage=yes
ArchitecturesAllowed=x64compatible
MinVersion=10.0
ChangesEnvironment=yes
CloseApplications=no
SetupMutex=MediaToolkitSetup
SolidCompression=yes
WizardStyle=modern

[Messages]
FinishedLabelNoIcons=Open a new PowerShell window and run media --help.

; Switch versions last. The old launcher can still be running during an update.
[Files]
Source: "{#App}\runtime-{#Version}\*"; DestDir: "{app}\runtime-{#Version}"; Flags: ignoreversion recursesubdirs
Source: "{#App}\media.exe"; DestDir: "{app}"; Flags: onlyifdoesntexist
Source: "{#App}\version.txt"; DestDir: "{app}"; Flags: ignoreversion

[UninstallDelete]
Type: files; Name: "{app}\.last-update-check"

[Code]
const
  Settings = 'Software\Media Toolkit';

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Previous: String;
begin
  Result := '';
  if DirExists(ExpandConstant('{app}')) and
     (not RegQueryStringValue(HKCU,
        'Software\Microsoft\Windows\CurrentVersion\Uninstall\media-toolkit_is1',
        'InstallLocation', Previous) or
      (CompareText(AddBackslash(ExpandConstant('{app}')), AddBackslash(Previous)) <> 0)) then
    Result := 'Choose a new folder or move the existing Media Toolkit folder first.';
end;

procedure UpdatePath(Installing: Boolean);
var
  Path, Entry: String;
  Position: Integer;
begin
  Entry := ExpandConstant('{app}');
  if not Installing and not RegValueExists(HKCU, Settings, 'AddedPath') then exit;
  if not RegQueryStringValue(HKCU, 'Environment', 'Path', Path) then
  begin
    if RegValueExists(HKCU, 'Environment', 'Path') then
      RaiseException('Could not read your PATH.');
    Path := '';
  end;
  Position := Pos(Lowercase(';' + Entry + ';'), Lowercase(';' + Path + ';'));
  if Installing then
  begin
    if Position > 0 then exit;
    if Path <> '' then Path := Path + ';';
    Path := Path + Entry;
    if not RegWriteStringValue(HKCU, Settings, 'AddedPath', Entry) then
      RaiseException('Could not record the PATH change.');
  end
  else if Position > 0 then
  begin
    if Position = 1 then
      Delete(Path, 1, Length(Entry) + 1)
    else
      Delete(Path, Position - 1, Length(Entry) + 1);
  end;
  if not RegWriteExpandStringValue(HKCU, 'Environment', 'Path', Path) then
    RaiseException('Could not update your PATH.');
  if not Installing then
  begin
    RegDeleteValue(HKCU, Settings, 'AddedPath');
    RegDeleteKeyIfEmpty(HKCU, Settings);
  end;
end;

procedure CurStepChanged(Step: TSetupStep);
begin
  if Step = ssPostInstall then UpdatePath(True);
end;

procedure CurUninstallStepChanged(Step: TUninstallStep);
begin
  if Step = usUninstall then UpdatePath(False);
end;
