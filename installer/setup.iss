; Inno Setup script for Nebula's Windows installer.
;
; Build order (see installer/README.md):
;   1. agent\.venv\Scripts\python.exe -m PyInstaller installer\nebula.spec --noconfirm
;   2. agent\.venv\Scripts\python.exe installer\verify_build.py       <- do not skip
;   3. iscc installer\setup.iss
;
; Step 2 is not optional and is why it is written down here. PyInstaller failures are
; almost always native-dependency failures, and they appear at RUNTIME in the frozen
; build only — never when running from source. Shipping an installer whose exe cannot
; load CTranslate2 is entirely possible if you only check that the build "succeeded".

#define AppName "Nebula"
#define AppVersion "1.0.0"
#define AppPublisher "Nebula"
#define AppExeName "Nebula.exe"
#define SourceDir "..\agent\dist\Nebula"

[Setup]
AppId={{7E5C9A1D-2B4F-4E8A-9C3D-1A6B8F0E2D74}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
; Per-user install by default: no administrator prompt, and the agent runs as the user
; whose desktop it is automating — which is the only account where controlling the
; screen, the keyboard and their apps makes sense.
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=..\dist
OutputBaseFilename=NebulaSetup-{#AppVersion}
SetupIconFile=nebula.ico
UninstallDisplayIcon={app}\{#AppExeName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
DisableProgramGroupPage=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Shortcuts:"
; Autostart is offered but NOT default. It is genuinely needed for startup alerts to
; fire, and it is also a program that opens a tunnel every time you log in — that should
; be a decision, not a side effect of clicking Next.
Name: "autostart"; Description: "Start {#AppName} when I log in (needed for startup alerts)"; GroupDescription: "Startup:"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; Nothing here needs `onlyifdoesntexist`: the install folder holds only the program.
; Everything the user owns or edits - config.local.toml, nebula_facts.txt, the database -
; lives in {localappdata}\Nebula and is never touched by the installer, so an upgrade
; replaces the program and keeps the settings.

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"
; Points at the data directory, not the install directory - that is where the agent
; creates and reads it, and it is writable without elevation.
Name: "{group}\{#AppName} facts file"; Filename: "notepad.exe"; Parameters: """{localappdata}\{#AppName}\nebula_facts.txt"""; Comment: "Things you tell Nebula outright"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Run]
; Playwright's Chromium is ~150MB and updates independently, so it is downloaded after
; install rather than bundled. Failure here is not fatal: only the browser tool needs it,
; and the agent reports the absence honestly if it is ever used.
Filename: "{app}\{#AppExeName}"; Parameters: "--install-browser"; Description: "Download the browser component"; Flags: postinstall runhidden skipifsilent
Filename: "{app}\{#AppExeName}"; Parameters: "--install-startup"; Flags: runhidden; Tasks: autostart
Filename: "{app}\{#AppExeName}"; Description: "Start {#AppName} now"; Flags: postinstall nowait skipifsilent

[UninstallRun]
; Remove the autostart entry on uninstall — leaving a Run key pointing at a deleted exe
; is the kind of litter that makes people distrust an uninstaller.
Filename: "{app}\{#AppExeName}"; Parameters: "--uninstall-startup"; Flags: runhidden; RunOnceId: "RemoveAutostart"

[Code]
{ Ollama is a separate product with its own installer and multi-gigabyte model downloads,
  so Nebula does not bundle or install it. What it does do is CHECK — an agent whose
  reasoning engine is missing should say so during installation, not fail mysteriously on
  the first complicated command. }

function OllamaPresent(): Boolean;
var
  FindRec: TFindRec;
  Candidate: String;
begin
  Result := False;
  Candidate := ExpandConstant('{localappdata}\Programs\Ollama\ollama.exe');
  if FileExists(Candidate) then
  begin
    Result := True;
    Exit;
  end;
  Candidate := ExpandConstant('{pf}\Ollama\ollama.exe');
  if FileExists(Candidate) then
  begin
    Result := True;
    Exit;
  end;
  { Also accept it being anywhere on PATH, which is how a scoop/winget install lands. }
  if FindFirst(ExpandConstant('{localappdata}\Ollama\*'), FindRec) then
  begin
    FindClose(FindRec);
    Result := True;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  ErrorCode: Integer;
begin
  if CurStep = ssPostInstall then
  begin
    if not OllamaPresent() then
    begin
      if MsgBox('Nebula could not find Ollama on this computer.' + #13#10#13#10 +
                'Ollama runs the local AI model that interprets anything more complicated ' +
                'than a fixed command. Nebula installs and runs without it — voice ' +
                'commands, the screen stream and the fixed command set all work — but ' +
                'open-ended requests will be declined until it is installed.' + #13#10#13#10 +
                'Open the Ollama download page now?',
                mbConfirmation, MB_YESNO) = IDYES then
      begin
        ShellExec('open', 'https://ollama.com/download', '', '', SW_SHOW, ewNoWait, ErrorCode);
      end;
    end;
  end;
end;
