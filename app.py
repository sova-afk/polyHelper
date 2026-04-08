import ast
import json
import math
import os
import re
import threading
import tkinter as tk
import webbrowser
from dataclasses import dataclass
from datetime import UTC, date, datetime
from tkinter import ttk
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests
import pywinstyles


POLYMARKET_EVENTS_API = "https://gamma-api.polymarket.com/events"
GEOCODE_API = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_API = "https://api.open-meteo.com/v1/forecast"
UA_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; Arbitrator/1.0)"}
SETTINGS_PATH = "app_settings.json"

MONTH_PATTERNS = ("%B %d, %Y", "%b %d, %Y", "%B %d %Y", "%b %d %Y", "%B %d", "%b %d")

COUNTRY_ALIASES = {
    "us": "United States",
    "usa": "United States",
    "u.s.": "United States",
    "u.s.a.": "United States",
    "uk": "United Kingdom",
    "u.k.": "United Kingdom",
    "uae": "United Arab Emirates",
}

FAHRENHEIT_COUNTRIES = {
    "United States",
    "Bahamas",
    "Belize",
    "Cayman Islands",
    "Liberia",
    "Palau",
    "Marshall Islands",
    "Micronesia",
}


@dataclass
class TemperatureCondition:
    city: Optional[str]
    target_date: Optional[date]
    direction: Optional[str]  # "above", "below", or "equal"
    threshold_c: Optional[float]
    source_text: str


def get_json(url: str, params: Optional[Dict[str, Any]] = None) -> Any:
    response = requests.get(url, params=params, headers=UA_HEADERS, timeout=15)
    response.raise_for_status()
    return response.json()


