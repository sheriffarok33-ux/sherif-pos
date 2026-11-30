#ifndef AppExe
  #error AppExe is required
#endif
#ifndef OutputDir
  #error OutputDir is required
#endif
#ifndef WorkerExe
  #error WorkerExe is required
#endif
#ifndef UpdateKeys
  #error UpdateKeys is required
#endif
#ifndef BaselineEnvelope
  #error BaselineEnvelope is required
#endif
[Setup]
AppId={{D5CE4E29-AD76-480E-A90D-34A987D2DE83}
AppName=SHERIF
AppVersion=1.0.5
DefaultDirName={localappdata}\Programs\SHERIF
DefaultGroupName=SHERIF
PrivilegesRequired=lowest
UsePreviousAppDir=no
OutputDir={#OutputDir}
OutputBaseFilename=SHERIF_Setup
Compression=lzma2
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
Uninstallable=not IsIsolatedTest
CreateUninstallRegKey=not IsIsolatedTest
[Files]
Source: "{#AppExe}"; DestDir: "{app}"; DestName: "pos.exe"; Flags: ignoreversion
Source: "{#WorkerExe}"; DestDir: "{app}"; DestName: "sherif_update_worker.exe"; Flags: ignoreversion
Source: "{#UpdateKeys}"; DestDir: "{app}"; DestName: "update_public_keys.json"; Flags: onlyifdoesntexist
Source: "{#BaselineEnvelope}"; DestDir: "{app}\.updates\sherif"; DestName: "last-good-envelope.json"; Flags: onlyifdoesntexist
[Icons]
Name: "{group}\SHERIF"; Filename: "{app}\pos.exe"; Check: not IsIsolatedTest
Name: "{autodesktop}\SHERIF"; Filename: "{app}\pos.exe"; Check: not IsIsolatedTest
[Code]
function IsIsolatedTest: Boolean;
var I: Integer;
begin
  Result := False;
  for I := 1 to ParamCount do
    if CompareText(ParamStr(I), '/SHERIF-ISOLATED-TEST') = 0 then Result := True;
end;
