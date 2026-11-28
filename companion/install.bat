@echo off
rem Installs the English CC companion: a Python 3.12 venv with Whisper and its CUDA libraries.
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
  echo Python nao encontrado. Instale o Python 3.12 em https://www.python.org/downloads/
  echo e marque "Add python.exe to PATH" durante a instalacao.
  pause
  exit /b 1
)
py -3.12 -c "" >nul 2>nul
if errorlevel 1 (
  echo O Python 3.12 nao esta instalado. Baixe em https://www.python.org/downloads/
  pause
  exit /b 1
)
if not exist ".venv\Scripts\python.exe" (
  echo Criando o ambiente Python...
  py -3.12 -m venv .venv || goto :fail
)
echo Instalando as dependencias (alguns GB, pode demorar)...
".venv\Scripts\python.exe" -m pip install --upgrade pip || goto :fail
".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto :fail
echo.
echo Pronto! Agora rode start.bat. Na primeira vez ele baixa o modelo do Whisper (~1,6 GB).
pause
exit /b 0

:fail
echo.
echo A instalacao falhou. Veja a mensagem acima.
pause
exit /b 1
