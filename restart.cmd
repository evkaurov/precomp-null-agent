@echo off
chcp 65001 >nul
cd /d "%~dp0"
for /f "tokens=2 delims==" %%a in ('findstr /b "TASK_NAME=" .env 2^>nul') do set TASK=%%a
if "%TASK%"=="" set TASK=Precomp Null Agent
schtasks /End /TN "%TASK%" >nul 2>&1
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name like 'python%%'\" | Where-Object { $_.CommandLine -like '*%~dp0*bridge.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
schtasks /Run /TN "%TASK%"
echo Бот перезапущен.
timeout /t 3 >nul
