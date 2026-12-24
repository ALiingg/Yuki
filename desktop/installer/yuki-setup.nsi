!include "MUI2.nsh"
!include "FileFunc.nsh"

!ifndef APP_VERSION
  !define APP_VERSION "1.0.0"
!endif
!ifndef SOURCE_EXE
  !define SOURCE_EXE "..\target\release\yuki-desktop.exe"
!endif
!ifndef OUT_FILE
  !define OUT_FILE "..\..\dist\Yuki-Desktop-Setup-v${APP_VERSION}.exe"
!endif

Name "Yuki ${APP_VERSION}"
OutFile "${OUT_FILE}"
Unicode True
SetCompressor /SOLID lzma
InstallDir "$LOCALAPPDATA\Programs\Yuki"
InstallDirRegKey HKCU "Software\YukiDesktop" "InstallDir"
RequestExecutionLevel user

!define MUI_ICON "yuki.ico"
!define MUI_UNICON "yuki.ico"
!define MUI_ABORTWARNING
!define MUI_FINISHPAGE_RUN "$INSTDIR\yuki-desktop.exe"
!define MUI_FINISHPAGE_RUN_TEXT "立即启动 Yuki"

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "SimpChinese"
!insertmacro MUI_LANGUAGE "English"

Section "Yuki Desktop" SecMain
  SectionIn RO

  ; Gracefully close any running instance before replacing exe (essential for silent auto-updates)
  nsExec::ExecToLog 'taskkill /F /IM yuki-desktop.exe'
  Sleep 650

  SetOutPath "$INSTDIR"
  File "/oname=yuki-desktop.exe" "${SOURCE_EXE}"
  File "yuki.ico"

  WriteUninstaller "$INSTDIR\Uninstall.exe"

  ; Registry for install location & Add/Remove Programs
  WriteRegStr HKCU "Software\YukiDesktop" "InstallDir" "$INSTDIR"
  WriteRegStr HKCU "Software\YukiDesktop" "Version" "${APP_VERSION}"

  !define UNINST_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\YukiDesktop"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayName" "Yuki 私人助手"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayVersion" "${APP_VERSION}"
  WriteRegStr HKCU "${UNINST_KEY}" "Publisher" "ALiingg"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayIcon" "$INSTDIR\yuki.ico"
  WriteRegStr HKCU "${UNINST_KEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr HKCU "${UNINST_KEY}" "QuietUninstallString" '"$INSTDIR\Uninstall.exe" /S'
  WriteRegDWORD HKCU "${UNINST_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINST_KEY}" "NoRepair" 1

  ; Start Menu & Desktop shortcuts
  CreateDirectory "$SMPROGRAMS\Yuki"
  CreateShortcut "$SMPROGRAMS\Yuki\Yuki.lnk" "$INSTDIR\yuki-desktop.exe" "" "$INSTDIR\yuki.ico" 0
  CreateShortcut "$SMPROGRAMS\Yuki\卸载 Yuki.lnk" "$INSTDIR\Uninstall.exe" "" "$INSTDIR\yuki.ico" 0
  CreateShortcut "$DESKTOP\Yuki.lnk" "$INSTDIR\yuki-desktop.exe" "" "$INSTDIR\yuki.ico" 0
SectionEnd

Function .onInstSuccess
  ; When launched with /S /RELAUNCH by Yuki's in-app auto-updater, relaunch automatically
  ${GetParameters} $R0
  ${GetOptions} $R0 "/RELAUNCH" $R1
  IfErrors skip_relaunch
    Exec '"$INSTDIR\yuki-desktop.exe"'
  skip_relaunch:
FunctionEnd

Section "Uninstall"
  nsExec::ExecToLog 'taskkill /F /IM yuki-desktop.exe'
  Sleep 500
  Delete "$INSTDIR\yuki-desktop.exe"
  Delete "$INSTDIR\yuki.ico"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"

  Delete "$SMPROGRAMS\Yuki\Yuki.lnk"
  Delete "$SMPROGRAMS\Yuki\卸载 Yuki.lnk"
  RMDir "$SMPROGRAMS\Yuki"
  Delete "$DESKTOP\Yuki.lnk"

  DeleteRegKey HKCU "Software\YukiDesktop"
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\YukiDesktop"
SectionEnd
