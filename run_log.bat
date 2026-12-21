@echo off
if /i not "%~1"=="__hidden" (
    wscript.exe "%~dp0run_silent.vbs"
    exit /b 0
)
cd /d "%~dp0"
if not exist logs mkdir logs
set "ROOT=%~dp0"
>> "%ROOT%logs\dashboard.log" echo [%date% %time%] launcher 시작
"%ROOT%.venv\Scripts\pythonw.exe" "%ROOT%dashboard.py" >> "%ROOT%logs\dashboard.log" 2>&1
set "EXIT_CODE=%ERRORLEVEL%"
>> "%ROOT%logs\dashboard.log" echo [%date% %time%] launcher 종료: exit_code=%EXIT_CODE%
