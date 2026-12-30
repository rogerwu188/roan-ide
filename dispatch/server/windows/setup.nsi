; The Windows program for adding this computer as a terminal: installer, start menu entry and uninstaller in one file.
; It only shows things. All work is done by /install/worker.ps1 of the site it was downloaded from (run.ps1).
;   (no option) or /install   asks for the connection code and installs
;   /resume                   goes on after a restart (a scheduled task of worker.ps1)
;   /manage                   the start menu entry: status, sign in, restart, uninstall
;   /uninstall                "Installed apps" of Windows
; No secret and no address in here. The server appends 1024 bytes in UTF-16: ROANSETUP1, address, name, name for files.
; Build: server/windows/build.sh
Unicode true
ManifestDPIAware true
ManifestSupportedOS all
RequestExecutionLevel user          ; installing and uninstalling ask for administrator rights themselves
SetCompressor /SOLID lzma
!define MUI_CUSTOMFUNCTION_ABORT OnAbort
!define MUI_ICON setup.ico
!include MUI2.nsh
!include LogicLib.nsh
!include nsDialogs.nsh
!include FileFunc.nsh
!include WordFunc.nsh
!include WinMessages.nsh

Var Server
Var Brand
Var FileBrand
Var AppName
Var Lang        ; zh en ko es
Var Mode        ; install resume manage uninstall
Var State       ; code run restart result error none confirm gone
Var Action      ; install status restart uninstall codex claude: what run.ps1 is doing, or did last
Var Process
Var ProcessId
Var Ticks
Var Code
Var Log
Var Say
Var Gone
Var Primary
Var Cancel
Var cText
Var cEdit
Var cBar
Var cStep
Var cOnline
Var cCodex
Var cClaude
Var bRestart
Var bCodex
Var bClaude
Var cHint
Var bLeft
Var bRemove

!define APPKEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\RoanTerminal"
!define SETKEY "Software\RoanTerminal"
!define STATE "$PLUGINSDIR\state.ini"

Name "$AppName"
Caption "$AppName"
OutFile "${OUT}"
BrandingText " "
ShowInstDetails nevershow
VIProductVersion "1.0.0.0"
VIAddVersionKey "ProductName" "Terminal Setup"
VIAddVersionKey "FileDescription" "Terminal Setup"
VIAddVersionKey "FileVersion" "1.0.0.0"
VIAddVersionKey "LegalCopyright" " "
VIAddVersionKey "Comments" "${SOURCES}"

!define MUI_DISABLE_INSERT_LANGUAGE_AFTER_PAGES_WARNING   ; there are only pages of our own
!insertmacro MUI_PAGE_INIT
Page custom PageShow PageNext
!insertmacro MUI_LANGUAGE "English"       ; the first one is the default
!insertmacro MUI_LANGUAGE "SimpChinese"
!insertmacro MUI_LANGUAGE "Korean"
!insertmacro MUI_LANGUAGE "Spanish"

!macro T ID EN ZH KO ES
  LangString ${ID} 1033 `${EN}`
  LangString ${ID} 2052 `${ZH}`
  LangString ${ID} 1042 `${KO}`
  LangString ${ID} 1034 `${ES}`
