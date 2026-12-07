# DrizzyIon — Aion 2 screen advisor + live overlay

A small Windows app that reads your Aion 2 screen and gives you build, upgrade, gear/weapon comparison, respec and progression advice for your class, powered by Claude.

It only takes screenshots. It never reads game memory or sends keystrokes to the game.

## Features
- **Live overlay (F9):** checks your screen every few seconds and only calls Claude when the screen changes. It shows *what to do now*, up to 3 quick tips, and a red **RESET** line when a respec or gear-path change is worth it.
- **Progression path:** builds a step-by-step plan for your class and focus (PvE/PvP), using current meta from the web. The current step stays pinned in the overlay, and live tips follow it.
- **Full scan (F8):** detailed advice in the main window (gear comparison, enchant priority, skills/respec, stats), with follow-up questions.
- **Lock overlay (F10):** clicks pass through the overlay to the game. Unlock it to drag it around.
- The overlay and main window are hidden from screenshots, so Claude never reads its own tips.

## Setup
1. Install Python 3.10+ (tick "Add to PATH").
2. Get API credentials, using either option:
   - `ant auth login` (Claude Console browser sign-in), or
   - set an API key from https://console.anthropic.com:
     `setx ANTHROPIC_API_KEY "sk-ant-..."` and then open a new terminal.
3. Double-click `run.bat`, or run `pip install -r requirements.txt` and then `python drizzyion.py`.

Run Aion 2 in **Borderless Windowed** mode. In exclusive fullscreen the overlay can't sit on top of the game and screenshots may come out black. If the F8/F9/F10 hotkeys don't fire while the game is focused, run the app as administrator.

## Cost
It uses `claude-opus-5-5`. A live check costs roughly a cent or two, and it only runs when your screen actually changes. Raise "Live check every" to spend less. Turning off "Look up current meta online" makes scans faster and cheaper.

Settings and your plan are saved in `%USERPROFILE%\.drizzyion.json`.

## Anti-cheat note
The app only takes passive screenshots, the same as streaming or recording software. Still, check Aion 2's terms of service for third-party overlays. Use it at your own risk.
