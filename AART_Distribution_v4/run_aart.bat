@echo off
echo ========================================
echo   AART - Amazon Automated Rostering Tool
echo ========================================
echo.
echo Select which app to run:
echo   1. AART Main App (Weekly Planner)
echo   2. AART Ramadan Planner v2
echo   3. AART Tuner v2
echo.
set /p choice="Enter choice (1/2/3): "

if "%choice%"=="1" (
    echo Starting AART Main App...
    python -m streamlit run app_roster_weekly.py
) else if "%choice%"=="2" (
    echo Starting AART Ramadan Planner v2...
    python -m streamlit run app_ramadan_v2.py
) else if "%choice%"=="3" (
    echo Starting AART Tuner v2...
    python -m streamlit run app_v12_tuner_v2.py
) else (
    echo Invalid choice. Starting Main App...
    python -m streamlit run app_roster_weekly.py
)
pause