!macroend
!insertmacro T tApp "$Brand Terminal" "$Brand 终端" "$Brand 터미널" "Terminal de $Brand"
!insertmacro T tAppFile "$FileBrand Terminal" "$FileBrand 终端" "$FileBrand 터미널" "Terminal de $FileBrand"
!insertmacro T tSub "Use this computer as a terminal" "把这台电脑用作终端" "이 컴퓨터를 터미널로 사용" "Usar este equipo como terminal"
!insertmacro T tCode "Paste the connection code shown on the page, then choose Install. Everything after that is automatic." "粘贴页面上显示的接入码，再点「安装」。之后全部自动完成。" "페이지에 표시된 연결 코드를 붙여 넣고 설치를 누르세요. 이후에는 모두 자동으로 진행됩니다." "Pegue el código de conexión que muestra la página y elija Instalar. Lo demás es automático."
!insertmacro T tNoCode "Paste the connection code first." "请先粘贴接入码。" "먼저 연결 코드를 붙여 넣으세요." "Pegue primero el código de conexión."
!insertmacro T tWait "This can take 10 to 30 minutes. You can keep using the computer." "可能需要 10 到 30 分钟，期间可以继续使用电脑。" "10~30분 정도 걸릴 수 있습니다. 그동안 컴퓨터를 계속 사용해도 됩니다." "Puede tardar entre 10 y 30 minutos. Puede seguir usando el equipo."
!insertmacro T tStart "Starting" "正在开始" "시작하는 중" "Iniciando"
!insertmacro T tStep "Step" "步骤" "단계" "Paso"
!insertmacro T tRestart "Windows has to restart to finish installing WSL. After you sign in again, the installation continues by itself." "需要重启电脑才能装好 WSL。重启并登录后会自动接着安装。" "WSL 설치를 마치려면 컴퓨터를 다시 시작해야 합니다. 다시 로그인하면 설치가 자동으로 이어집니다." "Hay que reiniciar Windows para terminar de instalar WSL. Al volver a iniciar sesión, la instalación continúa sola."
!insertmacro T tOnline "Terminal: online" "终端：在线" "터미널: 온라인" "Terminal: en línea"
!insertmacro T tOffline "Terminal: not online yet" "终端：还没有在线" "터미널: 아직 온라인이 아님" "Terminal: aún sin conexión"
!insertmacro T tCheckT "Terminal: checking" "终端：正在检查" "터미널: 확인 중" "Terminal: comprobando"
!insertmacro T tIn "signed in" "已登录" "로그인됨" "sesión iniciada"
!insertmacro T tOut "not signed in" "未登录" "로그인 안 됨" "sin iniciar sesión"
!insertmacro T tCheck "checking" "正在检查" "확인 중" "comprobando"
!insertmacro T tColon ": " "：" ": " ": "
!insertmacro T tDone "The installation is finished. Sign in to the tools you want to use." "安装完成。请登录要使用的工具。" "설치가 끝났습니다. 사용할 도구에 로그인하세요." "La instalación ha terminado. Inicie sesión en las herramientas que quiera usar."
!insertmacro T tManage "Status of this computer" "这台电脑的状态" "이 컴퓨터의 상태" "Estado de este equipo"
!insertmacro T tSleep "The terminal goes offline while the computer sleeps. To keep it online, set sleep to Never in Settings > System > Power." "电脑睡眠时终端会掉线。如需一直在线，请在「设置 > 系统 > 电源」把睡眠时间改为「从不」。" "컴퓨터가 절전 상태이면 터미널이 오프라인이 됩니다. 계속 온라인으로 두려면 설정 > 시스템 > 전원에서 절전을 안 함으로 바꾸세요." "El terminal se desconecta cuando el equipo se suspende. Para evitarlo, elija Nunca en Configuración > Sistema > Energía."
!insertmacro T tRemove "Remove the terminal from this computer? Ubuntu and your files stay." "要从这台电脑卸载终端吗？Ubuntu 和你的文件都会保留。" "이 컴퓨터에서 터미널을 제거할까요? Ubuntu와 파일은 그대로 남습니다." "¿Quitar el terminal de este equipo? Ubuntu y sus archivos se conservan."
!insertmacro T tOfflineSite "The site cannot be reached. Check the network, then choose Try again." "连不上站点。请检查网络，再点「重试」。" "사이트에 연결할 수 없습니다. 네트워크를 확인한 뒤 다시 시도를 누르세요." "No se puede acceder al sitio. Compruebe la red y elija Reintentar."
!insertmacro T tCrashed "Not finished. Choose Try again. If it still fails, View log shows why." "没有完成。请点「重试」；仍不成功时，点「查看记录」看原因。" "완료하지 못했습니다. 다시 시도를 누르세요. 계속 실패하면 기록 보기에서 원인을 확인하세요." "No se completó. Elija Reintentar. Si sigue fallando, Ver registro indica el motivo."
!insertmacro T tAdmin "Administrator permission was not given. Open the program again and choose Yes in the prompt." "没有得到管理员权限。请重新打开，并在弹出的窗口中点「是」。" "관리자 권한을 받지 못했습니다. 프로그램을 다시 열고 표시되는 창에서 예를 선택하세요." "No se obtuvo el permiso de administrador. Abra de nuevo el programa y elija Sí en el aviso."
!insertmacro T tDamaged "This file is incomplete. Download it again from the page." "文件不完整。请到页面重新下载。" "파일이 완전하지 않습니다. 페이지에서 다시 내려받으세요." "El archivo está incompleto. Descárguelo de nuevo desde la página."
!insertmacro T tCopy "The program could not be saved to this computer. Check the disk space and try again." "程序没有保存到这台电脑。请检查磁盘空间后重试。" "프로그램을 이 컴퓨터에 저장하지 못했습니다. 디스크 공간을 확인한 뒤 다시 시도하세요." "No se pudo guardar el programa en este equipo. Compruebe el espacio en disco e inténtelo de nuevo."
!insertmacro T tTwice "The program is already open." "程序已经打开。" "프로그램이 이미 열려 있습니다." "El programa ya está abierto."
!insertmacro T tStop "The installation is still running. Close anyway? Opening the installer again continues from here." "还在安装。确定关闭吗？再次打开安装程序会从这里接着做。" "아직 설치 중입니다. 그래도 닫을까요? 설치 프로그램을 다시 열면 이어서 진행합니다." "La instalación sigue en curso. ¿Cerrar de todos modos? Al abrir de nuevo el instalador continuará desde aquí."
!insertmacro T bInstall "Install" "安装" "설치" "Instalar"
!insertmacro T bNow "Restart now" "立即重启" "지금 다시 시작" "Reiniciar ahora"
!insertmacro T bLater "Restart later" "稍后重启" "나중에" "Más tarde"
!insertmacro T bRetry "Try again" "重试" "다시 시도" "Reintentar"
!insertmacro T bClose "Close" "关闭" "닫기" "Cerrar"
!insertmacro T bOk "Done" "完成" "완료" "Listo"
!insertmacro T bUninstall "Uninstall" "卸载" "제거" "Desinstalar"
!insertmacro T bSignCodex "Sign in to Codex" "登录 Codex" "Codex 로그인" "Iniciar sesión en Codex"
!insertmacro T bSignClaude "Sign in to Claude" "登录 Claude" "Claude 로그인" "Iniciar sesión en Claude"
!insertmacro T bAgainCodex "Sign in to Codex again" "重新登录 Codex" "Codex 다시 로그인" "Volver a entrar en Codex"
!insertmacro T bAgainClaude "Sign in to Claude again" "重新登录 Claude" "Claude 다시 로그인" "Volver a entrar en Claude"
!insertmacro T bReboot "Restart terminal" "重启终端" "터미널 다시 시작" "Reiniciar terminal"
!insertmacro T bRefresh "Refresh" "刷新" "새로 고침" "Actualizar"
!insertmacro T bLog "View log" "查看记录" "기록 보기" "Ver registro"

