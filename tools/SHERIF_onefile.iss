#ifndef AppExe
  #error AppExe is required
#endif
#ifndef OutputDir
  #error OutputDir is required
#endif
#ifndef AppVersion
  #error AppVersion is required
#endif
#ifndef AppVersionFile
  #error AppVersionFile is required
#endif
#ifndef WorkerExe
  #error WorkerExe is required
#endif
#ifndef PublicKeys
  #error PublicKeys is required
#endif
#ifndef BaselineEnvelope
  #error BaselineEnvelope is required
#endif
#ifndef UpdateChannel
  #error UpdateChannel is required
#endif
#ifndef AutomaticPolicy
  #error AutomaticPolicy is required
#endif
#ifndef Uninstallable
#define Uninstallable "yes"
#endif
[Setup]
AppId={{D5CE4E29-AD76-480E-A90D-34A987D2DE83}
AppName=SHERIF
AppVersion={#AppVersion}
DefaultDirName=D:\POS
DefaultGroupName=SHERIF
PrivilegesRequired=lowest
UsePreviousAppDir=yes
OutputDir={#OutputDir}
OutputBaseFilename=SHERIF_Setup
Compression=lzma2
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
Uninstallable={#Uninstallable}
CreateUninstallRegKey={#Uninstallable}
[Files]
Source: "{#AppVersionFile}"; DestDir: "{app}"; DestName: "APP_VERSION.json"; Flags: ignoreversion
Source: "{#AppExe}"; DestDir: "{app}"; DestName: "pos.exe"; Flags: ignoreversion
Source: "{#WorkerExe}"; DestDir: "{app}"; DestName: "SHERIF_update_worker.exe"; Flags: ignoreversion
Source: "{#PublicKeys}"; DestDir: "{app}"; DestName: "update_public_keys.json"; Flags: ignoreversion uninsneveruninstall
Source: "{#BaselineEnvelope}"; DestDir: "{app}\.updates\sherif"; DestName: "last-good-envelope.json"; Flags: ignoreversion uninsneveruninstall
Source: "{#UpdateChannel}"; DestDir: "{app}"; DestName: "SHERIF_UPDATE_CHANNEL.json"; Flags: onlyifdoesntexist uninsneveruninstall
Source: "{#AutomaticPolicy}"; DestDir: "{app}\.updates"; DestName: "automatic.json"; Flags: onlyifdoesntexist uninsneveruninstall
[Icons]
Name: "{group}\SHERIF"; Filename: "{app}\pos.exe"
Name: "{autodesktop}\SHERIF"; Filename: "{app}\pos.exe"
[Code]


