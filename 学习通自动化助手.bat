@echo off
setlocal
chcp 936 >nul
title 学习通自动化助手
rem ============================================================
rem  桌面入口（薄封装）
rem  真正的逻辑都在项目里的 webui.bat / start.bat，本文件只负责"跳过去"，
rem  所以程序升级后这里不用改；要换项目位置只改下面 PROJ 一行。
rem ============================================================
set "PROJ=C:\Users\YZH\WorkBuddy\2026-10-13-21-34-43\chaoxing-lab-safety"

if not exist "%PROJ%\webui.bat" (
  echo.
  echo [错误] 找不到项目目录：
  echo        %PROJ%
  echo.
  echo 可能原因：项目被移动/改名，或者该磁盘没连上。
  echo 解决办法：右键本文件 - 编辑，把 PROJ= 后面改成实际路径，保存后再双击。
  echo.
  pause
  exit /b 1
)

cd /d "%PROJ%"
if errorlevel 1 (
  echo [错误] 无法进入项目目录：%PROJ%
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo.
  echo [!] 还没安装运行环境（缺 .venv）。
  echo     请先双击项目里的 setup.bat 完成一次安装。
  echo.
  pause
  exit /b 1
)

call "%PROJ%\webui.bat" %*
set "RC=%ERRORLEVEL%"

if "%RC%"=="0" goto finish
if "%RC%"=="130" goto finish
if "%RC%"=="-1073741510" goto finish
if "%RC%"=="3221225786" goto finish
echo.
echo [错误] 程序异常退出（退出码 %RC%）。
pause

:finish
endlocal & exit /b %RC%
