@echo off
title Refresh Windows icon cache
echo.
echo Windows caches program icons, so a rebuilt .exe often keeps showing the
echo old icon in list / small-icon views until the cache is cleared.
echo.
echo [1] Quick refresh   (usually enough, nothing closes)
echo [2] Full reset      (restarts Explorer - your taskbar will blink)
echo [3] Cancel
echo.
choice /c 123 /n /m "Pick 1, 2 or 3: "

if errorlevel 3 goto :end
if errorlevel 2 goto :full
if errorlevel 1 goto :quick

:quick
echo.
echo Refreshing...
ie4uinit.exe -show
ie4uinit.exe -ClearIconCache
echo Done. If the old icon is still showing, run this again and pick [2].
goto :end

:full
echo.
echo Closing Explorer...
taskkill /f /im explorer.exe >nul 2>&1
del /a /q "%localappdata%\IconCache.db" >nul 2>&1
del /a /q "%localappdata%\Microsoft\Windows\Explorer\iconcache*" >nul 2>&1
echo Restarting Explorer...
start explorer.exe
echo Done.
goto :end

:end
echo.
pause
