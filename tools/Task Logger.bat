@echo off
rem Double-click to log every traveler task board change in the game to tools\task_log\.
rem Leave the window open (minimised is fine); close it to stop. See tools\task_logger.py.
title Task Logger
cd /d "%~dp0.."
set PYTHONIOENCODING=utf-8
python tools\task_logger.py %*
echo.
echo The task logger stopped - see the message above.
pause
