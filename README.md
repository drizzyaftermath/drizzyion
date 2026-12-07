# DrizzyIon — Aion 2 screen advisor + live overlay

A small Windows app that reads your Aion 2 screen and gives you build, upgrade, gear/weapon comparison, respec and progression advice for your class, powered by Claude.

There are two versions:

| | **DrizzyIon FREE** (`run_free.bat`) | **DrizzyIon AI** (`run.bat`) |
|---|---|---|
| Cost | Free: no account, no key | Claude API credits (a few cents per scan) |
| Reads screen with | Windows built-in OCR (runs on your PC) | Claude vision |
| Advice from | Library rules (`library/*.md` + `rules.json`) | Claude + the same library |
| Good at | Item compare by your class stat weights, wrong-weapon check, enchant stop points, stat caps, shop buy/skip, stigma/Daevanion/skill order, item-level content gates, progression plan, weekly reset timer | Everything FREE does, plus understanding any screen, explaining why, follow-up questions, custom plans |
| Library updates | **Get latest library** downloads the newest library from this GitHub repo | **Update library** runs the updater agent, which researches new patches |

Both versions only take screenshots. It never reads game memory or sends keystrokes to the game.

## Features
- **Live overlay (F9):** checks your screen every few seconds and only calls Claude when the screen changes. It shows *what to do now*, up to 3 quick tips, and a red **RESET** line when a respec or gear-path change is worth it.
- **Progression path:** builds a step-by-step plan for your class and focus (PvE/PvP), using current meta from the web. The current step stays pinned in the overlay, and live tips follow it.
- **Full scan (F8):** detailed advice in the main window (gear comparison, enchant priority, skills/respec, stats), with follow-up questions.
- **Lock overlay (F10):** clicks pass through the overlay to the game. Unlock it to drag it around.
- The overlay and main window are hidden from screenshots, so Claude never reads its own tips.
- **Built-in knowledge library** (`library/`): general systems plus a file for each of the 8 classes. Every request uses it instead of searching the web.

## The knowledge library and how it stays current
```
library/
  general.md        leveling, enchanting, Daevanion, stigmas, respec costs, routine, content gates, currencies, stats
  classes/*.md      per class: weapon, stat priority, skills, stigmas (PvE/PvP), Daevanion, gear, rotation, tips
  findings.md       confirmed facts that override the guides
  sources.md        where the info came from and what's still unread
  meta.json         version and newest patch covered
  changelog.md      history of applied updates (created on the first update)
  history/          backups of the old files from every update
```
Findings are how the library learns:
- **You:** type something you confirmed in game into the box and click **Save as finding**. It's tagged `[you]`.
- **The advisor:** in live mode, when the screen clearly shows a fact that's missing from the library or contradicts it (an exact skill name, cap or cost), it saves it automatically, tagged `[advisor]`.

**Free version:** `rules.json` holds the machine-readable part of the library (stat weights, screen keywords, content gates, shop rules, plan template). The free app uses it together with the class `.md` files. **Get latest library** downloads the newest files from GitHub and keeps your findings.

**Updater agent (needs an API key):** click **Update library** in the app, or run `python update_library.py`. It researches patch notes and newer guides since the last update, folds in your findings, and writes *proposals* to `library/proposed/`. Nothing changes until you approve:
```
python update_library.py --diff      # see exactly what would change
python update_library.py --apply     # accept (old files are backed up)
python update_library.py --discard   # reject
python update_library.py --topic ranger   # update just one file
```
Run it after each patch. Updating everything costs roughly $2-4; a single file costs about $0.20-0.50. You can also edit the markdown files by hand.

## Free version setup
1. Install Python 3.10+ (tick "Add to PATH").
2. Double-click `run_free.bat`.
3. Pick your class and PvE/PvP. Open an item tooltip, enchant, stigma, Daevanion, shop or stats window and press **F8**, or **F9** for live mode.

Tips for FREE:
- Set the game language to English, because the rules match English words.
- Item comparison works when two tooltips are side by side. The one that says "Equipped" is treated as your current item.
- If a screen isn't recognized, click **Save OCR text**. That saves exactly what the OCR read to `ocr_dumps/` (not uploaded anywhere), which is what's needed to tune the rules.

## AI version setup
1. Install Python 3.10+ (tick "Add to PATH").
2. Get API credentials, using either option:
   - `ant auth login` (Claude Console browser sign-in), or
   - set an API key from https://console.anthropic.com:
     `setx ANTHROPIC_API_KEY "sk-ant-..."` and then open a new terminal.
3. Double-click `run.bat`, or run `pip install -r requirements.txt` and then `python drizzyion.py`.

Run Aion 2 in **Borderless Windowed** mode. In exclusive fullscreen the overlay can't sit on top of the game and screenshots may come out black. If the F8/F9/F10 hotkeys don't fire while the game is focused, run the app as administrator.

## Cost
It uses `claude-opus-5-5`. A live check costs roughly a cent or two, and it only runs when your screen actually changes. Raise "Live check every" to spend less. Web search is off by default because the library covers it. The library is prompt-cached, so it adds very little per request.

Settings and your plan are saved in `%USERPROFILE%\.drizzyion.json`.

## Anti-cheat note
The app only takes passive screenshots, the same as streaming or recording software. Still, check Aion 2's terms of service for third-party overlays. Use it at your own risk.
