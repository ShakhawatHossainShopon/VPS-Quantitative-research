@echo off
title Quant Research Lab - JupyterLab (Development Only)
cd /d "%~dp0"
echo Starting Quant Research Lab (Development Notebooks Only)...
jupyter lab ^
  --notebook-dir="%cd%\quant" ^
  --ContentsManager.hide_globs=strategies ^
  --ContentsManager.hide_globs=risk_management_model ^
  --ContentsManager.hide_globs=daily_drawdown ^
  --ContentsManager.hide_globs=position_sizing ^
  --ContentsManager.hide_globs=__init__.py ^
  --ContentsManager.hide_globs=lab_env.py ^
  --ContentsManager.hide_globs=__pycache__ ^
  --ContentsManager.hide_globs=*.pyc
pause
