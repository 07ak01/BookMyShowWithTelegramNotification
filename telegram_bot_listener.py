"""Telegram bot listener for BookMyShow Seat_checker_by_cinemaURL.py and Seat_checker_by_showURL.py.

Polls Telegram Bot API (getUpdates) for messages formatted as:
    CinemaDate, <cinema-url>, <word1>,<word2>,<word3> [--<seconds>]
    ShowTime, <show-url>[, rows <R1> <R2> ...] [--<seconds>]

Examples:
    CinemaDate, https://in.bookmyshow.com/cinemas/HYD/prasads-multiplex-hyderabad/buytickets/PRHN/20261202, ramayana,hindi,pcx
    CinemaDate, https://in.bookmyshow.com/cinemas/HYD/prasads-multiplex-hyderabad/buytickets/PRHN/20261202, ramayana,hindi,pcx --60
    ShowTime, https://in.bookmyshow.com/movies/HYD/seat-layout/ET00524518/PRHN/259629/20261202, rows I J K --120
    Stop
"""

import json
import html
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

import telegram_notifier

try:
    from dotenv import load_dotenv
except ModuleNotFoundError:
    def load_dotenv() -> bool:
        return False

load_dotenv()

SCRIPT_PATH = Path(__file__).resolve().parent / "Seat_checker_by_cinemaURL.py"
SHOW_SCRIPT_PATH = Path(__file__).resolve().parent / "Seat_checker_by_showURL.py"


def parse_cinema_date_message(text: str) -> tuple[str, str | None, int | None] | None:
    """Parse a CinemaDate command message into (url, keywords_csv, interval_seconds).

    Returns None if the message is not a CinemaDate command.
    Raises ValueError if the CinemaDate command is malformed.
    """
    interval: int | None = None
    interval_match = re.search(r"\s+--(\d+)\s*$", text)
    if interval_match:
        interval = int(interval_match.group(1))
        if interval <= 0:
            raise ValueError("Interval seconds must be greater than 0.")
        text = text[:interval_match.start()].strip()

    parts = [part.strip() for part in text.split(",")]
    if not parts or parts[0].lower() != "cinemadate":
        return None

    if len(parts) < 2 or not parts[1].startswith("https://"):
        raise ValueError(
            "Invalid format. Expected:\n"
            "CinemaDate, <bookmyshow-cinema-url>, <word1>,<word2>,<word3> [--<seconds>]"
        )

    url = parts[1]
    keywords = [word for word in parts[2:] if word]
    if len(keywords) > 3:
        raise ValueError("Provide at most 3 comma-separated keywords after the URL.")

    return url, (",".join(keywords) if keywords else None), interval


def parse_show_time_message(text: str) -> tuple[str, list[str], int | None] | None:
    """Parse a ShowTime command message into (url, rows, interval_seconds).

    Returns None if the message is not a ShowTime command.
    Raises ValueError if the ShowTime command is malformed.
    """
    interval: int | None = None
    interval_match = re.search(r"\s+--(\d+)\s*$", text)
    if interval_match:
        interval = int(interval_match.group(1))
        if interval <= 0:
            raise ValueError("Interval seconds must be greater than 0.")
        text = text[:interval_match.start()].strip()

    parts = [part.strip() for part in text.split(",") if part.strip()]
    if not parts or parts[0].lower() != "showtime":
        return None

    if len(parts) < 2 or not parts[1].startswith("https://"):
        raise ValueError(
            "Invalid format. Expected:\n"
            "ShowTime, <bookmyshow-show-url>[, rows I J K] [--<seconds>]"
        )

    url = parts[1]
    rows: list[str] = []

    for part in parts[2:]:
        if part.lower().startswith("rows "):
            rows = [r.strip().upper() for r in part[5:].split() if r.strip()]
        elif part.isdigit():
            raise ValueError("Specify the periodic interval with a double-dash suffix, e.g. --120.")
        else:
            raise ValueError(f"Unrecognized ShowTime option: {part}")

    return url, rows, interval


