@echo off
where py >nul 2>nul && (py -3 "%~dp0pspzero.py" %* & goto :eof)
python "%~dp0pspzero.py" %*
