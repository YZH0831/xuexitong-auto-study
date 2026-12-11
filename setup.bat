@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "ERRORLEVEL="
chcp 936 >nul 2>&1
title 安装 / 修复运行环境

set "HOLD=1"
set "SHORTCUT="
if /i "%~1"=="--no-pause" set "HOLD="
if /i "%~1"=="--shortcut" set "SHORTCUT=create"
if /i "%~1"=="--replace-shortcut" set "SHORTCUT=replace"
if defined SHORTCUT set "HOLD="
pushd "%~dp0" 2>nul || (
    echo [错误] 无法进入项目目录："%~dp0"
    if defined HOLD pause
    exit /b 1
)
set "RC=1"
set "PY=.venv\Scripts\python.exe"
set "PROBE=import sys; sys.exit(sys.version_info < (3, 10))"
if defined SHORTCUT goto shortcut

echo === 安装 / 修复运行环境 ===
if not exist "requirements.txt" (
    echo [错误] 找不到 requirements.txt，请补齐项目文件。
    goto done
)
if not exist "%PY%" goto find_python
"%PY%" -c "%PROBE%" >nul 2>&1
if "%ERRORLEVEL%"=="0" goto pip

:find_python
set "BASE="
py -3 -c "%PROBE%" >nul 2>&1
if "%ERRORLEVEL%"=="0" set "BASE=py -3"
if defined BASE goto venv
python -c "%PROBE%" >nul 2>&1
if "%ERRORLEVEL%"=="0" set "BASE=python"
if defined BASE goto venv
echo [错误] 找不到可以启动的 Python 3.10 或更高版本。
echo        请安装 Python，并启用 py 启动器或将 Python 加入 PATH。
goto done

:venv
echo [1/4] 创建或修复项目虚拟环境 .venv ...
%BASE% -m venv .venv || (
    echo [错误] 虚拟环境创建或修复失败。
    goto done
)

:pip
echo [2/4] 检查 pip 并安装项目依赖 ...
"%PY%" -m pip --version >nul 2>&1 || (
    "%PY%" -m ensurepip --upgrade || (
        echo [错误] 无法恢复项目虚拟环境中的 pip。
        goto done
    )
)
"%PY%" -m pip --disable-pip-version-check install -r requirements.txt -i https://pypi.org/simple || (
    echo 官方源安装失败，改用清华镜像重试 ...
    "%PY%" -m pip --disable-pip-version-check install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple || (
        echo [错误] 依赖安装失败，请检查上方报错和网络连接。
        goto done
    )
)

echo [3/4] 检查项目配置 ...
if not exist "config.yaml" if exist "config.example.yaml" (
    copy "config.example.yaml" "config.yaml" >nul || (
        echo [错误] 无法从示例创建 config.yaml。
        goto done
    )
)

echo [4/4] 运行环境自检 ...
"%PY%" "tools\doctor.py"
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo [错误] 环境自检失败，退出码 %RC%。请检查上方报错。
    goto done
)
echo 安装完成。运行 setup.bat --shortcut 可创建桌面快捷方式。
echo 也可运行 webui.bat 查看命令行启动信息。
goto done

:shortcut
if not exist "%PY%" (
    echo [错误] 找不到项目 Python。请先运行 setup.bat 安装或修复环境。
    goto done
)
"%PY%" -c "%PROBE%" >nul 2>&1
if not "%ERRORLEVEL%"=="0" (
    echo [错误] 项目 Python 无法启动。请先运行 setup.bat 安装或修复环境。
    goto done
)
set "SHORTCUT_ARG="
if "%SHORTCUT%"=="replace" set "SHORTCUT_ARG=--replace-existing"
"%PY%" "tools\create_desktop_shortcut.py" %SHORTCUT_ARG%
set "RC=%ERRORLEVEL%"

:done
popd
if defined HOLD pause
endlocal & exit /b %RC%
