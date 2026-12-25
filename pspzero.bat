@echo off
where py >nul 2>nul && (py -3 "%~dp0pspzero_gui.py" %* & goto :eof)
python "%~dp0pspzero_gui.py" %*
