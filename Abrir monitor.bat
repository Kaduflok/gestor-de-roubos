@echo off
setlocal EnableExtensions DisableDelayedExpansion
title Gestor de roubos - deixe esta janela aberta
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "VPY=%~dp0.venv\Scripts\python.exe"

if not exist "painel.py" (
  echo Nao achei o painel.py. Deixe este arquivo na mesma pasta do programa.
  goto falhou
)
if exist ".venv\instalado.txt" if exist "%VPY%" goto abrir

echo Primeira vez: preparando o programa. Precisa de internet e pode demorar um pouco.
echo.
set "PY="
py -3 -c "import sys; sys.exit(sys.version_info < (3,10))" >nul 2>nul && set "PY=py -3"
if not defined PY python -c "import sys; sys.exit(sys.version_info < (3,10))" >nul 2>nul && set "PY=python"
if not defined PY (
  echo Falta o Python 3.10 ou mais novo. Baixe em python.org e marque "Add Python to PATH".
  goto falhou
)
%PY% -m venv ".venv"
if errorlevel 1 goto erroinstalar
"%VPY%" -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto erroinstalar
echo ok> ".venv\instalado.txt"

:abrir
echo Abrindo o painel no navegador...
"%VPY%" painel.py
if errorlevel 1 goto parou
exit /b 0

:parou
echo.
echo O painel parou. Se a mensagem acima nao ajudar, mande ela para quem cuida do programa.
goto falhou

:erroinstalar
echo.
echo A instalacao falhou. Confira a internet e abra este arquivo de novo.
:falhou
echo.
pause
exit /b 1
