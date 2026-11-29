@echo off
setlocal
if /i "%~1"=="--status" goto status
if /i "%~1"=="--profile" goto status
set "desktop=%~dp0..\..\.dev\remote-workbench\desktop\Qiban.DesktopProbe.exe"
if not exist "%desktop%" (
    powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0..\..\scripts\desktop_probe\build.ps1" -ManagedApplication -SubscriptionValidation -OutputDirectory "%~dp0..\..\.dev\remote-workbench\desktop"
    if errorlevel 1 exit /b 1
)
if "%~1"=="" (
    start "" "%desktop%" --remote
) else (
    start "" "%desktop%" %*
)
exit /b
:status
if not exist "%~dp0build\Qiban.Remote.exe" (
    powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0build.ps1"
    if errorlevel 1 exit /b 1
)
if /i "%~1"=="--profile" goto supplied
set "labProfile=%~dp0..\..\.dev\linux-status\qiban-linux-round1\endpoint.json"
if not exist "%labProfile%" (
    start "" "%~dp0build\Qiban.Remote.exe"
    exit /b
)
start "" "%~dp0build\Qiban.Remote.exe" --profile "%labProfile%"
exit /b
:supplied
start "" "%~dp0build\Qiban.Remote.exe" %*