!pragma warning disable 8000   ; no "instfiles" page
Section   ; nothing here: makensis wants one
SectionEnd

; ---- start

!macro Dword FILE OUT   ; little-endian, from the current position
  FileReadByte ${FILE} ${OUT}
  FileReadByte ${FILE} $R1
  IntOp $R1 $R1 << 8
  IntOp ${OUT} ${OUT} | $R1
  FileReadByte ${FILE} $R1
  IntOp $R1 $R1 << 16
  IntOp ${OUT} ${OUT} | $R1
  FileReadByte ${FILE} $R1
  IntOp $R1 $R1 << 24
  IntOp ${OUT} ${OUT} | $R1
!macroend

Function ReadSite   ; the 1024 bytes at the end, or right before a code signature
  FileOpen $R0 $EXEPATH r
  FileSeek $R0 60
  !insertmacro Dword $R0 $R2
  IntOp $R2 $R2 + 152               ; PE32: the security entry of the data directories
  FileSeek $R0 $R2
  !insertmacro Dword $R0 $R2
  ${If} $R2 = 0
    FileSeek $R0 0 END $R2
  ${EndIf}
  IntOp $R2 $R2 - 1024
  FileSeek $R0 $R2
  FileReadUTF16LE $R0 $R3
  FileReadUTF16LE $R0 $Server
  FileReadUTF16LE $R0 $Brand
  FileReadUTF16LE $R0 $FileBrand
  FileClose $R0
  StrCpy $Server $Server -1
  StrCpy $Brand $Brand -1
  StrCpy $FileBrand $FileBrand -1
  StrCpy $R3 $R3 -1
  ${If} $R3 != "ROANSETUP1"
    StrCpy $Server ""
    StrCpy $Brand ""
  ${EndIf}
FunctionEnd

Function AccountTail   ; $R0: the last part of this account's SID, as in the names of the scheduled tasks
  System::Call 'kernel32::GetCurrentProcess()p.r1'
  System::Call 'advapi32::OpenProcessToken(p r1, i 8, *p.r2)'
  System::Call 'advapi32::GetTokenInformation(p r2, i 1, p 0, i 0, *i.r3)'
  System::Alloc $3
  Pop $4
  System::Call 'advapi32::GetTokenInformation(p r2, i 1, p r4, i r3, *i.r3)'
  System::Call '*$4(p.r5)'
  System::Call 'advapi32::ConvertSidToStringSid(p r5, *t.R0)'
  System::Free $4
  System::Call 'kernel32::CloseHandle(p r2)'
  ${WordFind} $R0 "-" "-1" $R0
