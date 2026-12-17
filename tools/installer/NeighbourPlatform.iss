#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif
#ifndef StageDir
  #define StageDir "..\..\.runtime\windows-installer\stage"
#endif
#ifndef DistDir
  #define DistDir "..\..\.runtime\windows-installer\dist"
#endif
#ifndef IconFile
  #define IconFile "..\..\.runtime\windows-installer\stage\neighbour-avatar.ico"
#endif

[Setup]
AppId={{8D6E41C4-12D3-4B1E-9E2E-7C59C8F50A11}
AppName=鄰伴智慧社區平台
AppVersion={#AppVersion}
AppVerName=鄰伴智慧社區平台 {#AppVersion}
AppPublisher=Neighbour Community Platform
AppPublisherURL=https://github.com/wcyhk/Neighbour-Cloud
DefaultDirName={localappdata}\Programs\NeighbourPlatform
DefaultGroupName=鄰伴智慧社區平台
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
DisableProgramGroupPage=yes
OutputDir={#DistDir}
OutputBaseFilename=Neighbour-Platform-Setup
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\NeighbourLauncher.exe
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes

[Languages]
#ifdef UseTraditionalChineseIsl
Name: "chinesetraditional"; MessagesFile: "compiler:Languages\ChineseTraditional.isl"
#else
Name: "english"; MessagesFile: "compiler:Default.isl"
#endif

[Tasks]
Name: "desktopicon"; Description: "在桌面建立「鄰伴智慧社區平台」捷徑"; GroupDescription: "其他圖示選項:"

[Files]
Source: "{#StageDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autodesktop}\鄰伴智慧社區平台"; Filename: "{app}\NeighbourLauncher.exe"; IconFilename: "{app}\neighbour-avatar.ico"; Comment: "開啟鄰伴智慧社區平台（有網自動連雲端 AI，斷網自動切換本機離線）"; Tasks: desktopicon
Name: "{autoprograms}\鄰伴智慧社區平台\鄰伴智慧社區平台"; Filename: "{app}\NeighbourLauncher.exe"; IconFilename: "{app}\neighbour-avatar.ico"
Name: "{autoprograms}\鄰伴智慧社區平台\鄰伴智慧社區平台（LED 直屏模式）"; Filename: "{app}\NeighbourLauncher.exe"; Parameters: "--led"; IconFilename: "{app}\neighbour-avatar.ico"
Name: "{autoprograms}\鄰伴智慧社區平台\鄰伴智慧社區平台（純離線模式）"; Filename: "{app}\NeighbourLauncher.exe"; Parameters: "--offline-only"; IconFilename: "{app}\neighbour-avatar.ico"
Name: "{autoprograms}\鄰伴智慧社區平台\停止鄰伴本機服務"; Filename: "{app}\NeighbourLauncher.exe"; Parameters: "--stop"; IconFilename: "{app}\neighbour-avatar.ico"
Name: "{autoprograms}\鄰伴智慧社區平台\檢查並更新鄰伴智慧社區平台"; Filename: "{app}\NeighbourLauncher.exe"; Parameters: "--check-update"; IconFilename: "{app}\neighbour-avatar.ico"
Name: "{autoprograms}\鄰伴智慧社區平台\解除安裝鄰伴智慧社區平台"; Filename: "{uninstallexe}"

[Run]
Filename: "{app}\NeighbourLauncher.exe"; Description: "立即開啟鄰伴智慧社區平台"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{app}\NeighbourLauncher.exe"; Parameters: "--stop --silent"; Flags: runhidden; RunOnceId: "StopNeighbourServer"