def fetch_updates(bot_token: str, offset: int | None, timeout: int = 30) -> list[dict]:
    url = f"https://api.telegram.org/bot{bot_token}/getUpdates?timeout={timeout}"
    if offset is not None:
        url += f"&offset={offset}"

    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout + 10) as response:
        data = json.loads(response.read().decode("utf-8"))
        if not data.get("ok"):
            raise RuntimeError(f"Telegram getUpdates failed: {data}")
        return data.get("result", [])


def run_cinema_checker(url: str, keywords: str | None, bot_token: str, chat_id: str) -> None:
    cmd = [sys.executable, str(SCRIPT_PATH), url]
    if keywords:
        cmd.append(keywords)
    cmd.extend(["--telegram-token", bot_token, "--telegram-chat-id", chat_id])

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "Unknown error").strip()
        telegram_notifier.send_telegram_notification(
            f"❌ <b>CinemaDate check failed</b>\n<code>{html.escape(err[:500])}</code>",
            bot_token,
            chat_id,
        )
    elif keywords and "No showtimes matched keywords:" in result.stdout:
        telegram_notifier.send_telegram_notification(
            f"ℹ️ No showtimes matched keywords: <b>{html.escape(keywords)}</b>",
            bot_token,
            chat_id,
        )


def run_show_checker(url: str, rows: list[str], bot_token: str, chat_id: str) -> None:
    base_cmd = [sys.executable, str(SHOW_SCRIPT_PATH), url]
    if rows:
        base_cmd.extend(["--rows", *rows])
    base_cmd.extend(["--telegram-token", bot_token, "--telegram-chat-id", chat_id])

    result = subprocess.run(base_cmd, capture_output=True, text=True)
    combined = f"{result.stdout}\n{result.stderr}".lower()
    failed = (
        result.returncode != 0
        or "no seat layout found" in combined
        or "blocked by bot protection" in combined
    )
    if failed:
        telegram_notifier.send_telegram_notification(
            "⚠️ Headless check failed or was blocked. Retrying with <code>--headed</code>...",
            bot_token,
            chat_id,
        )
        headed_result = subprocess.run([*base_cmd, "--headed"], capture_output=True, text=True)
        headed_output = f"{headed_result.stdout}\n{headed_result.stderr}".lower()
        if (
            headed_result.returncode != 0
            or "no seat layout found" in headed_output
            or "blocked by bot protection" in headed_output
        ):
            err = (headed_result.stderr or headed_result.stdout or "Unknown error").strip()
            telegram_notifier.send_telegram_notification(
                f"❌ <b>ShowTime check failed (even with --headed)</b>\n<code>{html.escape(err[:500])}</code>",
                bot_token,
                chat_id,
            )


