@echo off
rem PaperLens 2.0 - run from this project with its own Python environment.
setlocal
pushd "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
  echo Missing .venv. See README.md for installation.
  popd
  exit /b 1
)
".venv\Scripts\python.exe" -B -X utf8 -u -m scripts.stack %*
set "result=%ERRORLEVEL%"
popd
exit /b %result%
