@echo off
chcp 65001 >nul
call "%ROAN_WINDOWS_VSDEVCMD%" -no_logo -arch=%ROAN_WINDOWS_NATIVE_ARCH% -host_arch=%ROAN_WINDOWS_NATIVE_ARCH%
if errorlevel 1 exit /b 1
echo ROAN_WINDOWS_NATIVE_ENVIRONMENT
set
