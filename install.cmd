@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul 2>nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PS=pwsh.exe"
where /q pwsh.exe||set "PS=powershell.exe"
%PS% -NoP -EP Bypass -File "%~dpn0.ps1" %* & call exit /b %%ERRORLEVEL%%
