import logging
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

TZ = ZoneInfo("Europe/Berlin")
TS = "%Y-%m-%d %H:%M:%S"
CHECK_INTERVAL = 30          # Sekunden zwischen den Prüfungen auf fällige Schließmeldungen
STALE_MINUTES = 30           # Schließmeldungen, die länger überfällig sind, werden verworfen

log = logging.getLogger(__name__)
extra_bp = Blueprint("extra", __name__)


# ---------------------------------------------------------------- Datenbank
def _db(app):
    conn = sqlite3.connect(app.config["DB_PATH"])
    conn.row_factory = sqlite3.Row
    return conn


def _init_table(app):
    # close_state: 0 = Schließmeldung offen, 1 = gesendet, 2 = verworfen, 3 = nicht gewünscht
    with closing(_db(app)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS lab_announcements (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at   TEXT NOT NULL,
            end_at       TEXT NOT NULL,
            close_state  INTEGER NOT NULL
        )""")
        db.commit()


def _now():
    return datetime.now(TZ).replace(tzinfo=None)        # lokale Zeit ohne Zeitzonenangabe


# ---------------------------------------------------------------- Discourse
def send_chat(app, text):
    url = f"{app.config['DISCOURSE_URL'].rstrip('/')}/chat/{app.config['DISCOURSE_CHANNEL_ID']}.json"
    r = requests.post(
        url,
        headers={
            "Api-Key": app.config["DISCOURSE_API_KEY"],
            "Api-Username": app.config["DISCOURSE_API_USERNAME"],
        },
        data={"message": text},
        timeout=10,
    )
    r.raise_for_status()


# ---------------------------------------------------------------- Berechnung
def compute_end(form, now):
    """Liefert (Endzeitpunkt, Fehlertext)."""
    mode = form.get("mode")
    if mode == "hours":
        try:
            hours = int(form.get("hours", ""))
        except ValueError:
            return None, "Ungültige Stundenangabe."
        if not 1 <= hours <= 24:
            return None, "Bitte 1 bis 24 Stunden wählen."
        return now + timedelta(hours=hours), None

    if mode == "time":
        try:
            t = datetime.strptime(form.get("until", ""), "%H:%M").time()
        except ValueError:
            return None, "Bitte eine Uhrzeit angeben."
        end = datetime.combine(now.date(), t)
        if end <= now:
            end += timedelta(days=1)                    # z. B. 01:00 nachts gemeint
        if end - now > timedelta(hours=12):
            return None, "Die Uhrzeit liegt in der Vergangenheit."
        return end, None

    return None, "Bitte wählen, ob du Stunden oder eine Uhrzeit angibst."


def fmt_end(end, now):
    if end.date() == now.date():
        return f"{end:%H:%M} Uhr"
    return f"{end:%H:%M} Uhr (morgen)"


# ---------------------------------------------------------------- Route
@extra_bp.route("/lab-offen", methods=["GET", "POST"])
def lab_offen():
    if request.method == "POST":
        now = _now()
        end, error = compute_end(request.form, now)
        if error:
            flash(error)
            return redirect(url_for("extra.lab_offen"))

        try:
            send_chat(current_app, f"Lab ist noch bis {fmt_end(end, now)} offen.")
        except requests.RequestException:
            current_app.logger.exception("Discourse: Meldung konnte nicht gesendet werden")
            flash("Die Meldung konnte nicht an den Chat gesendet werden.")
            return redirect(url_for("extra.lab_offen"))

        notify = request.form.get("notify_close") == "1"
        with closing(_db(current_app)) as db:
            # eine neue Meldung ersetzt noch offene Schließmeldungen früherer Meldungen
            db.execute("UPDATE lab_announcements SET close_state = 2 WHERE close_state = 0")
            db.execute(
                "INSERT INTO lab_announcements (created_at, end_at, close_state) VALUES (?, ?, ?)",
                (now.strftime(TS), end.strftime(TS), 0 if notify else 3),
            )
            db.commit()

        flash(f"Gemeldet: Lab offen bis {fmt_end(end, now)}."
              + (" Zum Ende kommt eine Schließmeldung." if notify else ""))
        return redirect(url_for("extra.lab_offen"))

    return render_template("lab_offen.html")


# ---------------------------------------------------------------- Hintergrund-Thread
def _check_due(app):
    now = _now()
    stale = (now - timedelta(minutes=STALE_MINUTES)).strftime(TS)
    with closing(_db(app)) as db:
        db.execute("UPDATE lab_announcements SET close_state = 2 "
                   "WHERE close_state = 0 AND end_at < ?", (stale,))
        due = db.execute("SELECT id FROM lab_announcements "
                         "WHERE close_state = 0 AND end_at <= ?", (now.strftime(TS),)).fetchall()
        db.commit()

        for row in due:
            # atomar "beanspruchen", damit mehrere Worker nicht doppelt senden
            cur = db.execute("UPDATE lab_announcements SET close_state = 1 "
                             "WHERE id = ? AND close_state = 0", (row["id"],))
            db.commit()
            if cur.rowcount != 1:
                continue
            try:
                send_chat(app, "Das Lab ist jetzt wieder geschlossen.")
            except requests.RequestException:
                app.logger.exception("Discourse: Schließmeldung fehlgeschlagen, neuer Versuch folgt")
                db.execute("UPDATE lab_announcements SET close_state = 0 WHERE id = ?", (row["id"],))
                db.commit()


def _worker(app):
    while True:
        try:
            _check_due(app)
        except Exception:
            app.logger.exception("Lab-Schließmeldung: unerwarteter Fehler")
        time.sleep(CHECK_INTERVAL)


def init_extra(app):
    _init_table(app)
    app.register_blueprint(extra_bp)
    threading.Thread(target=_worker, args=(app,), daemon=True, name="lab-close-announcer").start()