FunctionEnd

Function .onInit
  InitPluginsDir
  System::Call 'kernel32::GetUserDefaultUILanguage()i.r0'
  IntOp $0 $0 & 0x3ff
  StrCpy $LANGUAGE 1033
  StrCpy $Lang en
  ${If} $0 = 4
    StrCpy $LANGUAGE 2052
    StrCpy $Lang zh
  ${ElseIf} $0 = 18
    StrCpy $LANGUAGE 1042
    StrCpy $Lang ko
  ${ElseIf} $0 = 10
    StrCpy $LANGUAGE 1034
    StrCpy $Lang es
  ${EndIf}
  Call ReadSite
  ${If} $Server == ""
    StrCpy $AppName "Terminal"
    MessageBox MB_ICONSTOP "$(tDamaged)"
    Quit
  ${EndIf}
  StrCpy $AppName "$(tApp)"

  StrCpy $Mode install
  ${GetParameters} $1
  ${If} $1 == "/resume"
    StrCpy $Mode resume
  ${ElseIf} $1 == "/manage"
    StrCpy $Mode manage
  ${ElseIf} $1 == "/uninstall"
    StrCpy $Mode uninstall
  ${EndIf}
  SetRegView 64
  Call AccountTail
  StrCpy $INSTDIR "$PROGRAMFILES64\RoanTerminal\$R0"
  SetOutPath $WINDIR                ; not a directory that is going to be removed
  File "/oname=$PLUGINSDIR\run.ps1" run.ps1
  StrCpy $Log "$PLUGINSDIR\setup.log"
  ${If} $Mode == manage
    Return
  ${EndIf}

  UserInfo::GetAccountType
  Pop $2
  ${If} $2 != "Admin"
    ClearErrors
    ExecShell "runas" "$EXEPATH" "/$Mode"
    ${If} ${Errors}
      MessageBox MB_ICONEXCLAMATION "$(tAdmin)"
    ${EndIf}
    Quit
  ${EndIf}
  System::Call 'kernel32::CreateMutex(p 0, i 0, t "RoanTerminalSetup") ?e'
  Pop $2
  ${If} $2 = 183
    MessageBox MB_ICONINFORMATION "$(tTwice)"
    Quit
  ${EndIf}
  ${If} $Mode == uninstall
    Return
  ${EndIf}
  ; Program Files: what a scheduled task starts with administrator rights must not be writable for everybody.
  CreateDirectory $INSTDIR
  ${If} $EXEPATH != "$INSTDIR\terminal.exe"
    ClearErrors
    CopyFiles /SILENT "$EXEPATH" "$INSTDIR\terminal.exe"
    ${IfNot} ${FileExists} "$INSTDIR\terminal.exe"
      MessageBox MB_ICONSTOP "$(tCopy)"
      Quit
    ${EndIf}
    System::Call 'kernel32::DeleteFile(t "$INSTDIR\terminal.exe:Zone.Identifier")'   ; it was allowed to run once already
  ${EndIf}
  StrCpy $Log "$INSTDIR\setup.log"
  WriteRegStr HKCU "${APPKEY}" "DisplayName" "$AppName"
  WriteRegStr HKCU "${APPKEY}" "Publisher" "$Brand"
  WriteRegStr HKCU "${APPKEY}" "DisplayVersion" "1.0"
  WriteRegStr HKCU "${APPKEY}" "DisplayIcon" "$INSTDIR\terminal.exe"
  WriteRegStr HKCU "${APPKEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${APPKEY}" "UninstallString" '"$INSTDIR\terminal.exe" /uninstall'
  WriteRegDWORD HKCU "${APPKEY}" "NoModify" 1
  WriteRegDWORD HKCU "${APPKEY}" "NoRepair" 1
FunctionEnd

; ---- the page: one dialog, and what $State shows of it

!macro Show CONTROL ON
  ShowWindow ${CONTROL} ${ON}
!macroend
!define Show "!insertmacro Show"

Function HideAll
  ${Show} $cEdit 0
  ${Show} $cBar 0
  ${Show} $cStep 0
  ${Show} $cOnline 0
  ${Show} $cCodex 0
  ${Show} $cClaude 0
  ${Show} $bRestart 0
  ${Show} $bCodex 0
  ${Show} $bClaude 0
  ${Show} $cHint 0
  ${Show} $bLeft 0
  ${Show} $bRemove 0
  EnableWindow $Primary 1
  ${NSD_SetText} $Cancel "$(bClose)"
FunctionEnd

