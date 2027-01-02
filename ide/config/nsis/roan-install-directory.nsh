; Assisted installer pages: folder choice on a manual install, unattended on an update.
; electron-builder's own page (allowToChangeInstallationDirectory) accepts any folder whose path
; contains "roan", and updates/uninstalls RMDir /r the install folder. So a folder that holds
; anything other than an ROAN IDE install gets an "ROAN IDE" subfolder instead.

!ifndef BUILD_UNINSTALLER
  ; MAX_PATH less the longest packaged file (179 characters in v1.4.321).
  !define ROAN_MAX_INSTALL_DIR_LENGTH 79
  LangString roanFolderLong 1033 "This folder's path is too long for ${PRODUCT_NAME}."
  LangString roanFolderLong 2052 "请选择路径短一些的文件夹。"
  LangString roanFolderLong 1042 "경로가 더 짧은 폴더를 선택하세요."
  LangString roanFolderLong 3082 "Elige una carpeta con una ruta más corta."
  LangString roanFolderSeparator 1033 "${PRODUCT_NAME} cannot use a folder with a semicolon in its path."
  LangString roanFolderSeparator 2052 "请选择路径中没有分号的文件夹。"
  LangString roanFolderSeparator 1042 "경로에 세미콜론이 없는 폴더를 선택하세요."
  LangString roanFolderSeparator 3082 "Elige una ruta sin punto y coma."
  LangString roanFolderWrite 1033 "${PRODUCT_NAME} cannot write to this folder."
  LangString roanFolderWrite 2052 "请选择可写入的文件夹。"
  LangString roanFolderWrite 1042 "쓰기 가능한 폴더를 선택하세요."
  LangString roanFolderWrite 3082 "Elige una carpeta con permiso de escritura."
  LangString roanFolderLong 1028 "請選擇路徑較短的資料夾。"
  LangString roanFolderSeparator 1028 "請選擇路徑中沒有分號的資料夾。"
  LangString roanFolderWrite 1028 "請選擇可寫入的資料夾。"
  LangString roanFolderLong 1036 "Choisissez un chemin plus court."
  LangString roanFolderSeparator 1036 "Choisissez un chemin sans point-virgule."
  LangString roanFolderWrite 1036 "Choisissez un dossier accessible en écriture."
  LangString roanFolderLong 1031 "Wählen Sie einen kürzeren Pfad."
  LangString roanFolderSeparator 1031 "Wählen Sie einen Pfad ohne Semikolon."
  LangString roanFolderWrite 1031 "Wählen Sie einen beschreibbaren Ordner."
  LangString roanFolderLong 1041 "パスが短いフォルダーを選択してください。"
  LangString roanFolderSeparator 1041 "パスにセミコロンを含まないフォルダーを選択してください。"
  LangString roanFolderWrite 1041 "書き込み可能なフォルダーを選択してください。"
  LangString roanFolderLong 1046 "Escolha um caminho mais curto."
  LangString roanFolderLong 2070 "Escolha um caminho mais curto."
  LangString roanFolderSeparator 1046 "Escolha um caminho sem ponto e vírgula."
  LangString roanFolderSeparator 2070 "Escolha um caminho sem ponto e vírgula."
  LangString roanFolderWrite 1046 "Escolha uma pasta com permissão de gravação."
  LangString roanFolderWrite 2070 "Escolha uma pasta com permissão de gravação."
  LangString roanFolderLong 1049 "Выберите более короткий путь."
  LangString roanFolderSeparator 1049 "Выберите путь без точки с запятой."
  LangString roanFolderWrite 1049 "Выберите папку с правом записи."
  LangString roanFolderLong 1055 "Daha kısa bir yol seçin."
  LangString roanFolderSeparator 1055 "Noktalı virgül içermeyen bir yol seçin."
  LangString roanFolderWrite 1055 "Yazılabilir bir klasör seçin."
  ; Every other language of the installer. makensis runs with -WX, so a missing text fails the build.
  !macro ROAN_FOLDER_TEXTS_IN_ENGLISH LCID
    LangString roanFolderLong ${LCID} "This folder's path is too long for ${PRODUCT_NAME}."
    LangString roanFolderSeparator ${LCID} "${PRODUCT_NAME} cannot use a folder with a semicolon in its path."
    LangString roanFolderWrite ${LCID} "${PRODUCT_NAME} cannot write to this folder."
  !macroend
  !insertmacro ROAN_FOLDER_TEXTS_IN_ENGLISH 1040
  !insertmacro ROAN_FOLDER_TEXTS_IN_ENGLISH 1045
  !insertmacro ROAN_FOLDER_TEXTS_IN_ENGLISH 1043
  !insertmacro ROAN_FOLDER_TEXTS_IN_ENGLISH 1030
  !insertmacro ROAN_FOLDER_TEXTS_IN_ENGLISH 1053
  !insertmacro ROAN_FOLDER_TEXTS_IN_ENGLISH 1044
  !insertmacro ROAN_FOLDER_TEXTS_IN_ENGLISH 1035
  !insertmacro ROAN_FOLDER_TEXTS_IN_ENGLISH 1058
  !insertmacro ROAN_FOLDER_TEXTS_IN_ENGLISH 1029
  !insertmacro ROAN_FOLDER_TEXTS_IN_ENGLISH 1051
  !insertmacro ROAN_FOLDER_TEXTS_IN_ENGLISH 1038
  !insertmacro ROAN_FOLDER_TEXTS_IN_ENGLISH 1025
  !insertmacro ROAN_FOLDER_TEXTS_IN_ENGLISH 1054
  !insertmacro ROAN_FOLDER_TEXTS_IN_ENGLISH 1066
  Var /GLOBAL roanTargetDir
  Var /GLOBAL roanTargetDirProblem
  Var /GLOBAL roanIsRoanDir
  Var /GLOBAL roanTrustedDir
  Var /GLOBAL roanPreviousInstallDir
