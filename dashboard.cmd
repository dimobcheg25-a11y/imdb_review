@echo off
rem Starts the local dashboard server and opens the browser.
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
chcp 65001 >nul
title IMDb dashboard
python serve.py || pause