Function AskCode   ; $Say: what to tell
  StrCpy $State code
  Call HideAll
  ${NSD_SetText} $cText $Say
  ${NSD_SetText} $cEdit ""
  ${Show} $cEdit 1
  ${NSD_SetText} $Primary "$(bInstall)"
  ${NSD_SetFocus} $cEdit
FunctionEnd

Function ShowRun
  StrCpy $State run
  Call HideAll
  ${NSD_SetText} $cText "$(tStart)"
  ${NSD_SetText} $cStep ""
  SendMessage $cBar ${PBM_SETPOS} 0 0
  ${Show} $cBar 1
  ${Show} $cStep 1
  ${If} $Action == install
    ${NSD_SetText} $cHint "$(tWait)"
    ${Show} $cHint 1
  ${EndIf}
  EnableWindow $Primary 0
FunctionEnd

Function ShowError   ; $Say
  StrCpy $State error
  Call HideAll
  ${NSD_SetText} $cText $Say
  ${NSD_SetText} $Primary "$(bRetry)"
  ${NSD_SetText} $bLeft "$(bLog)"
  ${Show} $bLeft 1
  ${If} $Mode == manage
    ${NSD_SetText} $bRemove "$(bUninstall)"
    ${Show} $bRemove 1
  ${EndIf}
FunctionEnd

Function ShowRows   ; the three lines; $1 $2 $3: online, codex, claude, or "" while it is being checked
  Call HideAll
  ${If} $1 == online
    ${NSD_SetText} $cOnline "$(tOnline)"
  ${ElseIf} $1 == ""
    ${NSD_SetText} $cOnline "$(tCheckT)"
  ${Else}
    ${NSD_SetText} $cOnline "$(tOffline)"
  ${EndIf}
  ${NSD_SetText} $bCodex "$(bSignCodex)"
  ${NSD_SetText} $bClaude "$(bSignClaude)"
  StrCpy $4 "$(tOut)"
  ${If} $2 == yes
    StrCpy $4 "$(tIn)"
    ${NSD_SetText} $bCodex "$(bAgainCodex)"
  ${ElseIf} $2 == ""
    StrCpy $4 "$(tCheck)"
  ${EndIf}
  ${NSD_SetText} $cCodex "Codex$(tColon)$4"
  StrCpy $4 "$(tOut)"
  ${If} $3 == yes
    StrCpy $4 "$(tIn)"
    ${NSD_SetText} $bClaude "$(bAgainClaude)"
  ${ElseIf} $3 == ""
    StrCpy $4 "$(tCheck)"
  ${EndIf}
  ${NSD_SetText} $cClaude "Claude$(tColon)$4"
  StrCpy $5 0
  ${If} $1 != ""
    StrCpy $5 1
  ${EndIf}
  EnableWindow $bRestart $5
  EnableWindow $bCodex $5
  EnableWindow $bClaude $5
  EnableWindow $bLeft $5
  EnableWindow $bRemove $5
  ${NSD_SetText} $bLeft "$(bRefresh)"
  ${NSD_SetText} $cHint "$(tSleep)"
  ${NSD_SetText} $Primary "$(bOk)"
  ${Show} $cOnline 1
  ${Show} $cCodex 1
  ${Show} $cClaude 1
  ${Show} $bCodex 1
  ${Show} $bClaude 1
  ${Show} $cHint 1
  ${Show} $bLeft 1
  ${If} $Mode == manage
    ${NSD_SetText} $bRemove "$(bUninstall)"
    ${Show} $bRestart 1
    ${Show} $bRemove 1
  ${EndIf}
FunctionEnd

Function ShowResult
  StrCpy $State result
  ReadINIStr $1 "${STATE}" state Online
  ReadINIStr $2 "${STATE}" state Codex
  ReadINIStr $3 "${STATE}" state Claude
  ${If} $1 == ""
    StrCpy $1 offline
  ${EndIf}
  ${If} $2 == ""
    StrCpy $2 no
  ${EndIf}
  ${If} $3 == ""
    StrCpy $3 no
  ${EndIf}
  Call ShowRows
FunctionEnd

