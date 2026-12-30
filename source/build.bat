@echo off
rem Rebuilds Crate.exe. Needs: python -m pip install pywebview pyinstaller
cd /d "%~dp0"
python -m PyInstaller --noconfirm --clean --onefile --windowed --name Crate --icon crate.ico --add-data "index.html;." --distpath .. desktop.py
pause