!endif

; Per-user only, as before: updates run unelevated. The one-click installer ignored /allusers, and
; the wizard would otherwise act on it before it looks at $isForceCurrentInstall.
!macro customInstallMode
  !define /redef isForAllUsers `"0" == "1"`
  StrCpy $isForceCurrentInstall "1"
!macroend

!macro ROAN_INIT_INSTALL_DIRECTORY
  ; A leftover per-machine registration must not turn a silent update into a UAC prompt.
  ${ifNot} ${UAC_IsInnerInstance}
    StrCpy $hasPerMachineInstallation "0"
    !insertmacro setInstallModePerUser
  ${endIf}
  ReadRegStr $roanPreviousInstallDir HKCU "${INSTALL_REGISTRY_KEY}" InstallLocation
  StrCpy $roanTrustedDir $roanPreviousInstallDir
  Push $R0
  !insertmacro GetDParameter $R0
  ${if} $R0 == ""
    ; The registered or default folder: reinstalling over a damaged install must stay in place.
    StrCpy $roanTrustedDir $INSTDIR
  ${elseIfNot} ${isUpdated}
    StrCpy $roanTargetDir $INSTDIR
    Call roanResolveTargetDir
    StrCpy $INSTDIR $roanTargetDir
    ${if} ${Silent}
      Call roanProbeTargetDir
      ${if} $roanTargetDirProblem != ""
        SetErrorLevel 2
        Quit
      ${endIf}
    ${endIf}
  ${endIf}
  Pop $R0
  ClearErrors
!macroend