Function PageShow
  ${WordReplace} $AppName "&" "&&" "+" $R0   ; a single one underlines the next letter
  !insertmacro MUI_HEADER_TEXT "$R0" "$(tSub)"
  nsDialogs::Create 1018
  Pop $0
  GetDlgItem $Primary $HWNDPARENT 1
  GetDlgItem $Cancel $HWNDPARENT 2
  GetDlgItem $0 $HWNDPARENT 3
  ShowWindow $0 0
  EnableWindow $Cancel 1
  ${NSD_CreateLabel} 0 0 100% 36u ""
  Pop $cText
  ${NSD_CreateText} 0 42u 100% 14u ""
  Pop $cEdit
  ${NSD_CreateProgressBar} 0 42u 100% 10u ""
  Pop $cBar
  SendMessage $cBar ${PBM_SETRANGE32} 0 100
  ${NSD_CreateLabel} 0 57u 100% 10u ""
  Pop $cStep
  ${NSD_CreateLabel} 0 41u 175u 10u ""
  Pop $cOnline
  ${NSD_CreateLabel} 0 58u 175u 10u ""
  Pop $cCodex
  ${NSD_CreateLabel} 0 75u 175u 10u ""
  Pop $cClaude
  ${NSD_CreateButton} 180u 38u 120u 15u "$(bReboot)"
  Pop $bRestart
  ${NSD_OnClick} $bRestart OnRestart
  ${NSD_CreateButton} 180u 55u 120u 15u ""
  Pop $bCodex
  ${NSD_OnClick} $bCodex OnCodex
  ${NSD_CreateButton} 180u 72u 120u 15u ""
  Pop $bClaude
  ${NSD_OnClick} $bClaude OnClaude
  ${NSD_CreateLabel} 0 93u 100% 27u ""
  Pop $cHint
  ${NSD_CreateButton} 0 124u 80u 15u ""
  Pop $bLeft
  ${NSD_OnClick} $bLeft OnLeft
  ${NSD_CreateButton} 86u 124u 80u 15u ""
  Pop $bRemove
  ${NSD_OnClick} $bRemove OnRemove

  ${If} $Mode == manage
    Call CheckStatus
  ${ElseIf} $Mode == uninstall
    StrCpy $State confirm
    Call HideAll
    ${NSD_SetText} $cText "$(tRemove)"
    ${NSD_SetText} $Primary "$(bUninstall)"
  ${Else}
    StrCpy $Say "$(tCode)"
    Call AskCode
    ${If} $Mode == resume
      ReadRegStr $Code HKCU "${SETKEY}" "Code"
      DeleteRegValue HKCU "${SETKEY}" "Code"
      ${If} $Code != ""
        StrCpy $Action install
        Call Work
      ${EndIf}
    ${EndIf}
  ${EndIf}
  ${NSD_CreateTimer} OnTick 500
  nsDialogs::Show
  ${NSD_KillTimer} OnTick
FunctionEnd

Function PageNext   ; the main button; Abort: stay on the page
  ${If} $State == code
    ${NSD_GetText} $cEdit $Code
    ${Do}                            ; blanks around it come along when copying
      StrCpy $0 $Code 1
      ${If} $0 != " "
        ${ExitDo}
      ${EndIf}
      StrCpy $Code $Code "" 1
    ${Loop}
    ${Do}
      StrCpy $0 $Code 1 -1
      ${If} $0 != " "
        ${ExitDo}
      ${EndIf}
      StrCpy $Code $Code -1
    ${Loop}
    ${If} $Code == ""
      MessageBox MB_ICONINFORMATION "$(tNoCode)"
    ${Else}
      StrCpy $Action install
      Call Work
    ${EndIf}
    Abort
  ${ElseIf} $State == error
    ${If} $Mode == manage
      Call CheckStatus
    ${Else}
      Call Work
    ${EndIf}
    Abort
  ${ElseIf} $State == confirm
    StrCpy $Action uninstall
    Call Work
    Abort
  ${ElseIf} $State == restart
    Reboot
  ${ElseIf} $State == none
    ExecShell "runas" "$EXEPATH" "/install"
  ${ElseIf} $State == run
    Abort
  ${EndIf}
  Quit
FunctionEnd

Function OnAbort   ; MUI calls it
  ${If} $State == run
  ${AndIf} $Process <> 0
    ${If} ${Cmd} `MessageBox MB_YESNO|MB_ICONQUESTION|MB_DEFBUTTON2 "$(tStop)" IDNO`
      Abort
    ${EndIf}
    ${If} $Process <> 0              ; it may have finished while the question was open
      nsExec::Exec '"$SYSDIR\taskkill.exe" /T /F /PID $ProcessId'
      Pop $0
    ${EndIf}
  ${EndIf}
FunctionEnd

Function .onGUIEnd
  ${If} $Gone == 1                   ; a running program cannot delete its own file
    StrCpy $7 '"$SYSDIR\cmd.exe" /d /s /c "ping -n 4 127.0.0.1 >nul & del /q "$INSTDIR\terminal.exe" "$INSTDIR\worker.ps1" "$INSTDIR\setup.log" & rmdir "$INSTDIR" & rmdir "$PROGRAMFILES64\RoanTerminal""'
    StrCpy $8 0x08000000
    Call Launch
  ${EndIf}
