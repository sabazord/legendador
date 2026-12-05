@echo off
setlocal
rem Nao procurar programas (py, python) na pasta atual, so no PATH do sistema
set "NoDefaultCurrentDirectoryInExePath=1"
pushd "%~dp0" || (echo Nao consegui abrir a pasta do programa. & pause & exit /b 1)

rem So pula a instalacao se ela terminou com sucesso da ultima vez
if exist ".venv\instalado.ok" goto run

echo ============================================================
echo  Legendador - instalacao (so acontece uma vez)
echo  Pode levar alguns minutos, nao feche esta janela.
echo ============================================================
echo.

if exist ".venv" rmdir /s /q ".venv"

set "PY="
py -3.12 --version >nul 2>&1 && set "PY=py -3.12"
if not defined PY py -3.13 --version >nul 2>&1 && set "PY=py -3.13"
if not defined PY py -3.11 --version >nul 2>&1 && set "PY=py -3.11"
if not defined PY py -3 --version >nul 2>&1 && set "PY=py -3"
if not defined PY python --version >nul 2>&1 && set "PY=python"
if not defined PY goto nopython

echo Usando: %PY%
%PY% -m venv .venv || goto erro
rem Versoes exatas e somente pacotes prontos (nada e compilado na sua maquina)
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --only-binary=:all: -r requirements.txt -c constraints.txt || goto erro
".venv\Scripts\python.exe" -c "import tkinter, faster_whisper, imageio_ffmpeg" || goto erro
echo ok> ".venv\instalado.ok"
echo.
echo Instalacao concluida.

:run
start "" ".venv\Scripts\pythonw.exe" "%~dp0legendador.py"
popd
exit /b 0

:nopython
echo.
echo Python nao foi encontrado neste computador.
echo Instale o Python 3.12 em https://www.python.org/downloads/
echo e MARQUE a opcao "Add python.exe to PATH" na primeira tela do instalador.
echo Depois clique de novo em "Abrir Legendador.bat".
echo (Ou use a versao .exe, que nao precisa de Python: pagina Releases no GitHub.)
echo.
pause
exit /b 1

:erro
echo.
echo Algo deu errado na instalacao. Veja a mensagem acima.
echo Verifique a internet e abra este arquivo outra vez para tentar de novo.
echo Se o seu Python for muito novo ou muito antigo, instale o Python 3.12.
echo.
if exist ".venv" rmdir /s /q ".venv"
pause
exit /b 1
