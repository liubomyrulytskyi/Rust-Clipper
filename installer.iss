; Inno Setup script — builds RustClipper-Setup.exe
[Setup]
AppName=Rust Clipper
AppVersion=1.0
AppPublisher=Rust Clipper
DefaultDirName={localappdata}\RustClipper
DefaultGroupName=Rust Clipper
PrivilegesRequired=lowest
OutputBaseFilename=RustClipper-Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
DisableProgramGroupPage=yes

[Languages]
Name: "ukrainian"; MessagesFile: "compiler:Languages\Ukrainian.isl"

[Tasks]
Name: "desktopicon"; Description: "Ярлик на Робочому столі"; Flags: checkedonce

[Files]
Source: "dist\RustClipper\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Icons]
Name: "{group}\Rust Clipper"; Filename: "{app}\RustClipper.exe"
Name: "{autodesktop}\Rust Clipper"; Filename: "{app}\RustClipper.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\RustClipper.exe"; Description: "Запустити Rust Clipper"; Flags: nowait postinstall skipifsilent