FunctionEnd

; ---- buttons

Function CheckStatus
  StrCpy $Action status
  ${NSD_SetText} $cText "$(tManage)"
  StrCpy $1 ""
  StrCpy $2 ""
  StrCpy $3 ""
  Call ShowRows
  StrCpy $State result
  Call Start
FunctionEnd
Function OnRestart
  Pop $0
  StrCpy $Action restart
  Call Work
FunctionEnd
Function OnCodex
  Pop $0
  StrCpy $Action codex
  Call SignIn
FunctionEnd
Function OnClaude
  Pop $0
  StrCpy $Action claude
  Call SignIn
FunctionEnd
Function SignIn   ; its own window, for the code; the status is read again when that closes
  EnableWindow $bRestart 0
  EnableWindow $bCodex 0
  EnableWindow $bClaude 0
  EnableWindow $bLeft 0
  EnableWindow $bRemove 0
  Call Start
FunctionEnd
Function OnLeft
  Pop $0
  ${If} $State == error
    Exec '"$WINDIR\notepad.exe" "$Log"'
  ${Else}
    Call CheckStatus
  ${EndIf}
FunctionEnd
Function OnRemove
  Pop $0
  ClearErrors
  ExecShell "runas" "$INSTDIR\terminal.exe" "/uninstall"
  ${IfNot} ${Errors}
    SendMessage $HWNDPARENT ${WM_CLOSE} 0 0
  ${EndIf}
FunctionEnd

; ---- run.ps1

Function Launch   ; $7 command line, $8 creation flags -> $Process (0: did not start), $ProcessId
  StrCpy $Process 0
  StrCpy $6 0
  ${If} $8 = 0x08000000
    StrCpy $6 1                      ; STARTF_USESHOWWINDOW with SW_HIDE
  ${EndIf}
  System::Call '*(i 68,i 0,i 0,i 0,i 0,i 0,i 0,i 0,i 0,i 0,i 0,i r6,i 0,i 0,i 0,i 0,i 0)p.r5'
  System::Call '*(i 0,i 0,i 0,i 0)p.r4'
  System::Call 'kernel32::CreateProcess(p 0, t r7, p 0, p 0, i 0, i r8, p 0, p 0, p r5, p r4)i.r3'
  ${If} $3 <> 0
    System::Call '*$4(p.r2, p.r1, i.r0)'
    System::Call 'kernel32::CloseHandle(p r1)'
    StrCpy $Process $2
    StrCpy $ProcessId $0
  ${EndIf}
  System::Free $4
  System::Free $5
FunctionEnd

!macro Env NAME VALUE
  System::Call 'kernel32::SetEnvironmentVariable(t "${NAME}", t "${VALUE}")'
!macroend

Function Start   ; $Action
  Delete "${STATE}"
  StrCpy $Ticks 0
  !insertmacro Env ROAN_ACTION $Action
  !insertmacro Env ROAN_SERVER $Server
  !insertmacro Env ROAN_LANG $Lang
  !insertmacro Env ROAN_CACHE "$INSTDIR\worker.ps1"
  !insertmacro Env ROAN_APP "$INSTDIR\terminal.exe"
  !insertmacro Env ROAN_REPORT "${STATE}"
  !insertmacro Env ROAN_RUN "$PLUGINSDIR\run.ps1"
  !insertmacro Env ROAN_ENROLL_CODE ""
  ${If} $Action == install
    System::Call 'kernel32::SetEnvironmentVariable(t "ROAN_ENROLL_CODE", t s)' $Code   ; typed text: not part of the call
  ${EndIf}
  StrCpy $0 "$SYSDIR"                ; this is a 32-bit program; wsl.exe is only there for 64-bit ones
  ${If} ${FileExists} "$WINDIR\Sysnative\WindowsPowerShell\v1.0\powershell.exe"
    StrCpy $0 "$WINDIR\Sysnative"
  ${EndIf}
  StrCpy $7 '"$0\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -Command "& ([scriptblock]::Create([IO.File]::ReadAllText($$env:ROAN_RUN)))"'
  ${If} $Action == codex
  ${OrIf} $Action == claude
    !insertmacro Env ROAN_REPORT ""
    StrCpy $8 0x10                   ; a console of its own
  ${Else}
    StrCpy $7 '"$SYSDIR\cmd.exe" /d /s /c "$7 >"$Log" 2>&1"'
    StrCpy $8 0x08000000             ; no window
  ${EndIf}
  Call Launch
  !insertmacro Env ROAN_ENROLL_CODE ""
