@echo off
setlocal
chcp 65001 >nul 2>nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PS=pwsh.exe"
where pwsh.exe >nul 2>nul || set "PS=powershell.exe"
%PS% -NoProfile -ExecutionPolicy Bypass -File "%~dpn0.ps1" %* & call exit /b %%ERRORLEVEL%%
