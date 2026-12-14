#ifndef Stage
  #error Pass /DStage=... with the prepared release directory
#endif
#define Ver "6.1.0"
[Setup]
AppId={{16B1D332-4738-4B99-95B7-7FEB46E434AB}
AppName=Ghost Studio
AppVersion={#Ver}
AppVerName=Ghost Studio {#Ver} (package 2)
AppPublisher=GhostStudio Contributors
AppPublisherURL=https://github.com/CrispyW0nton/Ghost-Studio
AppSupportURL=https://github.com/CrispyW0nton/Ghost-Studio/issues
VersionInfoVersion={#Ver}.0
VersionInfoDescription=Ghost Studio for KOTOR 1 and 2
VersionInfoCompany=GhostStudio Contributors
DefaultDirName={localappdata}\Programs\Ghost Studio
DefaultGroupName=Ghost Studio
DisableProgramGroupPage=yes
DisableDirPage=no
DisableWelcomePage=no
PrivilegesRequired=lowest
MinVersion=10.0
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
SetupIconFile=studio.ico
UninstallDisplayIcon={app}\GhostStudio.exe
UninstallDisplayName=Ghost Studio {#Ver}
WizardStyle=modern dark includetitlebar hidebevels
WizardSizePercent=117
WizardImageFile=studio.png
WizardSmallImageFile=small.png
WizardImageBackColor=$201F1F
OutputDir=..\ship
OutputBaseFilename=GhostStudio-6.1.0-r2-Setup-x64
Compression=lzma2/fast
SolidCompression=yes
LZMANumBlockThreads=4
LZMAUseSeparateProcess=yes
CloseApplications=yes
RestartApplications=no
SetupLogging=no
AllowNoIcons=no
ChangesEnvironment=no
[Messages]
WelcomeLabel1=Install Ghost Studio
WelcomeLabel2=Create and edit mods for Knights of the Old Republic and The Sith Lords.%n%nSetup installs the desktop app and its private Python runtime for your Windows account. It leaves your games and saves untouched.%n%nChoose a separate folder for the studio. After launch, set your game folders in Settings.
FinishedHeadingLabel=Ghost Studio is ready
FinishedLabel=Open Settings and choose your KOTOR or The Sith Lords installation. Start with a copy of the module or asset you want to edit.
SelectDirDesc=Choose a folder separate from your games and mod projects.
[Tasks]
Name: desktopicon; Description: "Create a &desktop shortcut"; GroupDescription: "Shortcuts"; Flags: unchecked
[Files]
Source: "{#Stage}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs; Excludes: "README-FIRST.txt,*.FBX,AurebeshAF*.otf,*.pdb,*.log,*.blend,*.blend1,*.dmp,*.pyc"

Source: "studio.ico"; DestDir: "{app}\assets\icons"; DestName: "ghostrigger.ico"; Flags: ignoreversion

[Icons]
Name: "{group}\Licenses and source"; Filename: "{app}\SOURCE.txt"
Name: "{group}\Ghost Studio"; Filename: "{app}\GhostStudio.exe"; WorkingDir: "{app}"
Name: "{group}\Getting Started"; Filename: "{app}\Start Here.txt"
Name: "{userdesktop}\Ghost Studio"; Filename: "{app}\GhostStudio.exe"; WorkingDir: "{app}"; Tasks: desktopicon
[Run]
Filename: "{app}\GhostStudio.exe"; WorkingDir: "{app}"; Description: "Launch Ghost Studio"; Flags: nowait postinstall skipifsilent
Filename: "{app}\Start Here.txt"; Description: "Open the quick start guide"; Flags: shellexec nowait postinstall skipifsilent unchecked
[Code]
procedure Brand(Page: TNewNotebookPage; Mark: TBitmapImage; Heading: TNewStaticText);
var
  Tag, Build: TNewStaticText;
  Column: Integer;
begin
  Column := Mark.Width;
  Mark.Width := Column - ScaleX(36);
  Mark.Height := Mark.Width;
  Mark.Left := ScaleX(18);
  Mark.Top := (Page.Height - Mark.Height) div 2 - ScaleY(12);
  Tag := TNewStaticText.Create(WizardForm);
  Tag.Parent := Page;
  Tag.AutoSize := False;
  Tag.Alignment := taCenter;
  Tag.SetBounds(0, Mark.Top + Mark.Height + ScaleY(15), Column, ScaleY(23));
  Tag.Font.Name := 'Consolas';
  Tag.Font.Size := 11;
  Tag.Font.Style := [fsBold];
  Tag.Font.Color := $97DC3D;
  Tag.Caption := 'KOTOR  I  +  II';
  Build := TNewStaticText.Create(WizardForm);
  Build.Parent := Page;
  Build.AutoSize := False;
  Build.Alignment := taCenter;
  Build.SetBounds(0, Tag.Top + ScaleY(22), Column, ScaleY(23));
  Build.Font.Name := 'Consolas';
  Build.Font.Size := 9;
  Build.Caption := '6.1.0 R2 / WIN x64';
  Heading.Font.Color := $97DC3D;
end;

procedure InitializeWizard;
begin
  Brand(WizardForm.WelcomePage, WizardForm.WizardBitmapImage, WizardForm.WelcomeLabel1);
  Brand(WizardForm.FinishedPage, WizardForm.WizardBitmapImage2, WizardForm.FinishedHeadingLabel);
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  Folder, Parent: String;
begin
  Result := True;
  if CurPageID <> wpSelectDir then exit;
  Folder := RemoveBackslashUnlessRoot(ExpandFileName(WizardDirValue));
  if FileExists(AddBackslash(Folder) + 'GhostStudio.exe') then begin
    SuppressibleMsgBox('Back up your projects, uninstall the earlier version and select an empty folder. This avoids keeping obsolete libraries.', mbError, MB_OK, IDOK);
    Result := False;
    exit;
  end;
  repeat
    if FileExists(AddBackslash(Folder) + 'chitin.key') or
       FileExists(AddBackslash(Folder) + 'SAVEGAME.sav') or
       FileExists(AddBackslash(Folder) + 'savenfo.res') then begin
      SuppressibleMsgBox('Choose a folder outside your game or saved games.', mbError, MB_OK, IDOK);
      Result := False;
      exit;
    end;
    Parent := ExtractFileDir(Folder);
    if Parent = Folder then break;
    Folder := Parent;
  until Folder = '';
end;
