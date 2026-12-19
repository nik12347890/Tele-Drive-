@echo off
setlocal
where python >nul 2>&1 || (echo Python was not found. Install Python 3.11 or 3.12 and try again.& pause & exit /b 1)
python -m pip install --upgrade pip
python -m pip install standard-imghdr telethon cryptg fusepy
 echo.
echo Install WinFsp separately using its official Windows installer.
echo In the installer, include the FUSE support component.
echo Restart this PC if the installer requests it.
pause