def periodic_loop(
    target_fn: Callable[..., None],
    args: tuple,
    interval: int,
    event: threading.Event,
) -> None:
    next_run = time.monotonic()
    while not event.is_set():
        delay = max(0.0, next_run - time.monotonic())
        if event.wait(delay):
            break
        started = time.monotonic()
        print("Starting scheduled seat/showtime check.", flush=True)
        target_fn(*args)
        finished = time.monotonic()
        print(f"Scheduled check finished in {finished - started:.1f}s.", flush=True)
        next_run += interval
        now = time.monotonic()
        if next_run <= now:
            missed_intervals = int((now - next_run) // interval) + 1
            next_run += missed_intervals * interval
        print(f"Next check scheduled in {max(0.0, next_run - now):.1f}s.", flush=True)


def main() -> None:
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    allowed_chat_id = os.environ.get("TELEGRAM_CHAT_ID")

    if not bot_token or not allowed_chat_id:
        raise SystemExit("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set.")

    print("🤖 Telegram bot listener started. Waiting for CinemaDate and ShowTime commands...")
    offset: int | None = None
    stop_event: threading.Event | None = None
    worker_thread: threading.Thread | None = None

    def stop_periodic_worker() -> None:
        nonlocal stop_event, worker_thread
        if stop_event is not None:
            stop_event.set()
        if worker_thread is not None and worker_thread.is_alive():
            worker_thread.join(timeout=2)
        stop_event = None
        worker_thread = None

    while True:
        try:
            updates = fetch_updates(bot_token, offset)
            for update in updates:
                offset = update["update_id"] + 1
                message = update.get("message") or {}
                chat_id = str(message.get("chat", {}).get("id", ""))
                text = (message.get("text") or "").strip()
                print(
                    f"Received Telegram message from chat {chat_id}: "
                    f"{text or '[non-text message]'}",
                    flush=True,
                )

                if not text or chat_id != str(allowed_chat_id):
                    continue

                if text.lower() == "stop":
                    stop_periodic_worker()
                    telegram_notifier.send_telegram_notification("🛑 Periodic check stopped.", bot_token, chat_id)
                    continue

                if text.lower() in {"help", "commands", "show commands"}:
                    telegram_notifier.send_telegram_notification(
                        "Available commands:\n"
                        "1. <code>ShowTime, &lt;seat-layout-url&gt;, rows I J K --120</code>\n"
                        "2. <code>CinemaDate, &lt;theater-dateURL&gt;, ramayana,hindi,pcx --60</code>",
                        bot_token,
                        chat_id,
                    )
                    continue

                try:
                    cinema_parsed = parse_cinema_date_message(text)
                    show_parsed = parse_show_time_message(text) if cinema_parsed is None else None
                except ValueError as err:
                    telegram_notifier.send_telegram_notification(f"⚠️ {err}", bot_token, chat_id)
                    continue

                if cinema_parsed is not None:
                    url, keywords, interval = cinema_parsed
                    if interval is not None:
                        stop_periodic_worker()
                        stop_event = threading.Event()
                        worker_thread = threading.Thread(
                            target=periodic_loop,
                            args=(run_cinema_checker, (url, keywords, bot_token, allowed_chat_id), interval, stop_event),
                            daemon=True,
                        )
                        worker_thread.start()
                        telegram_notifier.send_telegram_notification(
                            f"⏱️ First CinemaDate check starts now, then repeats every <b>{interval}s</b>.\nKeywords: <b>{html.escape(keywords or 'All')}</b>\nSend <code>STOP</code> to cancel.",
                            bot_token,
                            chat_id,
                        )
                    else:
                        telegram_notifier.send_telegram_notification(
                            f"🔍 Checking showtimes...\nKeywords: <b>{keywords or 'All'}</b>",
                            bot_token,
                            chat_id,
                        )
                        run_cinema_checker(url, keywords, bot_token, chat_id)
                elif show_parsed is not None:
                    url, rows, interval = show_parsed
                    rows_label = " ".join(rows) if rows else "All"
                    if interval is not None:
                        stop_periodic_worker()
                        stop_event = threading.Event()
                        worker_thread = threading.Thread(
                            target=periodic_loop,
                            args=(run_show_checker, (url, rows, bot_token, allowed_chat_id), interval, stop_event),
                            daemon=True,
                        )
                        worker_thread.start()
                        telegram_notifier.send_telegram_notification(
                            f"⏱️ First ShowTime check starts now, then repeats every <b>{interval}s</b>.\nRows: <b>{html.escape(rows_label)}</b>\nSend <code>STOP</code> to cancel.",
                            bot_token,
                            chat_id,
                        )
                    else:
                        telegram_notifier.send_telegram_notification(
                            f"🎟️ Checking seats...\nRows: <b>{rows_label}</b>",
                            bot_token,
                            chat_id,
                        )
                        run_show_checker(url, rows, bot_token, chat_id)
        except KeyboardInterrupt:
            stop_periodic_worker()
            print("\nStopped.")
            break
        except (urllib.error.URLError, TimeoutError, RuntimeError) as err:
            print(f"⚠️ Polling error: {err}")
            time.sleep(5)


if __name__ == "__main__":
    main()