FunctionEnd

Function Work   ; with the progress bar
  Call ShowRun
  Call Start
  ${If} $Process = 0
    StrCpy $Say "$(tCrashed)"
    Call ShowError
  ${EndIf}
FunctionEnd

Function OnTick
  ${If} $Process = 0
    Return
  ${EndIf}
  System::Call 'kernel32::WaitForSingleObject(p $Process, i 0)i.r0'
  ${If} $0 = 258                     ; still running
    ${If} $State == run
      IntOp $Ticks $Ticks + 1
      Call Progress
    ${EndIf}
    Return
  ${EndIf}
  System::Call 'kernel32::GetExitCodeProcess(p $Process, *i.r9)'
  System::Call 'kernel32::CloseHandle(p $Process)'
  StrCpy $Process 0
  Call Finished
FunctionEnd

Function Progress
  ReadINIStr $1 "${STATE}" state Step
  ReadINIStr $2 "${STATE}" state Total
  ReadINIStr $3 "${STATE}" state Text
  IntOp $4 $Ticks / 120
  IntOp $5 $Ticks / 2
  IntOp $5 $5 % 60
  IntFmt $5 "%02d" $5
  ${If} $3 == ""
    ${NSD_SetText} $cStep "$4:$5"
    Return
  ${EndIf}
  ${NSD_GetText} $cText $6
  ${If} $6 != $3
    ${NSD_SetText} $cText $3
    IntOp $6 $1 * 100
    IntOp $6 $6 / $2
    SendMessage $cBar ${PBM_SETPOS} $6 0
  ${EndIf}
  ${If} $Action == install
    ${NSD_SetText} $cStep "$(tStep) $1 / $2 · $4:$5"
  ${Else}
    ${NSD_SetText} $cStep "$4:$5"
  ${EndIf}
FunctionEnd

Function Finished   ; $9: the exit code
  ${If} $Action == codex
  ${OrIf} $Action == claude
    Call CheckStatus
    Return
  ${EndIf}
  ReadINIStr $0 "${STATE}" state Result
  ReadINIStr $Say "${STATE}" state Text
  ReadINIStr $1 "${STATE}" state Connected
  ${If} $1 == 1
    StrCpy $Code ""                  ; used up; trying again goes on without one
  ${EndIf}
  ${If} $0 == done
    ${If} $Action == install
      Call AddShortcut
      ${NSD_SetText} $cText "$(tDone)"
    ${Else}
      ${If} $Action == restart
        ${NSD_SetText} $cText "$(tManage)"
      ${EndIf}
    ${EndIf}
    Call ShowResult
  ${ElseIf} $0 == restart
    WriteRegStr HKCU "${SETKEY}" "Code" $Code
    StrCpy $State restart
    Call HideAll
    ${NSD_SetText} $cText "$(tRestart)"
    ${NSD_SetText} $Primary "$(bNow)"
    ${NSD_SetText} $Cancel "$(bLater)"
  ${ElseIf} $0 == code
    Call AskCode
  ${ElseIf} $0 == none
    StrCpy $State none
    Call HideAll
    ${NSD_SetText} $cText $Say
    ${NSD_SetText} $Primary "$(bInstall)"
  ${ElseIf} $0 == uninstalled
    ReadRegStr $1 HKCU "${APPKEY}" "Shortcut"
    ${If} $1 != ""
      Delete $1
    ${EndIf}
    DeleteRegKey HKCU "${APPKEY}"
    StrCpy $Gone 1
    StrCpy $State gone
    Call HideAll
    ${NSD_SetText} $cText $Say
    ${NSD_SetText} $Primary "$(bOk)"
  ${Else}
    ${If} $9 = 90
      StrCpy $Say "$(tOfflineSite)"
    ${ElseIf} $0 != error
      StrCpy $Say "$(tCrashed)"
    ${EndIf}
    Call ShowError
  ${EndIf}
FunctionEnd

Function AddShortcut
  ReadRegStr $1 HKCU "${APPKEY}" "Shortcut"
  ${If} $1 != ""
    Delete $1
  ${EndIf}
  StrCpy $1 "$SMPROGRAMS\$(tAppFile).lnk"
  CreateShortCut "$1" "$INSTDIR\terminal.exe" "/manage" "$INSTDIR\terminal.exe" 0
  WriteRegStr HKCU "${APPKEY}" "Shortcut" "$1"
FunctionEnd