def parse_jsonish_list(value: Any) -> List[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = ast.literal_eval(value)
            if isinstance(parsed, list):
                return parsed
        except (SyntaxError, ValueError):
            pass
    return []


def market_volume(market: Dict[str, Any]) -> float:
    for key in ("volumeNum", "volume", "liquidityNum", "liquidity"):
        raw = market.get(key)
        try:
            return float(raw)
        except (TypeError, ValueError):
            continue
    return 0.0


def event_volume(event: Dict[str, Any]) -> float:
    for key in ("volume", "liquidity"):
        raw = event.get(key)
        try:
            return float(raw)
        except (TypeError, ValueError):
            continue
    return 0.0


def looks_like_temperature_market(market: Dict[str, Any]) -> bool:
    text = " ".join(
        filter(None, [market.get("question"), market.get("description"), market.get("slug")])
    ).lower()
    return any(term in text for term in ("temperature", "degrees", "fahrenheit", "celsius", "highest temperature"))


def parse_date_from_text(text: str) -> Optional[date]:
    text_low = text.lower()
    today_utc = datetime.now(UTC).date()
    if "tomorrow" in text_low:
        return today_utc.fromordinal(today_utc.toordinal() + 1)
    if "today" in text_low:
        return today_utc

    iso_match = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", text)
    if iso_match:
        try:
            return datetime.strptime(iso_match.group(1), "%Y-%m-%d").date()
        except ValueError:
            pass

    month_match = re.search(r"\b([A-Za-z]{3,9}\s+\d{1,2}(?:,\s*\d{4})?)\b", text)
    if month_match:
        token = re.sub(r"\s+", " ", month_match.group(1)).strip()
        for pattern in MONTH_PATTERNS:
            try:
                parsed = datetime.strptime(token, pattern).date()
                if "%Y" not in pattern:
                    parsed = parsed.replace(year=datetime.now(UTC).year)
                return parsed
            except ValueError:
                continue
    return None


def clean_location_candidate(raw_location: str) -> str:
    cleaned = re.sub(r"\s+", " ", raw_location).strip(" ,.?")
    cleaned = re.sub(
        r"\b(will|be|is|are|was|were|reach|hit|above|below|over|under|greater|less|than)\b.*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip(" ,.?")
    return cleaned


def parse_temperature_condition(question: str) -> TemperatureCondition:
    q = question or ""
    q_low = q.lower()

    city = None
    location_patterns = [
        r"\b(?:in|at|for)\s+([A-Za-z][A-Za-z .'-]{1,60}?)(?:\s+on\b|\s+tomorrow\b|\s+today\b|\?|,|$)",
        r"\b(?:in|at|for)\s+([A-Za-z][A-Za-z .'-]{1,60}?)(?:\s+will\b|\s+be\b|\s+reach\b|\s+hit\b)",
    ]
    for pattern in location_patterns:
        city_match = re.search(pattern, q, re.IGNORECASE)
        if city_match:
            candidate = clean_location_candidate(city_match.group(1))
            if candidate:
                city = candidate
                break

    target_date = parse_date_from_text(q)
    direction = None
    if any(token in q_low for token in ("or higher", "above", "over", "exceed", "greater than", ">")):
        direction = "above"
    elif any(token in q_low for token in ("or below", "below", "under", "less than", "<")):
        direction = "below"

    threshold_c = None
    temp_match = re.search(r"\b(-?\d{1,3}(?:\.\d+)?)\s*(?:°?\s*[fFcC]|degrees?)\b", q)
    if temp_match:
        threshold_c = float(temp_match.group(1))
        if re.search(r"\b(f|fahrenheit)\b", q_low):
            threshold_c = (threshold_c - 32.0) * 5.0 / 9.0
    if direction is None and threshold_c is not None:
        direction = "equal"

    return TemperatureCondition(city=city, target_date=target_date, direction=direction, threshold_c=threshold_c, source_text=q)


def looks_like_location_daily_temperature_market(market: Dict[str, Any]) -> bool:
    question = (market.get("question") or "").strip()
    if not question:
        return False
    condition = parse_temperature_condition(question)
    return bool(condition.city and condition.target_date and condition.threshold_c is not None and condition.direction)


def fetch_top_temperature_markets(top_n: int = 10) -> List[Dict[str, Any]]:
    candidates: List[Dict[str, Any]] = []
    offset = 0
    per_page = 100

    while len(candidates) < (top_n * 5) and offset < 500:
        events = get_json(
            POLYMARKET_EVENTS_API,
            params={"active": "true", "closed": "false", "tag_slug": "temperature", "limit": per_page, "offset": offset},
        )
        if not events:
            break
        for event in events:
            for market in event.get("markets") or []:
                if looks_like_temperature_market(market) and looks_like_location_daily_temperature_market(market):
                    market_copy = dict(market)
                    market_copy["_event_title"] = event.get("title")
                    candidates.append(market_copy)
        offset += per_page

    candidates.sort(key=market_volume, reverse=True)
    return candidates[:top_n]


def fetch_temperature_markets_for_date(
    selected_date: date,
    top_events: Optional[int] = None,
    progress: Optional[Callable[[str], None]] = None,
) -> List[Dict[str, Any]]:
    events_for_day: List[Dict[str, Any]] = []
    offset = 0
    per_page = 100

    while offset < 500:
        if progress:
            progress(f"Fetching temperature events page offset={offset}...")
        events = get_json(
            POLYMARKET_EVENTS_API,
            params={"active": "true", "closed": "false", "tag_slug": "temperature", "limit": per_page, "offset": offset},
        )
        if not events:
            break
        for event in events:
            event_day = parse_date_from_text(event.get("title", ""))
            if event_day == selected_date:
                events_for_day.append(event)
        offset += per_page

    if progress:
        progress(f"Matched {len(events_for_day)} events for {selected_date.isoformat()}.")
    events_for_day.sort(key=event_volume, reverse=True)
    selected_events = events_for_day if top_events is None else events_for_day[:top_events]
    if progress:
        progress(f"Using top {len(selected_events)} events by volume.")

    markets: List[Dict[str, Any]] = []
    for event in selected_events:
        event_title = event.get("title", "")
        event_slug = event.get("slug")
        if progress:
            progress(f"Collecting all options from event: {event_title}")
        for market in event.get("markets") or []:
            if not looks_like_temperature_market(market):
                continue
            condition = parse_temperature_condition(market.get("question", ""))
            if condition.target_date != selected_date:
                continue
            market_copy = dict(market)
            market_copy["_event_title"] = event_title
            market_copy["_event_slug"] = event_slug
            markets.append(market_copy)
    markets.sort(key=market_volume, reverse=True)
    if progress:
        progress(f"Collected {len(markets)} option markets.")
    return markets


def extract_yes_probability(market: Dict[str, Any]) -> Optional[float]:
    outcomes = parse_jsonish_list(market.get("outcomes"))
    prices = parse_jsonish_list(market.get("outcomePrices"))
    if not outcomes or not prices or len(outcomes) != len(prices):
        return None
    for outcome, price in zip(outcomes, prices):
        if str(outcome).strip().lower() == "yes":
            try:
                return float(price)
            except (TypeError, ValueError):
                return None
    return None


def geocode_city(city: str) -> Optional[Tuple[float, float, str, str]]:
    normalized = city.strip()
    alias_key = normalized.lower().strip(".")
    if alias_key in COUNTRY_ALIASES:
        normalized = COUNTRY_ALIASES[alias_key]

    payload = get_json(GEOCODE_API, params={"name": normalized, "count": 1, "language": "en"})
    results = payload.get("results") or []
    if not results:
        return None
    best = results[0]
    city_name = best.get("name", normalized)
    country = best.get("country", "")
    location_label = f"{city_name}, {country}".strip(", ")
    return float(best["latitude"]), float(best["longitude"]), location_label, country


def fetch_weather_for_day(latitude: float, longitude: float, target_day: date) -> Optional[Dict[str, float]]:
    payload = get_json(
        FORECAST_API,
        params={
            "latitude": latitude,
            "longitude": longitude,
            "daily": "temperature_2m_max,temperature_2m_min",
            "temperature_unit": "celsius",
            "timezone": "UTC",
            "start_date": target_day.isoformat(),
            "end_date": target_day.isoformat(),
        },
    )
    daily = payload.get("daily") or {}
    days = daily.get("time") or []
    tmax = daily.get("temperature_2m_max") or []
    tmin = daily.get("temperature_2m_min") or []
    if not days:
        return None
    return {"max_c": float(tmax[0]), "min_c": float(tmin[0])}


def compare_market_vs_weather(yes_probability: Optional[float], condition: TemperatureCondition, weather: Optional[Dict[str, float]]) -> Dict[str, Any]:
    result: Dict[str, Any] = {"weather_pick": "Unknown", "agreement": "Unknown", "reason": "Insufficient parsed market details."}
    if weather is None or condition.threshold_c is None or condition.direction is None:
        return result

    forecast_value = weather["max_c"]
    if condition.direction == "above":
        weather_yes = forecast_value > condition.threshold_c
    elif condition.direction == "below":
        weather_yes = forecast_value < condition.threshold_c
    else:
        weather_yes = round(forecast_value) == round(condition.threshold_c)
    weather_pick = "YES" if weather_yes else "NO"

    agreement = "Unknown"
    if yes_probability is not None:
        market_pick = "YES" if yes_probability >= 0.5 else "NO"
        agreement = "Agree" if market_pick == weather_pick else "Disagree"

    result.update(
        {
            "weather_pick": weather_pick,
            "agreement": agreement,
            "reason": f"Threshold {condition.direction} {condition.threshold_c:.1f}C vs forecast max {forecast_value:.1f}C.",
        }
    )
    return result


def uses_fahrenheit(country: str) -> bool:
    return country in FAHRENHEIT_COUNTRIES


def c_to_f(temp_c: float) -> float:
    return (temp_c * 9.0 / 5.0) + 32.0


def format_temp_for_country(temp_c: Optional[float], country: str) -> str:
    if temp_c is None:
        return "-"
    if uses_fahrenheit(country):
        return f"{c_to_f(temp_c):.1f}°F"
    return f"{temp_c:.1f}°C"


def normal_cdf(x: float, mu: float, sigma: float) -> float:
    if sigma <= 0:
        return 1.0 if x >= mu else 0.0
    z = (x - mu) / (sigma * math.sqrt(2.0))
    return 0.5 * (1.0 + math.erf(z))


def estimate_yes_probability_from_forecast(
    forecast_max_c: float, threshold_c: float, direction: str, sigma_c: float = 1.8
) -> float:
    if direction == "above":
        return max(0.0, min(1.0, 1.0 - normal_cdf(threshold_c, forecast_max_c, sigma_c)))
    if direction == "below":
        return max(0.0, min(1.0, normal_cdf(threshold_c, forecast_max_c, sigma_c)))
    # "equal" contracts are approximated as a 1-degree bucket centered on threshold.
    low = normal_cdf(threshold_c - 0.5, forecast_max_c, sigma_c)
    high = normal_cdf(threshold_c + 0.5, forecast_max_c, sigma_c)
    return max(0.0, min(1.0, high - low))


def ai_recommendation_from_options(
    options: List[Dict[str, Any]], forecast_max_c: float, country: str
) -> Tuple[str, str]:
    best = None
    for option in options:
        threshold_c = option.get("threshold_c")
        direction = option.get("direction")
        market_yes = option.get("yes_prob")
        if threshold_c is None or direction not in ("above", "below", "equal") or market_yes is None:
            continue
        fair_yes = estimate_yes_probability_from_forecast(forecast_max_c, float(threshold_c), str(direction))
        edge_yes = fair_yes - float(market_yes)
        option_volume = max(0.0, float(option.get("volume", 0.0)))
        # Use volume as reliability weighting so tiny markets influence less.
        liquidity_weight = min(1.0, math.log1p(option_volume) / 6.0)
        weighted_edge = edge_yes * liquidity_weight
        candidate = {
            "threshold_c": float(threshold_c),
            "market_yes": float(market_yes),
            "fair_yes": fair_yes,
            "weighted_edge": weighted_edge,
            "abs_weighted_edge": abs(weighted_edge),
        }
        if best is None or candidate["abs_weighted_edge"] > best["abs_weighted_edge"]:
            best = candidate

    if best is None:
        return "Bet -", "Insufficient market odds data"

    side = "YES" if best["weighted_edge"] >= 0 else "NO"
    chance = best["fair_yes"] if side == "YES" else (1.0 - best["fair_yes"])
    market_side_prob = best["market_yes"] if side == "YES" else (1.0 - best["market_yes"])
    bet_temp = f"Bet {format_temp_for_country(best['threshold_c'], country)}"
    explain = f"{side} {chance*100:.0f}% weather vs {market_side_prob*100:.0f}% market"
    return bet_temp, explain


def build_rows(markets: List[Dict[str, Any]], progress: Optional[Callable[[str], None]] = None) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    geocode_cache: Dict[str, Optional[Tuple[float, float, str]]] = {}
    weather_cache: Dict[Tuple[str, str], Optional[Dict[str, float]]] = {}
    grouped: Dict[Tuple[str, str, str], Dict[str, Any]] = {}

    for market in markets:
        question = market.get("question", "(no question)")
        condition = parse_temperature_condition(question)
        if not condition.city or not condition.target_date:
            continue

        location_label = "Unknown"
        country_label = "Unknown"

        city_key = condition.city.strip().lower()
        if city_key not in geocode_cache:
            if progress:
                progress(f"Geocoding location: {condition.city}")
            geocode_cache[city_key] = geocode_city(condition.city)
        geo = geocode_cache[city_key]
        if not geo:
            continue

        lat, lon, location_label, country_label = geo
        weather_key = (city_key, condition.target_date.isoformat())
        if weather_key not in weather_cache:
            if progress:
                progress(f"Fetching weather for {location_label} on {condition.target_date.isoformat()}")
            weather_cache[weather_key] = fetch_weather_for_day(lat, lon, condition.target_date)
        weather = weather_cache[weather_key]
        if not weather:
            continue

        group_key = (country_label, location_label, condition.target_date.isoformat())
        entry = grouped.setdefault(
            group_key,
            {
                "country": country_label,
                "location": location_label,
                "date": condition.target_date.isoformat(),
                "thresholds_c": [],
                "forecast_c": weather["max_c"],
                "url": (
                    f"https://polymarket.com/event/{market.get('_event_slug')}"
                    if market.get("_event_slug")
                    else (f"https://polymarket.com/event/{market.get('slug')}" if market.get("slug") else "-")
                ),
                "volume": 0.0,
                "options": [],
            },
        )
        if condition.threshold_c is not None:
            entry["thresholds_c"].append(condition.threshold_c)
        entry["options"].append(
            {
                "threshold_c": condition.threshold_c,
                "direction": condition.direction,
                "yes_prob": extract_yes_probability(market),
                "volume": market_volume(market),
            }
        )
        entry["volume"] += market_volume(market)

    for entry in grouped.values():
        thresholds = sorted({round(float(t), 1) for t in entry["thresholds_c"]})
        forecast_c = float(entry["forecast_c"])
        if not thresholds:
            continue
        bet_label, ai_text = ai_recommendation_from_options(entry["options"], forecast_c, entry["country"])

        rows.append(
            {
                "Country": entry["country"],
                "Location": entry["location"],
                "Date": entry["date"],
                "Bet": bet_label,
                "AI Recommendation": ai_text,
                "Forecast Max": format_temp_for_country(forecast_c, entry["country"]),
                "Vol": f"{entry['volume']:.0f}",
                "Link": "View here",
                "Polymarket URL": entry["url"],
                "_country_sort": entry["country"].lower(),
                "_location_sort": entry["location"].lower(),
                "_date_sort": entry["date"],
            }
        )

    rows.sort(key=lambda r: (r["_country_sort"], r["_location_sort"], r["_date_sort"]))
    return rows


class ArbitratorApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("PolyHelper")
        self.app_icon = self._create_app_icon()
        self.root.iconphoto(True, self.app_icon)
        if os.path.exists("polyhelper.ico"):
            try:
                self.root.iconbitmap("polyhelper.ico")
            except Exception:
                pass
        self.root.geometry("1170x740")
        self.root.minsize(980, 620)
        settings = self._load_settings()
        self.theme_mode = settings.get("theme_mode", "light")
        if self.theme_mode not in ("light", "dark"):
            self.theme_mode = "light"
        self.compact_rows = bool(settings.get("compact_rows", False))
        self.open_link_single_click = bool(settings.get("open_link_single_click", False))
        self.show_detailed_status = bool(settings.get("show_detailed_status", True))
        self.colors = self._get_theme_colors(self.theme_mode)
        self.root.configure(bg=self.colors["app_bg"])

        style = ttk.Style(self.root)
        if "alt" in style.theme_names():
            style.theme_use("alt")
        elif "clam" in style.theme_names():
            style.theme_use("clam")
        self.style = style
        self.style.configure("TButton", padding=(10, 7))
        self.style.configure("Treeview", rowheight=30, font=("Segoe UI", 9))
        self.style.configure("Treeview.Heading", font=("Segoe UI Semibold", 9), relief="flat", borderwidth=0)
        self.style.map("Treeview.Heading", relief=[("active", "flat"), ("pressed", "flat")])

        shell = ttk.Frame(root, style="App.TFrame", padding=14)
        shell.pack(fill="both", expand=True)

        top_frame = ttk.Frame(shell, style="App.TFrame")
        top_frame.pack(fill="x", pady=(0, 10))
        ttk.Label(top_frame, text="Polymarket Bet Assistant", style="Title.TLabel").pack(side="left")
        ttk.Label(top_frame, text="Simple daily recommendations from forecast vs market lines", style="Sub.TLabel").pack(
            side="left", padx=(12, 0), pady=(4, 0)
        )
        self.settings_btn = tk.Button(
            top_frame,
            text="⚙",
            command=self._open_settings,
            relief="flat",
            bd=0,
            highlightthickness=0,
            padx=8,
            pady=2,
            font=("Segoe UI Symbol", 13),
            cursor="hand2",
        )
        self.settings_btn.pack(side="right")

        control_card = ttk.Frame(shell, style="Card.TFrame", padding=12)
        control_card.pack(fill="x")

        self.date_var = tk.StringVar(value=datetime.now(UTC).date().isoformat())
        self.date_placeholder = "YYYY-MM-DD"
        ttk.Label(control_card, text="Date", style="Sub.TLabel").pack(side="left")
        self.date_entry = ttk.Entry(control_card, textvariable=self.date_var, width=14)
        self.date_entry.pack(side="left", padx=(8, 8))

        self.status_var = tk.StringVar(value="Ready")
        self.status_label = ttk.Label(control_card, textvariable=self.status_var, style="Status.TLabel")
        self.status_label.pack(side="left", padx=(16, 0))
        self.date_entry.bind("<Return>", lambda _event: self.refresh_data())
        self.date_entry.bind("<FocusIn>", self._on_date_focus_in)
        self.date_entry.bind("<FocusOut>", self._on_date_focus_out)
        self.root.bind("<Return>", lambda _event: self.refresh_data())

        self.progress = ttk.Progressbar(shell, mode="indeterminate")
        self.progress.pack(fill="x", pady=(8, 10))
        self.progress.stop()
        self.progress.pack_forget()

        table_card = ttk.Frame(shell, style="Card.TFrame", padding=10)
        table_card.pack(fill="both", expand=True)

        columns = ("Location", "Date", "Bet", "AI Recommendation", "Forecast Max", "Link")
        self.table = ttk.Treeview(table_card, columns=columns, show="headings", selectmode="browse")
        for col in columns:
            self.table.heading(col, text=col)
            if col == "Location":
                width = 300
            elif col == "Bet":
                width = 200
            elif col == "AI Recommendation":
                width = 240
            elif col in ("Date", "Forecast Max"):
                width = 130
            elif col == "Link":
                width = 100
            else:
                width = 90
            anchor = "center" if col in ("Link",) else "w"
            self.table.column(col, width=width, anchor=anchor, stretch=col == "Location")
        self.table.bind("<Double-1>", self._open_selected_link)
        self.table.bind("<ButtonRelease-1>", self._on_table_single_click)
        self.table.bind("<Motion>", self._on_table_motion)
        self.table.bind("<Leave>", self._on_table_leave)
        self.table.tag_configure("even", background="#ffffff")
        self.table.tag_configure("odd", background="#f7faff")
        self.table.tag_configure("link_hover", foreground="#5a4fcf")
        self._row_urls: Dict[str, str] = {}
        self._row_base_tags: Dict[str, Tuple[str, ...]] = {}
        self._hover_item_id: Optional[str] = None

        self.table.configure(yscrollcommand=lambda *_: None)
        self.table.pack(side="left", fill="both", expand=True)

        # Keep scrolling behavior without showing a visible scrollbar.
        self.table.bind("<MouseWheel>", self._on_mousewheel)

        self._apply_theme()
        self._apply_preferences()
        self.status_var.set("Type a date and press Enter. Double-click 'View here' to open Polymarket.")

    def refresh_data(self) -> None:
        if self.date_var.get().strip() == self.date_placeholder:
            self.status_var.set("Enter a date in YYYY-MM-DD format.")
            return
        try:
            chosen_date = datetime.strptime(self.date_var.get().strip(), "%Y-%m-%d").date()
        except ValueError:
            self.status_var.set("Invalid date format. Use YYYY-MM-DD.")
            return

        self.status_var.set(f"Loading markets and weather data for {chosen_date.isoformat()}...")
        self.progress.pack(fill="x", padx=12, pady=(0, 8))
        self.progress.start(12)
        threading.Thread(target=self._load_data_worker, args=(chosen_date,), daemon=True).start()

    def _load_data_worker(self, chosen_date: date) -> None:
        def progress(msg: str) -> None:
            if self.show_detailed_status:
                self.root.after(0, self.status_var.set, msg)

        try:
            markets = fetch_temperature_markets_for_date(chosen_date, top_events=None, progress=progress)
            rows = build_rows(markets, progress=progress)
            progress("Finished building recommendations.")
            self.root.after(0, self._render_rows, rows, "")
        except Exception as exc:
            self.root.after(0, self._render_rows, [], str(exc))

    def _render_rows(self, rows: List[Dict[str, str]], error: str) -> None:
        for item in self.table.get_children():
            self.table.delete(item)
        self._row_urls.clear()
        self._row_base_tags.clear()
        self._hover_item_id = None

        if error:
            self.status_var.set(f"Error: {error}")
        elif not rows:
            self.status_var.set("No temperature markets found for that date.")
        else:
            for idx, row in enumerate(rows):
                tag = "even" if idx % 2 == 0 else "odd"
                item_id = self.table.insert("", "end", values=tuple(row[col] for col in self.table["columns"]), tags=(tag,))
                self._row_urls[item_id] = row.get("Polymarket URL", "")
                self._row_base_tags[item_id] = (tag,)
            self.status_var.set(f"Loaded {len(rows)} place/day recommendations.")

        self.progress.stop()
        self.progress.pack_forget()

    def _open_selected_link(self, _event: tk.Event) -> None:
        selected = self.table.selection()
        if not selected:
            return
        try:
            link_index = self.table["columns"].index("Link")
        except ValueError:
            return
        clicked_col = self.table.identify_column(_event.x)
        if clicked_col != f"#{link_index + 1}":
            return
        item_id = selected[0]
        url = self._row_urls.get(item_id, "")
        if isinstance(url, str) and url.startswith("http"):
            webbrowser.open(url)
            self.status_var.set(f"Opened: {url}")

    def _on_table_motion(self, event: tk.Event) -> None:
        try:
            link_index = self.table["columns"].index("Link")
        except ValueError:
            return

        item_id = self.table.identify_row(event.y)
        col = self.table.identify_column(event.x)
        is_link_cell = bool(item_id) and col == f"#{link_index + 1}"

        if is_link_cell:
            self.table.configure(cursor="hand2")
            if self._hover_item_id != item_id:
                self._clear_hover_state()
                base_tags = self._row_base_tags.get(item_id, tuple())
                self.table.item(item_id, tags=base_tags + ("link_hover",))
                self._hover_item_id = item_id
        else:
            self.table.configure(cursor="")
            self._clear_hover_state()

    def _on_table_leave(self, _event: tk.Event) -> None:
        self.table.configure(cursor="")
        self._clear_hover_state()

    def _on_table_single_click(self, event: tk.Event) -> None:
        if self.open_link_single_click:
            self._open_selected_link(event)

    def _on_mousewheel(self, event: tk.Event) -> None:
        # Windows mouse wheel delta is multiple of 120.
        delta = int(-event.delta / 120) if event.delta else 0
        if delta != 0:
            self.table.yview_scroll(delta, "units")

    def _on_date_focus_in(self, _event: tk.Event) -> None:
        if self.date_var.get().strip() == self.date_placeholder:
            self.date_var.set("")

    def _on_date_focus_out(self, _event: tk.Event) -> None:
        if not self.date_var.get().strip():
            self.date_var.set(self.date_placeholder)

    def _clear_hover_state(self) -> None:
        if self._hover_item_id:
            base_tags = self._row_base_tags.get(self._hover_item_id, tuple())
            self.table.item(self._hover_item_id, tags=base_tags)
            self._hover_item_id = None

    def _get_theme_colors(self, mode: str) -> Dict[str, str]:
        if mode == "dark":
            return {
                "app_bg": "#1e1f22",
                "card_bg": "#25262b",
                "title_fg": "#f2f3f5",
                "sub_fg": "#a9b0bc",
                "status_fg": "#c9d1d9",
                "entry_bg": "#2b2d31",
                "entry_fg": "#e6eaf0",
                "tree_bg": "#25262b",
                "tree_fg": "#dce3eb",
                "heading_bg": "#2b2d31",
                "heading_fg": "#b8c0cc",
                "row_even": "#25262b",
                "row_odd": "#2a2c31",
                "link": "#9b87f5",
                "toggle_on_bg": "#4f46e5",
                "toggle_on_fg": "#f8fafc",
                "toggle_off_bg": "#3a3d45",
                "toggle_off_fg": "#cbd5e1",
                "btn_primary_bg": "#4f46e5",
                "btn_primary_fg": "#f8fafc",
                "btn_secondary_bg": "#2f3440",
                "btn_secondary_fg": "#cbd5e1",
            }
        return {
            "app_bg": "#eef2f7",
            "card_bg": "#ffffff",
            "title_fg": "#0f172a",
            "sub_fg": "#5b6475",
            "status_fg": "#334155",
            "entry_bg": "#ffffff",
            "entry_fg": "#1f2937",
            "tree_bg": "#ffffff",
            "tree_fg": "#111827",
            "heading_bg": "#f3f6fc",
            "heading_fg": "#1e293b",
            "row_even": "#ffffff",
            "row_odd": "#f7faff",
            "link": "#5a4fcf",
            "toggle_on_bg": "#5b4fd6",
            "toggle_on_fg": "#ffffff",
            "toggle_off_bg": "#e5e7eb",
            "toggle_off_fg": "#475569",
            "btn_primary_bg": "#5b4fd6",
            "btn_primary_fg": "#ffffff",
            "btn_secondary_bg": "#e5e7eb",
            "btn_secondary_fg": "#475569",
        }

    def _apply_theme(self) -> None:
        c = self.colors
        self.root.configure(bg=c["app_bg"])
        self.style.configure("App.TFrame", background=c["app_bg"])
        self.style.configure("Card.TFrame", background=c["card_bg"], relief="flat")
        self.style.configure("Title.TLabel", background=c["app_bg"], foreground=c["title_fg"], font=("Segoe UI Semibold", 15))
        self.style.configure("Sub.TLabel", background=c["app_bg"], foreground=c["sub_fg"], font=("Segoe UI", 9))
        self.style.configure("Status.TLabel", background=c["card_bg"], foreground=c["status_fg"], font=("Segoe UI", 9))
        self.style.configure("TEntry", fieldbackground=c["entry_bg"], foreground=c["entry_fg"])
        self.style.configure("Treeview", background=c["tree_bg"], foreground=c["tree_fg"], fieldbackground=c["tree_bg"])
        self.style.configure(
            "Treeview.Heading",
            background=c["heading_bg"],
            foreground=c["heading_fg"],
            relief="flat",
            borderwidth=0,
        )
        self.style.configure(
            "Primary.TButton",
            background=c["btn_primary_bg"],
            foreground=c["btn_primary_fg"],
            borderwidth=0,
            focusthickness=0,
            padding=(10, 7),
        )
        self.style.map(
            "Primary.TButton",
            background=[("active", c["btn_primary_bg"]), ("pressed", c["btn_primary_bg"])],
            foreground=[("active", c["btn_primary_fg"]), ("pressed", c["btn_primary_fg"])],
        )
        self.style.configure(
            "Secondary.TButton",
            background=c["btn_secondary_bg"],
            foreground=c["btn_secondary_fg"],
            borderwidth=0,
            focusthickness=0,
            padding=(10, 7),
        )
        self.style.map(
            "Secondary.TButton",
            background=[("active", c["btn_secondary_bg"]), ("pressed", c["btn_secondary_bg"])],
            foreground=[("active", c["btn_secondary_fg"]), ("pressed", c["btn_secondary_fg"])],
        )
        self.table.tag_configure("even", background=c["row_even"])
        self.table.tag_configure("odd", background=c["row_odd"])
        self.table.tag_configure("link_hover", foreground=c["link"])
        self.settings_btn.configure(
            bg=c["app_bg"],
            activebackground=c["app_bg"],
            fg=c["sub_fg"],
            activeforeground=c["title_fg"],
        )
        self._apply_titlebar_theme()

    def _apply_preferences(self) -> None:
        rowheight = 26 if self.compact_rows else 30
        self.style.configure("Treeview", rowheight=rowheight, font=("Segoe UI", 9))

    def _apply_titlebar_theme(self) -> None:
        try:
            if self.theme_mode == "dark":
                pywinstyles.change_header_color(self.root, color="#1e1f22")
                pywinstyles.change_title_color(self.root, color="#f2f3f5")
            else:
                pywinstyles.change_header_color(self.root, color="#eef2f7")
                pywinstyles.change_title_color(self.root, color="#0f172a")
        except Exception:
            # Keep app functional if titlebar styling is unsupported.
            pass

    def _open_settings(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("PolyHelper Settings")
        win.iconphoto(True, self.app_icon)
        if os.path.exists("polyhelper.ico"):
            try:
                win.iconbitmap("polyhelper.ico")
            except Exception:
                pass
        win.geometry("420x320")
        win.resizable(False, False)
        win.configure(bg=self.colors["app_bg"])
        try:
            if self.theme_mode == "dark":
                pywinstyles.change_header_color(win, color="#1e1f22")
                pywinstyles.change_title_color(win, color="#f2f3f5")
            else:
                pywinstyles.change_header_color(win, color="#eef2f7")
                pywinstyles.change_title_color(win, color="#0f172a")
        except Exception:
            pass
        style = ttk.Style(win)
        style.configure("SettingsCard.TFrame", background=self.colors["card_bg"])
        style.configure("SettingsTitle.TLabel", background=self.colors["app_bg"], foreground=self.colors["title_fg"], font=("Segoe UI Semibold", 14))
        style.configure("SettingsSub.TLabel", background=self.colors["app_bg"], foreground=self.colors["sub_fg"], font=("Segoe UI", 9))

        ttk.Label(win, text="Settings", style="SettingsTitle.TLabel").pack(anchor="w", padx=16, pady=(12, 2))
        ttk.Label(win, text="Appearance and behavior", style="SettingsSub.TLabel").pack(anchor="w", padx=16, pady=(0, 10))

        card = ttk.Frame(win, style="SettingsCard.TFrame", padding=12)
        card.pack(fill="both", expand=True, padx=16, pady=(0, 10))

        dark_mode_var = tk.BooleanVar(value=self.theme_mode == "dark")
        compact_rows_var = tk.BooleanVar(value=self.compact_rows)
        single_click_var = tk.BooleanVar(value=self.open_link_single_click)
        detailed_status_var = tk.BooleanVar(value=self.show_detailed_status)

        self._build_toggle(card, "Dark mode", dark_mode_var)
        self._build_toggle(card, "Compact table rows", compact_rows_var)
        self._build_toggle(card, "Open links on single click", single_click_var)
        self._build_toggle(card, "Show detailed loading status", detailed_status_var)

        def apply_and_close() -> None:
            self.theme_mode = "dark" if dark_mode_var.get() else "light"
            self.compact_rows = bool(compact_rows_var.get())
            self.open_link_single_click = bool(single_click_var.get())
            self.show_detailed_status = bool(detailed_status_var.get())
            self.colors = self._get_theme_colors(self.theme_mode)
            self._apply_theme()
            self._apply_preferences()
            self._save_settings()
            win.destroy()

        button_row = ttk.Frame(win, style="App.TFrame")
        button_row.pack(fill="x", padx=16, pady=(0, 12))
        ttk.Button(button_row, text="Cancel", style="Secondary.TButton", command=win.destroy).pack(side="right")
        ttk.Button(button_row, text="Apply", style="Primary.TButton", command=apply_and_close).pack(side="right", padx=(0, 8))

    def _build_toggle(self, parent: ttk.Frame, text: str, var: tk.BooleanVar) -> None:
        row = ttk.Frame(parent, style="SettingsCard.TFrame")
        row.pack(fill="x", pady=4)
        ttk.Label(row, text=text, style="Status.TLabel").pack(side="left")
        toggle = tk.Checkbutton(
            row,
            variable=var,
            onvalue=True,
            offvalue=False,
            indicatoron=False,
            width=6,
            text="OFF",
            relief="flat",
            bd=0,
            padx=8,
            pady=2,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
        )

        def sync_toggle(*_args: Any) -> None:
            is_on = bool(var.get())
            bg = self.colors["toggle_on_bg"] if is_on else self.colors["toggle_off_bg"]
            fg = self.colors["toggle_on_fg"] if is_on else self.colors["toggle_off_fg"]
            toggle.configure(
                text="ON" if is_on else "OFF",
                bg=bg,
                fg=fg,
                activebackground=bg,
                activeforeground=fg,
                selectcolor=bg,
            )

        var.trace_add("write", sync_toggle)
        sync_toggle()
        toggle.pack(side="right")

    def _create_app_icon(self) -> tk.PhotoImage:
        # Simple 16x16 icon: dark tile with a purple "P".
        img = tk.PhotoImage(width=16, height=16)
        bg = "#25262b"
        fg = "#9b87f5"
        border = "#4b5563"
        img.put(bg, to=(0, 0, 16, 16))
        img.put(border, to=(0, 0, 16, 1))
        img.put(border, to=(0, 15, 16, 16))
        img.put(border, to=(0, 0, 1, 16))
        img.put(border, to=(15, 0, 16, 16))
        # Vertical bar of P
        img.put(fg, to=(4, 3, 6, 13))
        # Top and mid bars
        img.put(fg, to=(6, 3, 11, 5))
        img.put(fg, to=(6, 7, 11, 9))
        # Right stem
        img.put(fg, to=(10, 5, 12, 7))
        return img

    def _load_settings(self) -> Dict[str, Any]:
        try:
            with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_settings(self) -> None:
        payload = {
            "theme_mode": self.theme_mode,
            "compact_rows": self.compact_rows,
            "open_link_single_click": self.open_link_single_click,
            "show_detailed_status": self.show_detailed_status,
        }
        try:
            with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
        except Exception:
            pass


def main() -> None:
    root = tk.Tk()
    ArbitratorApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
