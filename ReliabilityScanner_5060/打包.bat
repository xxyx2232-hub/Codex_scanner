@echo off
setlocal
cd /d %~dp0\..
if exist ReliabilityScanner_5060.zip del /f /q ReliabilityScanner_5060.zip
powershell -NoProfile -Command "Compress-Archive -Path .\ReliabilityScanner_5060\* -DestinationPath .\ReliabilityScanner_5060.zip -Force"
echo Done: ReliabilityScanner_5060.zip
endlocal
