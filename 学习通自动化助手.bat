@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "ERRORLEVEL="
chcp 936 >nul 2>&1
title 学习通自动化助手

rem 可通过 CX_ASSISTANT_PROJECT 指定项目目录。复制到项目目录也能直接运行。
set "PROJECT="
if defined CX_ASSISTANT_PROJECT set "PROJECT=%CX_ASSISTANT_PROJECT:"=%"
if not defined PROJECT if exist "%~dp0main.py" set "PROJECT=%~dp0."
if not defined PROJECT set "PROJECT=%USERPROFILE%\WorkBuddy\2026-10-13-21-34-43\chaoxing-lab-safety"
for %%P in ("%PROJECT%") do set "PROJECT=%%~fP"

set "ENTRY=start.bat"
set "DESKTOP="
if /i "%~1"=="--no-browser" set "ENTRY=webui.bat"
if "%~1"=="" set "ENTRY=webui.bat"
if "%~1"=="" set "DESKTOP=1"

if not exist "%PROJECT%\." (
    echo [错误] 找不到项目目录："%PROJECT%"
    echo 可以修改本文件的 PROJECT 路径，或设置 CX_ASSISTANT_PROJECT。
    goto fail
)
if not exist "%PROJECT%\%ENTRY%" (
    echo [错误] 找不到启动脚本："%PROJECT%\%ENTRY%"
    goto fail
)
pushd "%PROJECT%" 2>nul
if errorlevel 1 (
    echo [错误] 无法进入项目目录："%PROJECT%"
    goto fail
)

call "%ENTRY%" %*
set "RC=%ERRORLEVEL%"
popd
endlocal & exit /b %RC%

:fail
if defined DESKTOP pause
endlocal & exit /b 1
