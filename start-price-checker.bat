@echo off
:: Use this if you don't want the CLI
:: python python "%~dp0main.py"

:: Use this one if you didn't activate a virtual enviroment
:: python "%~dp0main.py" cli

:: Ust this one if you did activate a vertual environment
"%~dp0.venv\Scripts\python.exe" "%~dp0main.py" cli
pause