@echo off
rem Watch the sites.csv beside this file, from a copy of the program on this computer.
rem Put this folder (the exes, _internal, models, sites.csv, plugins) in a synced SharePoint folder:
rem the program is copied to %LOCALAPPDATA%\BillReader\app, and only files that changed are copied again,
rem so replacing the program here updates everyone the next time they start it.
rem A copy of the database is kept in BillReader-state beside sites.csv, so another computer can carry on.
rem Folder and Master in sites.csv may be relative to sites.csv (..\Electricity\North) or use %USERPROFILE%.
setlocal
set "HERE=%~dp0"
set "APP=%LOCALAPPDATA%\BillReader\app"

if not exist "%HERE%sites.csv" (
    echo sites.csv not found in %HERE%
    pause
    exit /b 1
)

echo Copying the program to %APP% ...
robocopy "%HERE%_internal" "%APP%\_internal" /MIR /R:2 /W:2 /NFL /NDL /NJH /NJS /NP >nul
robocopy "%HERE%models" "%APP%\models" /MIR /R:2 /W:2 /NFL /NDL /NJH /NJS /NP >nul
robocopy "%HERE%." "%APP%" TaipowerBillReader.exe TaipowerBillReaderCLI.exe /R:2 /W:2 /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 echo Some files could not be copied; is the program already running on this computer?

if not exist "%APP%\TaipowerBillReaderCLI.exe" (
    echo The program could not be copied to %APP%
    pause
    exit /b 1
)

"%APP%\TaipowerBillReaderCLI.exe" watch "%HERE%sites.csv" --share-state %*
if errorlevel 1 pause