!macro ROAN_INSTALL_DIRECTORY_FUNCTIONS
  ; $roanIsRoanDir = "1" if $roanTargetDir is missing, empty, or holds only an ROAN IDE install.
  ; Sync the names with windows-update-install-directory.ts.
  Function roanInspectTargetDir
    Push $0
    Push $1
    Push $2
    StrCpy $roanIsRoanDir "1"
    ${if} ${FileExists} $roanTargetDir
      FindFirst $0 $1 "$roanTargetDir\*.*"
      ; Every readable folder lists ".", so nothing at all means its contents are unknown.
      ${if} $1 == ""
        StrCpy $roanIsRoanDir "0"
      ${endIf}
      ${Do}
        ${if} $1 == ""
          ${ExitDo}
        ${endIf}
        ${if} $1 != "."
        ${andIf} $1 != ".."
          StrCpy $2 $1 "" -4
          ${if} ${FileExists} "$roanTargetDir\$1\*.*"
            ${if} $1 != "locales"
            ${andIf} $1 != "resources"
              StrCpy $roanIsRoanDir "0"
            ${endIf}
          ${elseIf} $2 != ".dll"
          ${andIf} $2 != ".pak"
          ${andIf} $1 != "${APP_EXECUTABLE_FILENAME}"
          ${andIf} $1 != "${UNINSTALL_FILENAME}"
          ${andIf} $1 != "icudtl.dat"
          ${andIf} $1 != "LICENSE.electron.txt"
          ${andIf} $1 != "LICENSES.chromium.html"
          ${andIf} $1 != "snapshot_blob.bin"
          ${andIf} $1 != "v8_context_snapshot.bin"
          ${andIf} $1 != "vk_swiftshader_icd.json"
            StrCpy $roanIsRoanDir "0"
          ${endIf}
          ; Without its uninstaller this is not an install, only similar files.
          ${ifNot} ${FileExists} "$roanTargetDir\${UNINSTALL_FILENAME}"
            StrCpy $roanIsRoanDir "0"
          ${endIf}
        ${endIf}
        FindNext $0 $1
      ${Loop}
      FindClose $0
    ${endIf}
    ClearErrors
    Pop $2
    Pop $1
    Pop $0
  FunctionEnd

  ; Rewrites $roanTargetDir to a folder that is safe to delete recursively later.
  Function roanResolveTargetDir
    Push $0
    Push $1
    ${Do}
      StrCpy $0 $roanTargetDir 1 -1
      ${if} $0 != "\"
        ${ExitDo}
      ${endIf}
      StrCpy $roanTargetDir $roanTargetDir -1
    ${Loop}
    StrLen $0 $roanTargetDir
    ${if} $0 <= 2
      StrCpy $roanTargetDir "$roanTargetDir\${PRODUCT_FILENAME}"
    ${endIf}
    ${Do}
      ${if} $roanTargetDir == $roanTrustedDir
        ${ExitDo}
      ${endIf}
      Call roanInspectTargetDir
      ${if} $roanIsRoanDir == "1"
        ${ExitDo}
      ${endIf}
      StrCpy $roanTargetDir "$roanTargetDir\${PRODUCT_FILENAME}"
    ${Loop}
    ClearErrors
    Pop $1
    Pop $0
  FunctionEnd

  ; Sets $roanTargetDirProblem, "" if usable: the old install is removed before the new files are
  ; extracted, so finding a problem later would leave no ROAN IDE at all.
  Function roanProbeTargetDir
    Push $0
    Push $1
    StrCpy $roanTargetDirProblem ""
    StrLen $0 $roanTargetDir
    ${if} $0 > ${ROAN_MAX_INSTALL_DIR_LENGTH}
      StrCpy $roanTargetDirProblem "$(roanFolderLong)"
    ${endIf}
    ; A ";" would split the PATH entry of the roan command.
    StrCpy $0 0
    ${Do}
      StrCpy $1 $roanTargetDir 1 $0
      ${if} $1 == ";"
        StrCpy $roanTargetDirProblem "$(roanFolderSeparator)"
      ${endIf}
      IntOp $0 $0 + 1
    ${LoopUntil} $1 == ""
    ${if} $roanTargetDirProblem == ""
      StrCpy $1 "0"
      ${if} ${FileExists} $roanTargetDir
        StrCpy $1 "1"
      ${endIf}
      ClearErrors
      CreateDirectory $roanTargetDir
      GetTempFileName $0 $roanTargetDir
      ${if} ${Errors}
      ${orIf} $0 == ""
        StrCpy $roanTargetDirProblem "$(roanFolderWrite)"
      ${else}
        Delete $0
      ${endIf}
      ${if} $1 == "0"
        RMDir $roanTargetDir
      ${else}
        ; Updates delete and recreate the install folder, so its parent must allow new folders too.
        ClearErrors
        CreateDirectory "$roanTargetDir.roan-probe"
        ${if} ${Errors}
          StrCpy $roanTargetDirProblem "$(roanFolderWrite)"
        ${endIf}
        RMDir "$roanTargetDir.roan-probe"
      ${endIf}
    ${endIf}
    ClearErrors
    Pop $1
    Pop $0
  FunctionEnd
