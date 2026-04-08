# PolyHelper

PolyHelper is a Tkinter desktop app for Polymarket daily temperature markets.  
It fetches all temperature contracts for a selected day, merges markets by place/date, compares them with live weather forecasts, and gives a single bet recommendation per location.

## Features

- Pulls temperature-tagged events from Polymarket's Gamma API.
- Loads all option contracts for the selected date (not limited to top 10).
- Fetches weather data from Open-Meteo public APIs.
- Shows one consolidated recommendation per place/day.
- Displays local units by country (`C` / `F`).
- Opens event links directly from the app (`View here`).
- Includes light/dark mode, theme persistence, and settings toggles.

## Limitations

- No support for autotrading yet.
- Information may be incorrect, this is NOT financial advice.

## Requirements

- Python 3.10+ (tested on Windows 11)
- Internet connection (for Polymarket and Open-Meteo APIs)

## Installation

```bash
pip install -r requirements.txt
```

## Run

```bash
python app.py
```

## Usage

1. Enter a date in the date field (`YYYY-MM-DD`).
2. Press `Enter` to load recommendations.
3. Double-click `View here` in a row to open the Polymarket event page.
4. Open settings via the top-right cog icon to adjust theme and behavior.

## Settings

Settings are saved in `app_settings.json` in the project root.

Current toggles:
- Dark mode
- Compact table rows
- Open links on single click
- Show detailed loading status

## Files

- `app.py` - main desktop application
- `polyhelper.ico` - app icon
- `app_settings.json` - saved preferences (created at runtime)

## Notes

- Recommendations are heuristic/model-based and are not financial advice.
- Market parsing is text-based and depends on contract wording.
- Forecast-based probabilities are estimates and can differ from realized outcomes.
