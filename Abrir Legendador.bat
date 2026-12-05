@echo off
setlocal
cd /d "%~dp0"

if exist ".venv\Scripts\pythonw.exe" goto run

echo ============================================================
echo  Legendador - primeira execucao
echo  Instalando os componentes (so acontece uma vez).
echo  Pode levar alguns minutos, nao feche esta janela.
echo ============================================================
echo.

set "PY="
py -3.12 --version >nul 2>&1 && set "PY=py -3.12"
if not defined PY py -3.11 --version >nul 2>&1 && set "PY=py -3.11"
if not defined PY py -3 --version >nul 2>&1 && set "PY=py -3"
if not defined PY python --version >nul 2>&1 && set "PY=python"
if not defined PY goto nopython

echo Usando: %PY%
%PY% -m venv .venv || goto erro
".venv\Scripts\python.exe" -m pip install --upgrade pip || goto erro
".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto erro
echo.
echo Instalacao concluida.

:run
start "" ".venv\Scripts\pythonw.exe" "%~dp0legendador.py"
exit /b 0

:nopython
echo.
echo Python nao foi encontrado neste computador.
echo Instale o Python 3.12 em https://www.python.org/downloads/
echo e MARQUE a opcao "Add python.exe to PATH" na primeira tela do instalador.
echo Depois clique de novo em "Abrir Legendador.bat".
echo.
pause
exit /b 1

:erro
echo.
echo Algo deu errado na instalacao. Veja a mensagem acima.
echo Verifique a internet e abra este arquivo outra vez para tentar de novo.
echo.
if exist ".venv" rmdir /s /q ".venv"
pause
exit /b 1