!macroend

!macro customPageAfterChangeDir
  !insertmacro ROAN_INSTALL_DIRECTORY_FUNCTIONS

  Function roanDirectoryLeave
    StrCpy $roanTargetDir $INSTDIR
    Call roanResolveTargetDir
    Call roanProbeTargetDir
    ${if} $roanTargetDirProblem != ""
      MessageBox MB_OK|MB_ICONEXCLAMATION "$roanTargetDirProblem$\r$\n$\r$\n$roanTargetDir"
      Abort
    ${endIf}
    ; On a move the old uninstaller closes a running ROAN IDE without asking, so ask here.
    ${if} $roanPreviousInstallDir != ""
    ${andIf} $roanPreviousInstallDir != $roanTargetDir
      StrCpy $0 "$roanPreviousInstallDir\${APP_EXECUTABLE_FILENAME}"
      ; Same busy-file probe as roan-process-check.nsh: 32 is ERROR_SHARING_VIOLATION.
      System::Call "kernel32::CreateFileW(w r0, i 0x10002, i 0, p 0, i 3, i 0x80, p 0) p .r1 ?e"
      Pop $2
      ${if} $1 <> -1
        System::Call "kernel32::CloseHandle(p r1)"
      ${elseIf} $2 == 32
        ${if} ${Cmd} `MessageBox MB_OKCANCEL|MB_ICONEXCLAMATION "$(appRunning)" IDCANCEL`
          Abort
        ${endIf}
      ${endIf}
    ${endIf}
  FunctionEnd

  ; The skipped install-mode page precedes this one, so Back would lead nowhere.
  Function roanDirectoryShow
    GetDlgItem $0 $HWNDPARENT 3
    ShowWindow $0 ${SW_HIDE}
  FunctionEnd

  ; $INSTDIR set in a directory page's leave function is overwritten, so apply it here.
  Function roanInstFilesPre
    ${ifNot} ${isUpdated}
      StrCpy $INSTDIR $roanTargetDir
    ${endIf}
  FunctionEnd

  ; One-click did this too: Windows names the running install when asked to shut down.
  Function roanInstFilesShow
    System::Call 'user32::ShutdownBlockReasonCreate(p $HWNDPARENT, w "$(installing)")'
  FunctionEnd

  !insertmacro skipPageIfUpdated
  !define MUI_PAGE_CUSTOMFUNCTION_SHOW roanDirectoryShow
  !define MUI_PAGE_CUSTOMFUNCTION_LEAVE roanDirectoryLeave
  !insertmacro MUI_PAGE_DIRECTORY
  !define MUI_PAGE_CUSTOMFUNCTION_PRE roanInstFilesPre
  !define MUI_PAGE_CUSTOMFUNCTION_SHOW roanInstFilesShow
!macroend

!macro customFinishPage
  Function roanStartApp
    ${if} ${isUpdated}
      StrCpy $1 "--updated"
    ${else}
      StrCpy $1 ""
    ${endIf}
    ${StdUtils.ExecShellAsUser} $0 "$launchLink" "open" "$1"
  FunctionEnd

  ; An update relaunches ROAN IDE by itself instead of waiting for a click on Finish.
  Function roanFinishPre
    ${if} ${isUpdated}
      HideWindow
      Call roanStartApp
      !insertmacro quitSuccess
    ${endIf}
  FunctionEnd

  !define MUI_FINISHPAGE_RUN
  !define MUI_FINISHPAGE_RUN_FUNCTION roanStartApp
  !define MUI_PAGE_CUSTOMFUNCTION_PRE roanFinishPre
  !insertmacro MUI_PAGE_FINISH
!macroend

; After a move, point the `roan` command's PATH entry at the new folder.
!macro ROAN_FOLLOW_MOVED_INSTALL
  ${if} $roanPreviousInstallDir != ""
  ${andIf} $roanPreviousInstallDir != $INSTDIR
    !insertmacro ROAN_REPLACE_USER_PATH_ENTRY "$roanPreviousInstallDir\resources\bin" "$INSTDIR\resources\bin"
  ${endIf}
!macroend
