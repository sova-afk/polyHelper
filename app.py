import ast
import json
import math
import os
import re
import threading
import tkinter as tk
import webbrowser
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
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


def ai_recommendation_from_options(options: List[Dict[str, Any]], forecast_max_c: float, country: str) -> Dict[str, Any]:
    best = None
    ladder_lines: List[str] = []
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
            "market_slug": option.get("market_slug"),
        }
        ladder_lines.append(
            f"{format_temp_for_country(float(threshold_c), country)} {direction} | "
            f"market YES {float(market_yes)*100:.0f}% | fair YES {fair_yes*100:.0f}% | edge {(edge_yes*100):+.1f}pp"
        )
        if best is None or candidate["abs_weighted_edge"] > best["abs_weighted_edge"]:
            best = candidate

    if best is None:
        return {
            "bet_label": "Bet -",
            "ai_text": "Insufficient market odds data",
            "side": None,
            "market_slug": None,
            "entry_side_price": None,
            "edge_pp": 0.0,
            "confidence": 0.0,
            "ladder_text": "No ladder data",
        }

    side = "YES" if best["weighted_edge"] >= 0 else "NO"
    chance = best["fair_yes"] if side == "YES" else (1.0 - best["fair_yes"])
    market_side_prob = best["market_yes"] if side == "YES" else (1.0 - best["market_yes"])
    bet_temp = f"Bet {format_temp_for_country(best['threshold_c'], country)}"
    explain = f"{side} {chance*100:.0f}% weather vs {market_side_prob*100:.0f}% market"
    return {
        "bet_label": bet_temp,
        "ai_text": explain,
        "side": side,
        "market_slug": best.get("market_slug"),
        "entry_side_price": market_side_prob,
        "edge_pp": best["weighted_edge"] * 100.0,
        "confidence": chance * 100.0,
        "ladder_text": "\n".join(ladder_lines[:12]),
    }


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
                "market_slug": market.get("slug"),
            }
        )
        entry["volume"] += market_volume(market)

    for entry in grouped.values():
        thresholds = sorted({round(float(t), 1) for t in entry["thresholds_c"]})
        forecast_c = float(entry["forecast_c"])
        if not thresholds:
            continue
        rec = ai_recommendation_from_options(entry["options"], forecast_c, entry["country"])

        rows.append(
            {
                "Country": entry["country"],
                "Location": entry["location"],
                "Date": entry["date"],
                "Bet": rec["bet_label"],
                "AI Recommendation": rec["ai_text"],
                "Forecast Max": format_temp_for_country(forecast_c, entry["country"]),
                "Vol": f"{entry['volume']:.0f}",
                "Link": "View here",
                "Polymarket URL": entry["url"],
                "_selected_market_slug": rec.get("market_slug"),
                "_selected_side": rec.get("side"),
                "_selected_entry_side_price": rec.get("entry_side_price"),
                "_edge_pp": rec.get("edge_pp", 0.0),
                "_confidence": rec.get("confidence", 0.0),
                "_volume_num": float(entry["volume"]),
                "_country": entry["country"],
                "_explain": (
                    f"Forecast max: {format_temp_for_country(forecast_c, entry['country'])}\n"
                    f"Selected: {rec['bet_label']} | {rec['ai_text']}\n"
                    f"Edge: {rec.get('edge_pp', 0.0):+.2f}pp | Confidence: {rec.get('confidence', 0.0):.1f}%\n\n"
                    f"Market ladder:\n{rec.get('ladder_text', '-')}"
                ),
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
        self._loaded_settings = settings
        self.theme_mode = settings.get("theme_mode", "light")
        if self.theme_mode not in ("light", "dark"):
            self.theme_mode = "light"
        self.compact_rows = bool(settings.get("compact_rows", False))
        self.open_link_single_click = bool(settings.get("open_link_single_click", False))
        self.show_detailed_status = bool(settings.get("show_detailed_status", True))
        self.auto_refresh_enabled = bool(settings.get("auto_refresh_enabled", False))
        self.auto_refresh_minutes = int(settings.get("auto_refresh_minutes", 5))
        self.min_volume_filter = float(settings.get("min_volume_filter", 0.0))
        self.min_edge_filter = float(settings.get("min_edge_filter", 0.0))
        self.only_strong_signals = bool(settings.get("only_strong_signals", False))
        self.country_filter = str(settings.get("country_filter", "All"))
        self.sort_by = str(settings.get("sort_by", "Edge"))
        self.max_daily_loss = float(settings.get("max_daily_loss", 50.0))
        self.max_open_per_location = int(settings.get("max_open_per_location", 1))
        self.skip_low_liquidity = bool(settings.get("skip_low_liquidity", True))
        self.min_liquidity_for_order = float(settings.get("min_liquidity_for_order", 1000.0))
        self.colors = self._get_theme_colors(self.theme_mode)
        self.root.configure(bg=self.colors["app_bg"])
        self.api_last_ok: Optional[datetime] = None
        self.weather_last_ok: Optional[datetime] = None
        self.auto_refresh_job: Optional[str] = None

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

        notebook = ttk.Notebook(shell)
        notebook.pack(fill="both", expand=True)
        recommendations_tab = ttk.Frame(notebook, style="App.TFrame")
        paper_tab = ttk.Frame(notebook, style="App.TFrame")
        notebook.add(recommendations_tab, text="Recommendations")
        notebook.add(paper_tab, text="Paper Trading")

        control_card = ttk.Frame(recommendations_tab, style="Card.TFrame", padding=12)
        control_card.pack(fill="x")

        self.date_var = tk.StringVar(value=datetime.now(UTC).date().isoformat())
        self.date_placeholder = "YYYY-MM-DD"
        ttk.Label(control_card, text="Date", style="Sub.TLabel").pack(side="left")
        self.date_entry = ttk.Entry(control_card, textvariable=self.date_var, width=14)
        self.date_entry.pack(side="left", padx=(8, 8))
        ttk.Label(control_card, text="Min Vol", style="Sub.TLabel").pack(side="left", padx=(8, 4))
        self.min_vol_var = tk.StringVar(value=str(self.min_volume_filter))
        ttk.Entry(control_card, textvariable=self.min_vol_var, width=8).pack(side="left", padx=(0, 8))
        ttk.Label(control_card, text="Min Edge", style="Sub.TLabel").pack(side="left", padx=(0, 4))
        self.min_edge_var = tk.StringVar(value=str(self.min_edge_filter))
        ttk.Entry(control_card, textvariable=self.min_edge_var, width=7).pack(side="left", padx=(0, 8))
        self.strong_only_var = tk.BooleanVar(value=self.only_strong_signals)
        ttk.Checkbutton(control_card, text="Strong only", variable=self.strong_only_var).pack(side="left", padx=(0, 8))
        ttk.Label(control_card, text="Sort", style="Sub.TLabel").pack(side="left", padx=(0, 4))
        self.sort_by_var = tk.StringVar(value=self.sort_by)
        ttk.Combobox(control_card, textvariable=self.sort_by_var, values=["Edge", "Volume", "Location"], state="readonly", width=9).pack(side="left")
        ttk.Label(control_card, text="Country", style="Sub.TLabel").pack(side="left", padx=(8, 4))
        self.country_filter_var = tk.StringVar(value=self.country_filter)
        self.country_filter_combo = ttk.Combobox(control_card, textvariable=self.country_filter_var, values=["All"], state="readonly", width=12)
        self.country_filter_combo.pack(side="left")

        self.status_var = tk.StringVar(value="Ready")
        self.status_label = ttk.Label(control_card, textvariable=self.status_var, style="Status.TLabel")
        self.status_label.pack(side="left", padx=(16, 0))
        self.date_entry.bind("<Return>", lambda _event: self.refresh_data())
        self.date_entry.bind("<FocusIn>", self._on_date_focus_in)
        self.date_entry.bind("<FocusOut>", self._on_date_focus_out)
        self.root.bind("<Return>", lambda _event: self.refresh_data())

        self.progress = ttk.Progressbar(recommendations_tab, mode="determinate", maximum=100, value=0)
        self.progress.pack(fill="x", pady=(8, 10))
        self.progress.stop()
        self.progress.pack_forget()

        table_card = ttk.Frame(recommendations_tab, style="Card.TFrame", padding=10)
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
        self.displayed_rows: List[Dict[str, Any]] = []

        self.table.configure(yscrollcommand=lambda *_: None)
        self.table.pack(side="left", fill="both", expand=True)

        # Keep scrolling behavior without showing a visible scrollbar.
        self.table.bind("<MouseWheel>", self._on_mousewheel)
        self.table.bind("<<TreeviewSelect>>", self._on_recommendation_select)

        explain_card = ttk.Frame(recommendations_tab, style="Card.TFrame", padding=8)
        explain_card.pack(fill="x", pady=(8, 0))
        ttk.Label(explain_card, text="Explainability", style="Sub.TLabel").pack(anchor="w")
        self.explain_text = tk.Text(explain_card, height=7, wrap="word")
        self.explain_text.pack(fill="x")
        self.explain_text.insert("1.0", "Select a recommendation row to see why it was chosen.")
        self.explain_text.configure(state="disabled")

        backtest_tab = ttk.Frame(notebook, style="App.TFrame")
        notebook.add(backtest_tab, text="Backtesting")
        self._build_paper_trading_tab(paper_tab)
        self._build_backtesting_tab(backtest_tab)
        self._apply_theme()
        self._apply_preferences()
        self.status_var.set("Type a date and press Enter. Double-click 'View here' to open Polymarket.")
        self._schedule_auto_refresh()

    def refresh_data(self) -> None:
        if self.date_var.get().strip() == self.date_placeholder:
            self.status_var.set("Enter a date in YYYY-MM-DD format.")
            return
        try:
            chosen_date = datetime.strptime(self.date_var.get().strip(), "%Y-%m-%d").date()
            self.min_volume_filter = float(self.min_vol_var.get().strip() or "0")
            self.min_edge_filter = float(self.min_edge_var.get().strip() or "0")
            self.only_strong_signals = bool(self.strong_only_var.get())
            self.sort_by = self.sort_by_var.get() or "Edge"
            self.country_filter = self.country_filter_var.get() or "All"
        except ValueError:
            self.status_var.set("Invalid date format. Use YYYY-MM-DD.")
            return

        self._set_progress(0, f"Loading markets and weather data for {chosen_date.isoformat()}... (0%)")
        self.progress.pack(fill="x", padx=12, pady=(0, 8))
        threading.Thread(target=self._load_data_worker, args=(chosen_date,), daemon=True).start()

    def _load_data_worker(self, chosen_date: date) -> None:
        progress_pct = 5

        def progress(msg: str) -> None:
            nonlocal progress_pct
            progress_pct = min(85, progress_pct + 1)
            if self.show_detailed_status:
                self.root.after(0, self._set_progress, progress_pct, f"{msg} ({progress_pct}%)")

        try:
            self.root.after(0, self._set_progress, 10, "Fetching temperature markets... (10%)")
            markets = fetch_temperature_markets_for_date(chosen_date, top_events=None, progress=progress)
            self.root.after(0, self._set_progress, 60, "Building recommendations... (60%)")
            rows = build_rows(markets, progress=progress)
            self.api_last_ok = datetime.now(UTC)
            self.weather_last_ok = datetime.now(UTC)
            self.last_loaded_markets = markets
            self.last_loaded_rows = rows
            self.root.after(0, self._set_progress, 95, "Finalizing results... (95%)")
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
            rows = self._apply_recommendation_filters(rows)
            self.displayed_rows = rows
            for idx, row in enumerate(rows):
                tag = "even" if idx % 2 == 0 else "odd"
                item_id = self.table.insert("", "end", values=tuple(row[col] for col in self.table["columns"]), tags=(tag,))
                self._row_urls[item_id] = row.get("Polymarket URL", "")
                self._row_base_tags[item_id] = (tag,)
            self.status_var.set(f"Loaded {len(rows)} place/day recommendations. {self._data_quality_text()}")
            countries = sorted({str(r.get("_country", "")) for r in self.last_loaded_rows if r.get("_country")})
            self.country_filter_combo.configure(values=["All"] + countries)

        self._set_progress(100, self.status_var.get() + " (100%)")
        self.progress.pack_forget()

    def _apply_recommendation_filters(self, rows: List[Dict[str, str]]) -> List[Dict[str, str]]:
        out = []
        for r in rows:
            vol = float(r.get("_volume_num", 0.0))
            edge = abs(float(r.get("_edge_pp", 0.0)))
            conf = float(r.get("_confidence", 0.0))
            if vol < self.min_volume_filter:
                continue
            if edge < self.min_edge_filter:
                continue
            if self.only_strong_signals and conf < 60:
                continue
            if self.country_filter != "All" and str(r.get("_country", "")) != self.country_filter:
                continue
            out.append(r)
        if self.sort_by == "Volume":
            out.sort(key=lambda x: float(x.get("_volume_num", 0.0)), reverse=True)
        elif self.sort_by == "Location":
            out.sort(key=lambda x: (str(x.get("Location", "")), str(x.get("Date", ""))))
        else:
            out.sort(key=lambda x: abs(float(x.get("_edge_pp", 0.0))), reverse=True)
        return out

    def _data_quality_text(self) -> str:
        now = datetime.now(UTC)
        if not self.api_last_ok or not self.weather_last_ok:
            return "API status: unknown."
        api_age = int((now - self.api_last_ok).total_seconds())
        wx_age = int((now - self.weather_last_ok).total_seconds())
        api_flag = "STALE" if api_age > 600 else "OK"
        wx_flag = "STALE" if wx_age > 600 else "OK"
        return f"API {api_flag} ({api_age}s), Weather {wx_flag} ({wx_age}s)."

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

    def _build_paper_trading_tab(self, paper_tab: ttk.Frame) -> None:
        loaded_orders = self._loaded_settings.get("paper_orders", []) if isinstance(self._loaded_settings, dict) else []
        self.paper_orders: List[Dict[str, Any]] = loaded_orders if isinstance(loaded_orders, list) else []
        self.last_loaded_rows: List[Dict[str, str]] = []
        self.last_loaded_markets: List[Dict[str, Any]] = []

        actions = ttk.Frame(paper_tab, style="Card.TFrame", padding=10)
        actions.pack(fill="x", pady=(0, 8))
        self.paper_stake_var = tk.StringVar(value=str(self._loaded_settings.get("paper_default_stake", 10)))
        ttk.Label(actions, text="Stake $", style="Status.TLabel").pack(side="left")
        self.paper_stake_entry = ttk.Entry(actions, textvariable=self.paper_stake_var, width=8)
        self.paper_stake_entry.pack(side="left", padx=(6, 8))
        ttk.Button(actions, text="Create Simulated Orders", command=self._create_simulated_orders).pack(side="left")
        ttk.Button(actions, text="Refresh PnL", command=self._refresh_paper_pnl).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="Close Selected", command=self._close_selected_paper_order).pack(side="left", padx=(8, 0))
        ttk.Label(actions, text="Partial %", style="Status.TLabel").pack(side="left", padx=(8, 4))
        self.partial_close_var = tk.StringVar(value="50")
        ttk.Entry(actions, textvariable=self.partial_close_var, width=5).pack(side="left")
        ttk.Button(actions, text="Partial Close", command=self._partial_close_selected_order).pack(side="left", padx=(6, 0))
        ttk.Button(actions, text="Delete Selected", command=self._delete_selected_paper_order).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="Close Winners", command=self._close_winning_orders).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="Close Losers", command=self._close_losing_orders).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="Clear Orders", command=self._clear_paper_orders).pack(side="left", padx=(8, 0))

        self.paper_status_var = tk.StringVar(value="No paper trades yet.")
        ttk.Label(actions, textvariable=self.paper_status_var, style="Status.TLabel").pack(side="left", padx=(14, 0))

        summary = ttk.Frame(paper_tab, style="Card.TFrame", padding=10)
        summary.pack(fill="x", pady=(0, 8))
        self.paper_summary_var = tk.StringVar(value="Orders: 0 | Stake: $0.00 | Value: $0.00 | Unrealized PnL: $0.00 | Realized PnL: $0.00")
        ttk.Label(summary, textvariable=self.paper_summary_var, style="Status.TLabel").pack(anchor="w")
        self.paper_breakdown_var = tk.StringVar(value="Best: - | Worst: - | Top country: -")
        ttk.Label(summary, textvariable=self.paper_breakdown_var, style="Status.TLabel").pack(anchor="w", pady=(4, 0))

        paper_table_card = ttk.Frame(paper_tab, style="Card.TFrame", padding=10)
        paper_table_card.pack(fill="both", expand=True)
        cols = ("Location", "Date", "Bet", "Side", "Status", "Entry", "Current", "Stake", "PnL", "Link")
        self.paper_table = ttk.Treeview(paper_table_card, columns=cols, show="headings", selectmode="browse")
        for col in cols:
            self.paper_table.heading(col, text=col)
            if col == "Location":
                w = 260
            elif col in ("Bet",):
                w = 170
            elif col in ("Entry", "Current", "Stake", "PnL", "Date", "Side", "Status"):
                w = 90
            elif col == "Link":
                w = 90
            else:
                w = 100
            self.paper_table.column(col, width=w, anchor="center" if col in ("Side", "Status", "Entry", "Current", "Stake", "PnL", "Link") else "w")
        self.paper_table.tag_configure("p_even", background="#ffffff")
        self.paper_table.tag_configure("p_odd", background="#f7faff")
        self.paper_table.tag_configure("p_link_hover", foreground="#5a4fcf")
        self.paper_table.bind("<Double-1>", self._open_selected_paper_link)
        self.paper_table.bind("<Motion>", self._on_paper_table_motion)
        self.paper_table.bind("<Leave>", self._on_paper_table_leave)
        self.paper_table.bind("<MouseWheel>", self._on_paper_mousewheel)
        self.paper_table.bind("<<TreeviewSelect>>", self._on_paper_select)
        self.paper_table.pack(fill="both", expand=True)
        self.paper_row_urls: Dict[str, str] = {}
        self._paper_hover_item_id: Optional[str] = None
        self.paper_visible_indices: List[int] = []
        self.paper_open_only_var = tk.BooleanVar(value=False)
        self.paper_notes_var = tk.StringVar(value="")
        self.paper_tags_var = tk.StringVar(value="")

        notes_card = ttk.Frame(paper_tab, style="Card.TFrame", padding=10)
        notes_card.pack(fill="x", pady=(8, 0))
        ttk.Checkbutton(notes_card, text="Show open positions only", variable=self.paper_open_only_var, command=self._render_paper_orders).pack(side="left")
        ttk.Label(notes_card, text="Notes", style="Status.TLabel").pack(side="left", padx=(10, 4))
        ttk.Entry(notes_card, textvariable=self.paper_notes_var, width=24).pack(side="left")
        ttk.Label(notes_card, text="Tags", style="Status.TLabel").pack(side="left", padx=(10, 4))
        ttk.Entry(notes_card, textvariable=self.paper_tags_var, width=18).pack(side="left")
        ttk.Button(notes_card, text="Save Meta", command=self._save_selected_meta).pack(side="left", padx=(8, 0))
        self._render_paper_orders()
        if self.paper_orders:
            self.paper_status_var.set(f"Loaded {len(self.paper_orders)} saved paper orders.")

    def _create_simulated_orders(self) -> None:
        if not self.last_loaded_rows:
            self.paper_status_var.set("Load recommendations first.")
            return
        try:
            stake = float(self.paper_stake_var.get().strip())
        except ValueError:
            self.paper_status_var.set("Stake must be a number.")
            return
        if stake <= 0:
            self.paper_status_var.set("Stake must be > 0.")
            return
        realized = sum(float(o.get("realized_pnl", 0.0)) for o in self.paper_orders)
        if realized <= -abs(self.max_daily_loss):
            self.paper_status_var.set("Max daily loss reached. New orders blocked by risk control.")
            return
        existing_keys = {(o["location"], o["date"]) for o in self.paper_orders}
        created = 0
        open_per_location: Dict[str, int] = {}
        for o in self.paper_orders:
            if o.get("status") != "CLOSED":
                open_per_location[o.get("location", "")] = open_per_location.get(o.get("location", ""), 0) + 1
        for row in self.last_loaded_rows:
            side = row.get("_selected_side")
            entry_price = row.get("_selected_entry_side_price")
            market_slug = row.get("_selected_market_slug")
            if side not in ("YES", "NO") or not isinstance(entry_price, (float, int)) or not market_slug:
                continue
            key = (row.get("Location", ""), row.get("Date", ""))
            if key in existing_keys:
                continue
            if self.skip_low_liquidity and float(row.get("_volume_num", 0.0)) < self.min_liquidity_for_order:
                continue
            loc = row.get("Location", "")
            if open_per_location.get(loc, 0) >= self.max_open_per_location:
                continue
            entry_price_f = float(entry_price)
            if entry_price_f <= 0:
                continue
            shares = stake / entry_price_f
            self.paper_orders.append(
                {
                    "location": row.get("Location", "-"),
                    "date": row.get("Date", "-"),
                    "bet": row.get("Bet", "-"),
                    "side": side,
                    "entry": entry_price_f,
                    "current": entry_price_f,
                    "stake": stake,
                    "shares": shares,
                    "pnl": 0.0,
                    "realized_pnl": 0.0,
                    "status": "OPEN",
                    "market_slug": market_slug,
                    "url": row.get("Polymarket URL", "-"),
                }
            )
            created += 1
            open_per_location[loc] = open_per_location.get(loc, 0) + 1
        self._render_paper_orders()
        self.paper_status_var.set(f"Created {created} simulated orders.")
        self._save_settings()

    def _refresh_paper_pnl(self) -> None:
        if not self.paper_orders:
            self.paper_status_var.set("No paper orders to refresh.")
            return
        slug_to_yes: Dict[str, float] = {}
        for market in self.last_loaded_markets:
            slug = market.get("slug")
            yp = extract_yes_probability(market)
            if slug and yp is not None:
                slug_to_yes[slug] = yp
        updated = 0
        for o in self.paper_orders:
            if o.get("status") == "CLOSED":
                continue
            yp = slug_to_yes.get(o["market_slug"])
            if yp is None:
                continue
            side_price = yp if o["side"] == "YES" else (1.0 - yp)
            o["current"] = side_price
            o["pnl"] = (o["shares"] * side_price) - o["stake"]
            updated += 1
        self._render_paper_orders()
        total_pnl = sum(float(o["pnl"]) for o in self.paper_orders if o.get("status") == "OPEN")
        self.paper_status_var.set(f"Updated {updated} orders. Total PnL: ${total_pnl:+.2f}")
        self._save_settings()

    def _clear_paper_orders(self) -> None:
        self.paper_orders = []
        self._render_paper_orders()
        self.paper_status_var.set("Paper orders cleared.")
        self._save_settings()

    def _close_selected_paper_order(self) -> None:
        selected = self.paper_table.selection()
        if not selected:
            self.paper_status_var.set("Select a paper order first.")
            return
        idx = self._selected_paper_order_index(selected[0])
        if idx < 0 or idx >= len(self.paper_orders):
            return
        order = self.paper_orders[idx]
        if order.get("status") == "CLOSED":
            self.paper_status_var.set("Order is already closed.")
            return
        order["status"] = "CLOSED"
        order["realized_pnl"] = float(order.get("pnl", 0.0))
        self._render_paper_orders()
        self.paper_status_var.set(f"Closed order. Realized: ${order['realized_pnl']:+.2f}")
        self._save_settings()

    def _delete_selected_paper_order(self) -> None:
        selected = self.paper_table.selection()
        if not selected:
            self.paper_status_var.set("Select a paper order first.")
            return
        idx = self._selected_paper_order_index(selected[0])
        if idx < 0 or idx >= len(self.paper_orders):
            return
        self.paper_orders.pop(idx)
        self._render_paper_orders()
        self.paper_status_var.set("Deleted selected order.")
        self._save_settings()

    def _partial_close_selected_order(self) -> None:
        selected = self.paper_table.selection()
        if not selected:
            self.paper_status_var.set("Select a paper order first.")
            return
        idx = self._selected_paper_order_index(selected[0])
        if idx < 0 or idx >= len(self.paper_orders):
            return
        order = self.paper_orders[idx]
        if order.get("status") == "CLOSED":
            self.paper_status_var.set("Order is already closed.")
            return
        try:
            pct = float(self.partial_close_var.get().strip())
        except ValueError:
            self.paper_status_var.set("Partial % must be a number.")
            return
        if pct <= 0 or pct > 100:
            self.paper_status_var.set("Partial % must be in (0, 100].")
            return
        frac = pct / 100.0
        close_shares = float(order.get("shares", 0.0)) * frac
        if close_shares <= 0:
            return
        current = float(order.get("current", order.get("entry", 0.0)))
        entry = float(order.get("entry", 0.0))
        close_value = close_shares * current
        close_cost = close_shares * entry
        realized_delta = close_value - close_cost
        order["shares"] = max(0.0, float(order.get("shares", 0.0)) - close_shares)
        order["stake"] = max(0.0, float(order.get("stake", 0.0)) - close_cost)
        order["realized_pnl"] = float(order.get("realized_pnl", 0.0)) + realized_delta
        if order["shares"] <= 1e-8:
            order["status"] = "CLOSED"
            order["shares"] = 0.0
            order["stake"] = 0.0
            order["pnl"] = 0.0
        else:
            order["pnl"] = (order["shares"] * current) - order["stake"]
        self._render_paper_orders()
        self.paper_status_var.set(f"Partially closed {pct:.0f}% | Realized ${realized_delta:+.2f}")
        self._save_settings()

    def _close_winning_orders(self) -> None:
        closed = 0
        for order in self.paper_orders:
            if order.get("status") == "OPEN" and float(order.get("pnl", 0.0)) > 0:
                order["status"] = "CLOSED"
                order["realized_pnl"] = float(order.get("pnl", 0.0))
                closed += 1
        self._render_paper_orders()
        self.paper_status_var.set(f"Closed {closed} winning orders.")
        self._save_settings()

    def _close_losing_orders(self) -> None:
        closed = 0
        for order in self.paper_orders:
            if order.get("status") == "OPEN" and float(order.get("pnl", 0.0)) < 0:
                order["status"] = "CLOSED"
                order["realized_pnl"] = float(order.get("pnl", 0.0))
                closed += 1
        self._render_paper_orders()
        self.paper_status_var.set(f"Closed {closed} losing orders.")
        self._save_settings()

    def _render_paper_orders(self) -> None:
        for item in self.paper_table.get_children():
            self.paper_table.delete(item)
        self.paper_row_urls.clear()
        self.paper_visible_indices = []
        for idx, o in enumerate(self.paper_orders):
            if self.paper_open_only_var.get() and o.get("status") == "CLOSED":
                continue
            tag = "p_even" if idx % 2 == 0 else "p_odd"
            values = (
                o["location"],
                o["date"],
                o["bet"],
                o["side"],
                o.get("status", "OPEN"),
                f"{o['entry']:.3f}",
                f"{o['current']:.3f}",
                f"${o['stake']:.2f}",
                f"${(o.get('realized_pnl') if o.get('status') == 'CLOSED' else o['pnl']):+.2f}",
                "View here",
            )
            item_id = self.paper_table.insert("", "end", values=values, tags=(tag,))
            self.paper_row_urls[item_id] = o["url"]
            self.paper_visible_indices.append(idx)
        self._update_paper_summary()

    def _selected_paper_order_index(self, item_id: str) -> int:
        visible_idx = self.paper_table.index(item_id)
        if visible_idx < 0 or visible_idx >= len(self.paper_visible_indices):
            return -1
        return self.paper_visible_indices[visible_idx]

    def _on_paper_select(self, _event: tk.Event) -> None:
        selected = self.paper_table.selection()
        if not selected:
            return
        idx = self._selected_paper_order_index(selected[0])
        if idx < 0 or idx >= len(self.paper_orders):
            return
        order = self.paper_orders[idx]
        self.paper_notes_var.set(str(order.get("notes", "")))
        self.paper_tags_var.set(str(order.get("tags", "")))

    def _save_selected_meta(self) -> None:
        selected = self.paper_table.selection()
        if not selected:
            self.paper_status_var.set("Select a paper order first.")
            return
        idx = self._selected_paper_order_index(selected[0])
        if idx < 0 or idx >= len(self.paper_orders):
            return
        self.paper_orders[idx]["notes"] = self.paper_notes_var.get().strip()
        self.paper_orders[idx]["tags"] = self.paper_tags_var.get().strip()
        self.paper_status_var.set("Saved notes/tags for selected order.")
        self._save_settings()

    def _update_paper_summary(self) -> None:
        if not self.paper_orders:
            self.paper_summary_var.set("Orders: 0 | Stake: $0.00 | Value: $0.00 | Unrealized PnL: $0.00 | Realized PnL: $0.00")
            self.paper_breakdown_var.set("Best: - | Worst: - | Top country: -")
            return
        total_stake = sum(float(o.get("stake", 0.0)) for o in self.paper_orders)
        open_orders = [o for o in self.paper_orders if o.get("status") != "CLOSED"]
        total_value = sum(float(o.get("shares", 0.0)) * float(o.get("current", 0.0)) for o in open_orders)
        unrealized = sum(float(o.get("pnl", 0.0)) for o in open_orders)
        realized = sum(float(o.get("realized_pnl", 0.0)) for o in self.paper_orders if o.get("status") == "CLOSED")
        self.paper_summary_var.set(
            f"Orders: {len(self.paper_orders)} ({len(open_orders)} open) | Stake: ${total_stake:.2f} | "
            f"Value: ${total_value:.2f} | Unrealized PnL: ${unrealized:+.2f} | Realized PnL: ${realized:+.2f}"
        )
        best = max(self.paper_orders, key=lambda x: float(x.get("realized_pnl", x.get("pnl", 0.0))), default=None)
        worst = min(self.paper_orders, key=lambda x: float(x.get("realized_pnl", x.get("pnl", 0.0))), default=None)
        country_totals: Dict[str, float] = {}
        for o in self.paper_orders:
            loc = str(o.get("location", ""))
            country = loc.split(",")[-1].strip() if "," in loc else "Unknown"
            country_totals[country] = country_totals.get(country, 0.0) + float(o.get("realized_pnl", o.get("pnl", 0.0)))
        top_country = max(country_totals.items(), key=lambda kv: kv[1])[0] if country_totals else "-"
        best_txt = f"{best.get('location','-')} {float(best.get('realized_pnl', best.get('pnl',0.0))):+.2f}" if best else "-"
        worst_txt = f"{worst.get('location','-')} {float(worst.get('realized_pnl', worst.get('pnl',0.0))):+.2f}" if worst else "-"
        self.paper_breakdown_var.set(f"Best: {best_txt} | Worst: {worst_txt} | Top country: {top_country}")

    def _open_selected_paper_link(self, event: tk.Event) -> None:
        selected = self.paper_table.selection()
        if not selected:
            return
        try:
            link_index = self.paper_table["columns"].index("Link")
        except ValueError:
            return
        clicked_col = self.paper_table.identify_column(event.x)
        if clicked_col != f"#{link_index + 1}":
            return
        url = self.paper_row_urls.get(selected[0], "")
        if isinstance(url, str) and url.startswith("http"):
            webbrowser.open(url)

    def _on_paper_table_motion(self, event: tk.Event) -> None:
        try:
            link_index = self.paper_table["columns"].index("Link")
        except ValueError:
            return
        item_id = self.paper_table.identify_row(event.y)
        col = self.paper_table.identify_column(event.x)
        is_link_cell = bool(item_id) and col == f"#{link_index + 1}"
        if is_link_cell:
            self.paper_table.configure(cursor="hand2")
            if self._paper_hover_item_id != item_id:
                self._clear_paper_hover_state()
                current_tags = self.paper_table.item(item_id, "tags")
                self.paper_table.item(item_id, tags=tuple(current_tags) + ("p_link_hover",))
                self._paper_hover_item_id = item_id
        else:
            self.paper_table.configure(cursor="")
            self._clear_paper_hover_state()

    def _on_paper_table_leave(self, _event: tk.Event) -> None:
        self.paper_table.configure(cursor="")
        self._clear_paper_hover_state()

    def _clear_paper_hover_state(self) -> None:
        if self._paper_hover_item_id:
            tags = tuple(t for t in self.paper_table.item(self._paper_hover_item_id, "tags") if t != "p_link_hover")
            self.paper_table.item(self._paper_hover_item_id, tags=tags)
            self._paper_hover_item_id = None

    def _set_progress(self, percent: int, message: str) -> None:
        pct = max(0, min(100, int(percent)))
        self.progress.configure(value=pct)
        self.status_var.set(message)

    def _on_paper_mousewheel(self, event: tk.Event) -> None:
        delta = int(-event.delta / 120) if event.delta else 0
        if delta != 0:
            self.paper_table.yview_scroll(delta, "units")

    def _on_recommendation_select(self, _event: tk.Event) -> None:
        selected = self.table.selection()
        if not selected:
            return
        idx = self.table.index(selected[0])
        if idx < 0 or idx >= len(self.displayed_rows):
            return
        row = self.displayed_rows[idx]
        text = row.get("_explain", "No explanation available.")
        self.explain_text.configure(state="normal")
        self.explain_text.delete("1.0", "end")
        self.explain_text.insert("1.0", text)
        self.explain_text.configure(state="disabled")

    def _build_backtesting_tab(self, backtest_tab: ttk.Frame) -> None:
        controls = ttk.Frame(backtest_tab, style="Card.TFrame", padding=10)
        controls.pack(fill="x", pady=(0, 8))
        self.bt_start_var = tk.StringVar(value=(datetime.now(UTC).date() - timedelta(days=3)).isoformat())
        self.bt_end_var = tk.StringVar(value=datetime.now(UTC).date().isoformat())
        ttk.Label(controls, text="Start", style="Status.TLabel").pack(side="left")
        ttk.Entry(controls, textvariable=self.bt_start_var, width=12).pack(side="left", padx=(6, 8))
        ttk.Label(controls, text="End", style="Status.TLabel").pack(side="left")
        ttk.Entry(controls, textvariable=self.bt_end_var, width=12).pack(side="left", padx=(6, 8))
        ttk.Button(controls, text="Run Backtest", command=self._run_backtest).pack(side="left")
        self.bt_status_var = tk.StringVar(value="No backtest run yet.")
        ttk.Label(controls, textvariable=self.bt_status_var, style="Status.TLabel").pack(side="left", padx=(12, 0))
        self.bt_text = tk.Text(backtest_tab, height=16, wrap="word")
        self.bt_text.pack(fill="both", expand=True)
        self.bt_text.insert("1.0", "Backtest summary will appear here.")
        self.bt_text.configure(state="disabled")

    def _run_backtest(self) -> None:
        try:
            d0 = datetime.strptime(self.bt_start_var.get().strip(), "%Y-%m-%d").date()
            d1 = datetime.strptime(self.bt_end_var.get().strip(), "%Y-%m-%d").date()
        except ValueError:
            self.bt_status_var.set("Invalid date range.")
            return
        if d1 < d0:
            self.bt_status_var.set("End date must be >= start date.")
            return
        days = (d1 - d0).days + 1
        self.bt_status_var.set(f"Running backtest for {days} days...")
        self.root.after(10, lambda: self._run_backtest_worker(d0, d1))

    def _run_backtest_worker(self, d0: date, d1: date) -> None:
        equity = 1000.0
        peak = equity
        wins = 0
        trades = 0
        daily_equity: List[float] = [equity]
        day = d0
        lines: List[str] = []
        while day <= d1:
            markets = fetch_temperature_markets_for_date(day, top_events=None, progress=None)
            rows = build_rows(markets, progress=None)
            rows = self._apply_recommendation_filters(rows)
            day_pnl = 0.0
            for r in rows:
                side = r.get("_selected_side")
                price = r.get("_selected_entry_side_price")
                conf = float(r.get("_confidence", 50.0)) / 100.0
                if side not in ("YES", "NO") or not isinstance(price, (float, int)) or price <= 0:
                    continue
                stake = 10.0
                # Expected-value proxy outcome for backtest baseline.
                ev = (conf * (stake / float(price) - stake)) + ((1 - conf) * (-stake))
                day_pnl += ev
                trades += 1
                if ev > 0:
                    wins += 1
            equity += day_pnl
            peak = max(peak, equity)
            daily_equity.append(equity)
            lines.append(f"{day.isoformat()}: trades={trades}, day EV PnL={day_pnl:+.2f}, equity={equity:.2f}")
            day += timedelta(days=1)
        roi = ((equity - 1000.0) / 1000.0) * 100.0
        max_drawdown = 0.0
        running_peak = daily_equity[0]
        for v in daily_equity:
            running_peak = max(running_peak, v)
            dd = (running_peak - v) / running_peak if running_peak > 0 else 0.0
            max_drawdown = max(max_drawdown, dd)
        win_rate = (wins / trades * 100.0) if trades > 0 else 0.0
        summary = (
            f"Backtest {d0.isoformat()} -> {d1.isoformat()}\n"
            f"Trades: {trades}\n"
            f"ROI: {roi:+.2f}%\n"
            f"Win rate (EV>0 proxy): {win_rate:.1f}%\n"
            f"Max drawdown: {max_drawdown*100:.2f}%\n\n"
            "Daily log:\n" + "\n".join(lines[:200])
        )
        self.bt_text.configure(state="normal")
        self.bt_text.delete("1.0", "end")
        self.bt_text.insert("1.0", summary)
        self.bt_text.configure(state="disabled")
        self.bt_status_var.set("Backtest complete.")

    def _schedule_auto_refresh(self) -> None:
        if self.auto_refresh_job:
            self.root.after_cancel(self.auto_refresh_job)
            self.auto_refresh_job = None
        if not self.auto_refresh_enabled:
            return
        ms = max(1, int(self.auto_refresh_minutes)) * 60 * 1000
        self.auto_refresh_job = self.root.after(ms, self._auto_refresh_tick)

    def _auto_refresh_tick(self) -> None:
        before = {r.get("Location", ""): r.get("Bet", "") for r in getattr(self, "last_loaded_rows", [])}
        self.refresh_data()
        self.root.after(2500, lambda: self._report_auto_refresh_changes(before))
        self._schedule_auto_refresh()

    def _report_auto_refresh_changes(self, before: Dict[str, str]) -> None:
        after = {r.get("Location", ""): r.get("Bet", "") for r in getattr(self, "last_loaded_rows", [])}
        changed = sum(1 for k, v in after.items() if before.get(k) and before.get(k) != v)
        if changed > 0:
            self.status_var.set(f"Auto-refresh: {changed} recommendation(s) changed.")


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
        self.root.option_add("*Background", c["card_bg"])
        self.root.option_add("*Foreground", c["status_fg"])
        self.style.configure("App.TFrame", background=c["app_bg"])
        self.style.configure("Card.TFrame", background=c["card_bg"], relief="flat")
        self.style.configure("TNotebook", background=c["app_bg"], borderwidth=0, tabmargins=[0, 0, 0, 0])
        self.style.configure(
            "TNotebook.Tab",
            background=c["card_bg"],
            foreground=c["sub_fg"],
            padding=(12, 6),
            borderwidth=0,
        )
        self.style.map(
            "TNotebook.Tab",
            background=[("selected", c["heading_bg"])],
            foreground=[("selected", c["title_fg"])],
        )
        self.style.configure("Title.TLabel", background=c["app_bg"], foreground=c["title_fg"], font=("Segoe UI Semibold", 15))
        self.style.configure("Sub.TLabel", background=c["app_bg"], foreground=c["sub_fg"], font=("Segoe UI", 9))
        self.style.configure("Status.TLabel", background=c["card_bg"], foreground=c["status_fg"], font=("Segoe UI", 9))
        self.style.configure("TLabel", background=c["card_bg"], foreground=c["status_fg"])
        self.style.configure("TCheckbutton", background=c["card_bg"], foreground=c["status_fg"])
        self.style.map(
            "TCheckbutton",
            background=[("active", c["card_bg"])],
            foreground=[("active", c["status_fg"])],
        )
        self.style.configure(
            "TCombobox",
            fieldbackground=c["entry_bg"],
            background=c["entry_bg"],
            foreground=c["entry_fg"],
            arrowcolor=c["sub_fg"],
            borderwidth=0,
        )
        self.style.map(
            "TCombobox",
            fieldbackground=[("readonly", c["entry_bg"])],
            foreground=[("readonly", c["entry_fg"])],
            background=[("readonly", c["entry_bg"])],
        )
        self.style.configure(
            "TButton",
            background=c["btn_secondary_bg"],
            foreground=c["btn_secondary_fg"],
            borderwidth=0,
            focusthickness=0,
            padding=(10, 7),
        )
        self.style.map(
            "TButton",
            background=[("active", c["btn_secondary_bg"]), ("pressed", c["btn_secondary_bg"])],
            foreground=[("active", c["btn_secondary_fg"]), ("pressed", c["btn_secondary_fg"])],
        )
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
        if hasattr(self, "paper_table"):
            self.paper_table.tag_configure("p_even", background=c["row_even"])
            self.paper_table.tag_configure("p_odd", background=c["row_odd"])
            self.paper_table.tag_configure("p_link_hover", foreground=c["link"])
        if hasattr(self, "explain_text"):
            self.explain_text.configure(
                bg=c["entry_bg"],
                fg=c["entry_fg"],
                insertbackground=c["entry_fg"],
                selectbackground=c["link"],
                selectforeground=c["card_bg"],
                highlightthickness=0,
            )
        if hasattr(self, "bt_text"):
            self.bt_text.configure(
                bg=c["entry_bg"],
                fg=c["entry_fg"],
                insertbackground=c["entry_fg"],
                selectbackground=c["link"],
                selectforeground=c["card_bg"],
                highlightthickness=0,
            )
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
        auto_refresh_var = tk.BooleanVar(value=self.auto_refresh_enabled)
        auto_refresh_min_var = tk.StringVar(value=str(self.auto_refresh_minutes))
        max_daily_loss_var = tk.StringVar(value=str(self.max_daily_loss))
        max_open_var = tk.StringVar(value=str(self.max_open_per_location))
        skip_low_liq_var = tk.BooleanVar(value=self.skip_low_liquidity)
        min_liq_var = tk.StringVar(value=str(self.min_liquidity_for_order))

        self._build_toggle(card, "Dark mode", dark_mode_var)
        self._build_toggle(card, "Compact table rows", compact_rows_var)
        self._build_toggle(card, "Open links on single click", single_click_var)
        self._build_toggle(card, "Show detailed loading status", detailed_status_var)
        self._build_toggle(card, "Auto-refresh enabled", auto_refresh_var)
        self._build_toggle(card, "Skip low liquidity orders", skip_low_liq_var)
        self._build_setting_entry(card, "Auto-refresh minutes", auto_refresh_min_var)
        self._build_setting_entry(card, "Max daily loss ($)", max_daily_loss_var)
        self._build_setting_entry(card, "Max open per location", max_open_var)
        self._build_setting_entry(card, "Min liquidity for order", min_liq_var)

        def apply_and_close() -> None:
            self.theme_mode = "dark" if dark_mode_var.get() else "light"
            self.compact_rows = bool(compact_rows_var.get())
            self.open_link_single_click = bool(single_click_var.get())
            self.show_detailed_status = bool(detailed_status_var.get())
            self.auto_refresh_enabled = bool(auto_refresh_var.get())
            self.skip_low_liquidity = bool(skip_low_liq_var.get())
            try:
                self.auto_refresh_minutes = max(1, int(float(auto_refresh_min_var.get().strip() or "5")))
                self.max_daily_loss = max(1.0, float(max_daily_loss_var.get().strip() or "50"))
                self.max_open_per_location = max(1, int(float(max_open_var.get().strip() or "1")))
                self.min_liquidity_for_order = max(0.0, float(min_liq_var.get().strip() or "1000"))
            except ValueError:
                self.paper_status_var.set("Invalid numeric setting. Keeping previous values.")
            self.colors = self._get_theme_colors(self.theme_mode)
            self._apply_theme()
            self._apply_preferences()
            self._schedule_auto_refresh()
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

    def _build_setting_entry(self, parent: ttk.Frame, label: str, value_var: tk.StringVar) -> None:
        row = ttk.Frame(parent, style="SettingsCard.TFrame")
        row.pack(fill="x", pady=4)
        ttk.Label(row, text=label, style="Status.TLabel").pack(side="left")
        ttk.Entry(row, textvariable=value_var, width=10).pack(side="right")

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
            "auto_refresh_enabled": self.auto_refresh_enabled,
            "auto_refresh_minutes": self.auto_refresh_minutes,
            "min_volume_filter": self.min_volume_filter,
            "min_edge_filter": self.min_edge_filter,
            "country_filter": self.country_filter,
            "sort_by": self.sort_by,
            "only_strong_signals": self.only_strong_signals,
            "max_daily_loss": self.max_daily_loss,
            "max_open_per_location": self.max_open_per_location,
            "skip_low_liquidity": self.skip_low_liquidity,
            "min_liquidity_for_order": self.min_liquidity_for_order,
            "paper_default_stake": self.paper_stake_var.get() if hasattr(self, "paper_stake_var") else "10",
            "paper_orders": self.paper_orders if hasattr(self, "paper_orders") else [],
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
