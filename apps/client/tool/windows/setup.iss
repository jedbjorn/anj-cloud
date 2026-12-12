[Setup]
AppName=AnJ Cloud
AppVersion={#ReleaseVersion}
VersionInfoProductName=AnJ Cloud
VersionInfoCompany=AnJ Cloud
VersionInfoDescription=AnJ Cloud Setup
VersionInfoVersion={#FileVersion}
VersionInfoTextVersion={#ReleaseVersion}
VersionInfoProductTextVersion={#ReleaseVersion}
OutputBaseFilename=AnJ-Cloud-Setup
SetupIconFile=..\..\windows\runner\resources\app_icon.ico
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
MinVersion=10.0.17763
DisableWelcomePage=no
DisableReadyPage=yes
DisableFinishedPage=yes
CreateAppDir=no
Uninstallable=no
CloseApplications=no
RestartApplications=no
ShowLanguageDialog=no
UsePreviousLanguage=no
WizardStyle=modern

[Files]
Source: "{#ReleaseZip}"; DestName: "release.zip"; Flags: dontcopy nocompression

[Code]
var
  Installing: Boolean;

procedure Report(const Text: String);
var
  Folder: String;
  Lines: TArrayOfString;
begin
  Folder := ExpandConstant('{localappdata}\anj-cloud\logs');
  SetArrayLength(Lines, 1);
  Lines[0] := GetDateTimeString('yyyy/mm/dd hh:nn:ss', '-', ':') + ' ' + Text;
  if ForceDirectories(Folder) then
    SaveStringsToUTF8File(Folder + '\setup.log', Lines, True);
end;

function InitializeSetup: Boolean;
var
  MessageText: String;
begin
  Result := not IsAdmin;
  if not Result then
  begin
    MessageText := 'Run AnJ Cloud Setup without ''Run as administrator''.';
    Report(MessageText);
    MsgBox(MessageText, mbError, MB_OK);
  end;
end;

procedure InitializeWizard;
begin
  WizardForm.WelcomeLabel1.Caption := 'Install AnJ Cloud';
  WizardForm.WelcomeLabel2.Caption := 'Version {#ReleaseVersion}';
end;

procedure CurPageChanged(Page: Integer);
begin
  if Page = wpWelcome then
    WizardForm.NextButton.Caption := SetupMessage(msgButtonInstall);
end;

procedure CancelButtonClick(Page: Integer; var Cancel, Confirm: Boolean);
begin
  if Installing then
    Cancel := False;
end;

procedure Status(const Text: String; Progress: Integer);
begin
  WizardForm.StatusLabel.Caption := Text;
  WizardForm.ProgressGauge.Max := 3;
  WizardForm.ProgressGauge.Position := Progress;
  WizardForm.Update;
end;

function RunHidden(const ProgramPath, Arguments, WorkingDir: String;
  var ErrorText: String): Integer;
var
  Output: TExecOutput;
  I: Integer;
begin
  ErrorText := '';
  if not ExecAndCaptureOutput(ProgramPath, Arguments, WorkingDir, SW_HIDE,
    ewWaitUntilTerminated, Result, Output) then
  begin
    ErrorText := SysErrorMessage(Result);
    Report(ErrorText);
    Result := -1;
    Exit;
  end;

  for I := 0 to GetArrayLength(Output.StdOut) - 1 do
    Report(Output.StdOut[I]);
  for I := 0 to GetArrayLength(Output.StdErr) - 1 do
  begin
    Report(Output.StdErr[I]);
    if (ErrorText = '') and (Trim(Output.StdErr[I]) <> '') then
      ErrorText := Trim(Output.StdErr[I]);
  end;
  if Output.Error then
    Report('Some command output could not be captured.');
end;

procedure Refuse(const Summary, Detail: String; NothingInstalled: Boolean);
var
  MessageText: String;
begin
  MessageText := Summary;
  if Detail <> '' then
    MessageText := MessageText + #13#10#13#10 + Detail;
  if NothingInstalled then
    MessageText := MessageText + #13#10#13#10 + 'Nothing was installed.';
  Report(MessageText);
  MsgBox(MessageText, mbError, MB_OK);
  Abort;
end;

procedure InstallAndOpen;
var
  Temp, Archive, ManagerDir, Manager, ErrorText, Tar, Launch: String;
  Code: Integer;
begin
  Installing := True;
  try
    Report('AnJ Cloud Setup {#ReleaseVersion}');
    Status('Preparing AnJ Cloud...', 0);
    ExtractTemporaryFile('release.zip');
    Temp := ExpandConstant('{tmp}');
    Archive := Temp + '\release.zip';
    if CompareText(GetSHA256OfFile(Archive), '{#ReleaseSha}') <> 0 then
      Refuse('The setup package could not be verified.', '', True);

    ManagerDir := Temp + '\{#ReleaseTop}';
    Manager := ManagerDir + '\anj-cloud-manager.exe';
    Tar := ExpandConstant('{sysnative}\tar.exe');
    Code := RunHidden(Tar, '-xf "' + Archive + '" ' +
      '{#ReleaseTop}/anj-cloud-manager.exe {#ReleaseTop}/anj_rootfs.dll ' +
      '{#ReleaseTop}/msvcp140.dll {#ReleaseTop}/vcruntime140.dll ' +
      '{#ReleaseTop}/vcruntime140_1.dll', Temp, ErrorText);
    if Code <> 0 then
      Refuse('The setup package could not be opened.', ErrorText, True);

    Status('Installing AnJ Cloud...', 1);
    repeat
      Code := RunHidden(Manager, 'install "' + Archive + '" --sha256 {#ReleaseSha} --from-setup',
        ManagerDir, ErrorText);
      if Code = 12 then
        if MsgBox('AnJ Cloud is running. Quit it from its icon next to the clock, then press Retry.',
          mbInformation, MB_RETRYCANCEL) <> IDRETRY then
          Abort;
    until Code <> 12;

    Launch := 'run';
    case Code of
      0: ;
      13: Launch := Launch + ' --after-setup';
      10: MsgBox('AnJ Cloud is already installed.', mbInformation, MB_OK);
      11: MsgBox('A newer AnJ Cloud is already installed.', mbInformation, MB_OK);
    else
      Refuse('AnJ Cloud could not be installed.', ErrorText, Code = 1);
    end;

    Status('Opening AnJ Cloud...', 2);
    Code := RunHidden(Manager, Launch, ManagerDir, ErrorText);
    if Code <> 0 then
      Refuse('AnJ Cloud could not be opened.', ErrorText, False);
    Status('AnJ Cloud is installed.', 3);
  finally
    Installing := False;
  end;
end;

procedure CurStepChanged(Step: TSetupStep);
begin
  if Step = ssInstall then
    InstallAndOpen;
end;
