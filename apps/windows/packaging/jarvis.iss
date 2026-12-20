; Inno Setup 7 script for Jarvis Local Desktop Assistant
; Build relative to the repository root: iscc apps\windows\packaging\jarvis.iss

#define MyAppName "Jarvis"
#define MyAppVersion "1.1.0"
#define MyAppPublisher "Jarvis Contributors"
#define MyAppExeName "Jarvis.exe"

[Setup]
AppId={{8F3D4B72-6A1E-4C9B-B712-9C0A5E21D401}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
VersionInfoVersion={#MyAppVersion}.0

; Windows 10/11 x64 compatibility & per-user install by default
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes

; Output & licensing (strictly relative to repo root)
OutputDir=..\..\..\release
OutputBaseFilename=JarvisSetup-v{#MyAppVersion}
LicenseFile=..\..\..\LICENSE
UninstallDisplayName={#MyAppName}
UninstallDisplayIcon={app}\{#MyAppExeName}

; Fast low-memory compression for large PyInstaller bundles
Compression=lzma2
SolidCompression=no
LZMANumBlockThreads=4
WizardStyle=modern

; Clean upgrade handling without forcing OS restart
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "..\..\..\dist\Jarvis\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\..\..\THIRD-PARTY-LICENSES.txt"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent
