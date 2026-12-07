@echo off
cd /d "%~dp0"
python -m pip install -q -r requirements-free.txt
start "" pythonw drizzyion_free.py
