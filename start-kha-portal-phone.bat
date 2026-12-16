@echo off
title KHA INFOTECH PORTAL (phone access)
cd /d "%~dp0"
where python >nul 2>nul || (echo Python is not installed. Get it from https://www.python.org/downloads/ and tick "Add python.exe to PATH". & pause & exit /b 1)
if exist keys.env goto run
echo.
echo  First run: paste your Kick app keys (from kick.com Settings ^> Developer).
echo  They are saved only in keys.env in this folder, on this computer.
echo  Tip: right-click pastes in this window.
echo.
set /p KID=  Kick client ID: 
set /p KSEC=  Kick client secret: 
(echo KICK_CLIENT_ID=%KID%& echo KICK_CLIENT_SECRET=%KSEC%& echo # Optional: TWITCH_CLIENT_ID=, TWITCH_CLIENT_SECRET=, YOUTUBE_API_KEY=, TROVO_CLIENT_ID=, VAUGHN_CHANNELS=) > keys.env
:run
rem cryptography signs and locks your portal chat account (optional; the portal works without it)
python -c "import cryptography" >nul 2>nul || (echo Installing the chat signing library, once... & python -m pip install --quiet --disable-pip-version-check cryptography || echo Couldn't install it. Everything but the portal chat still works.)
rem the built-in torrent engine for Networks (optional; the portal works without it)
python -c "import libtorrent" >nul 2>nul || (echo Installing the torrent engine, once... & python -m pip install --quiet --disable-pip-version-check libtorrent || echo Couldn't install the torrent engine. Everything else still works.)
echo Starting KHA INFOTECH PORTAL... leave this window open. Close it to stop.
rem open the browser a few seconds later, once the server is up
start "" /min cmd /c "timeout /t 3 /nobreak >nul && start http://localhost:8787"
python server.py --phone
pause
