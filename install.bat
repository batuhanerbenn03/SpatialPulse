@echo off
cd /d "%~dp0"
set "DEST=%APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\spatialpulse_qgis"
if not exist "%DEST%" mkdir "%DEST%"
xcopy /E /I /Y "spatialpulse_qgis" "%DEST%" >nul
echo Installed to %DEST%
for /d %%B in ("%APPDATA%\Blender Foundation\Blender\*") do if exist "%%B\scripts\addons" (copy /Y "spatialpulse_blender.py" "%%B\scripts\addons\" >nul & echo Blender add-on updated: %%B\scripts\addons)
echo Restart QGIS and enable "SpatialPulse" in Plugins ^> Manage and Install Plugins.
echo Toolbar: 1. Fetch Real World Data / 2. Send to Blender / 3. Live Edit Sync / Reset Origin Anchor
echo Blender: Edit ^> Preferences ^> Add-ons ^> Install from Disk ^> spatialpulse_blender.py
pause
