@echo off
title KHA INFOTECH PORTAL
cd /d "%~dp0"
where python >nul 2>nul || (echo Python is not installed. Get it from https://www.python.org/downloads/ and tick "Add python.exe to PATH". & pause & exit /b 1)
:run
rem cryptography signs and locks your portal chat account (optional; the portal works without it)
python -c "import cryptography" >nul 2>nul || (echo Installing the chat signing library, once... & python -m pip install --quiet --disable-pip-version-check cryptography || echo Couldn't install it. Everything but the portal chat still works.)
rem the built-in torrent engine for Networks (optional; the portal works without it)
python -c "import libtorrent" >nul 2>nul || (echo Installing the torrent engine, once... & python -m pip install --quiet --disable-pip-version-check libtorrent || echo Couldn't install the torrent engine. Everything else still works.)
rem the portal's own window (optional; without it the portal opens in your web browser)
python -c "import webview" >nul 2>nul || (echo Installing the portal window, once... & python -m pip install --quiet --disable-pip-version-check pywebview || echo Couldn't install it. The portal will open in your web browser instead.)
rem a desktop shortcut, once, so next time you can start it like any program
if not exist "%USERPROFILE%\Desktop\KHA INFOTECH PORTAL.lnk" powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Desktop')+'\KHA INFOTECH PORTAL.lnk'); $s.TargetPath='%~dp0start-kha-portal.bat'; $s.WorkingDirectory='%~dp0'; $s.WindowStyle=7; $s.Save()" >nul 2>nul
echo Starting KHA INFOTECH PORTAL...
where pythonw >nul 2>nul && (start "" pythonw app.py & exit /b 0)
python app.py
