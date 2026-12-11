@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 936 >nul 2>&1
set "DESKTOP="
if "%~1"=="" set "DESKTOP=1"
pushd "%~dp0" 2>nul
if errorlevel 1 (
    echo [错误] 无法进入项目目录："%~dp0"
    if defined DESKTOP pause
    exit /b 1
)
set "RC=1"

if defined DESKTOP goto check
if /i "%~1"=="--no-browser" goto check
if /i "%~1"=="--open" goto check
if not exist "start.bat" (
    echo [错误] 启动脚本 start.bat 缺失。
    goto done
)
call "start.bat" %*
set "RC=%ERRORLEVEL%"
goto done

:check
set "PY=.venv\Scripts\python.exe"
if not exist "tools\web_ui.py" (
    echo [错误] 控制台程序 tools\web_ui.py 缺失。
    goto done
)
if not exist "%PY%" goto repair
"%PY%" -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1
if errorlevel 1 goto repair
goto launch

:repair
echo [错误] 项目虚拟环境缺失或无法启动。
if not exist "setup.bat" (
    echo        安装脚本 setup.bat 缺失，请补齐项目文件。
    goto done
)
if not defined DESKTOP (
    echo        请先运行 "%CD%\setup.bat" 安装或修复。
    goto done
)
choice /c YN /n /m "现在安装或修复运行环境？[Y/N] "
if not "%ERRORLEVEL%"=="1" goto done
call "setup.bat" --no-pause
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" goto done
if exist "%PY%" goto launch
echo [错误] 安装结束后仍缺少 %PY%。
set "RC=1"
goto done

:launch
set "UI_ARG="
if /i "%~1"=="--no-browser" set "UI_ARG=--no-browser"
"%PY%" "tools\web_ui.py" --launch %UI_ARG%
set "RC=%ERRORLEVEL%"

:done
popd
if defined DESKTOP if not "%RC%"=="0" if not "%RC%"=="130" if not "%RC%"=="-1073741510" if not "%RC%"=="3221225786" pause
endlocal & exit /b %RC%
