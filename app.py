from flask import ( Flask, render_template, request, redirect, session, flash )
from flask_sqlalchemy import SQLAlchemy
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
from datetime import datetime, timedelta 
import pytz
from functools import wraps
import requests
from sqlalchemy import extract , DateTime
from sqlalchemy.types import TypeDecorator
from email.message import EmailMessage
import sib_api_v3_sdk
from sib_api_v3_sdk.rest import ApiException
from flask import *
from PIL import Image 
from dotenv import load_dotenv
load_dotenv()

import cloudinary
import cloudinary.uploader
# from flask_wtf import CSRFProtect
import csv
import pandas as pd

from ml.forecasting import predict_future_spending
from ml.anomaly_detection import detect_anomalies
from ai.ai_service import generate_financial_recommendation

from flask import send_file
from fpdf import FPDF
import random
import json
import uuid
import time
import shutil
import zipfile
import os
import re
import matplotlib
matplotlib.use('Agg')

import matplotlib.pyplot as plt
from collections import defaultdict

india_time = pytz.timezone("Asia/Kolkata")

print("NEW APP RUNNING")

from insights_engine import (
    explain_anomalies, category_month_alerts, spending_change, data_quality,
    what_if, build_calendar, safe_to_spend, monthly_spend_estimate,
    average_daily_spend, COMMITMENT_KINDS
)

app = Flask(__name__)

UPLOAD_FOLDER = "static/uploads"

app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER

app.config["ADMIN_PROFILE_FOLDER"] = "static/admin_profiles"

BREVO_API_KEY = os.getenv("BREVO_API_KEY", "").strip()
# app.secret_key = "expense_secret_key"
app.secret_key = os.environ.get("SECRET_KEY")
MAIL_DEFAULT_SENDER = os.getenv("MAIL_DEFAULT_SENDER")

# =========================
# CLOUDINARY CONFIGURATION
# =========================

cloudinary.config(
    cloud_name=os.getenv("CLOUDINARY_CLOUD_NAME"),
    api_key=os.getenv("CLOUDINARY_API_KEY"),
    api_secret=os.getenv("CLOUDINARY_API_SECRET"),
    secure=True
)

# Database setup
database_url = os.getenv("DATABASE_URL")

if database_url:
    database_url = database_url.replace(
        "postgres://",
        "postgresql://",
        1
    )

app.config["SQLALCHEMY_DATABASE_URI"] = (
    database_url
    if database_url
    else "sqlite:///expense_tracker.db"
)

app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {

    "pool_pre_ping": True,

    "pool_recycle": 300

}

db = SQLAlchemy(app)

from sqlalchemy import event

with app.app_context():

    # Creates any tables that don't already exist yet (like AdminProfile).
    # This never touches or drops existing tables/data — it only fills in
    # gaps, so it's safe to run on every startup.
    db.create_all()

    @event.listens_for(db.engine, "connect")
    def set_postgres_session_timezone(dbapi_connection, connection_record):
        if database_url:  # only Postgres understands SET TIME ZONE, not SQLite
            cursor = dbapi_connection.cursor()
            cursor.execute("SET TIME ZONE 'Asia/Kolkata';")
            cursor.close()
            dbapi_connection.commit()

ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg"}


# =========================================================
# NO-STALE-PAGE FIX
# =========================================================
# The DB already stores/returns everything in IST (see the connect
# listener above). The "shows time from 5.5 hours ago until I refresh
# or reopen the app" symptom is a BROWSER caching issue, not a backend
# one: mobile browsers (and desktop back/forward navigation) keep a
# snapshot of the page in memory (bfcache) and show that snapshot
# instead of asking the server for anything new. Telling every
# dynamic response to never be cached forces a fresh page — with a
# fresh, correct time — on every open, exactly like a manual refresh
# does today. Static files (css/js/uploaded assets) are left alone so
# they still load fast.
@app.after_request
def add_no_cache_headers(response):
    if not request.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


def send_otp_email(receiver_email, otp):

    configuration = sib_api_v3_sdk.Configuration()
    configuration.api_key['api-key'] = BREVO_API_KEY

    api_instance = sib_api_v3_sdk.TransactionalEmailsApi(
        sib_api_v3_sdk.ApiClient(configuration)
    )

    email = sib_api_v3_sdk.SendSmtpEmail(
        sender={
            "name": "Expense Tracker",
            "email": MAIL_DEFAULT_SENDER
        },
        to=[
            {
                "email": receiver_email
            }
        ],
        subject="Your OTP for Expense Tracker",
        html_content=f"""
        <h2>Expense Tracker OTP Verification</h2>

        <p>Your OTP is:</p>

        <h1>{otp}</h1>

        <p>This OTP is valid for a 10 minutes.</p>
        <p>Do not share it with anyone.</p>
        """
    )

    try:
        response = api_instance.send_transac_email(email)
        print("Email sent successfully")
        return True

    except ApiException as e:
        print("Brevo Error:", e.body)
        return False

def ist_now():
    return datetime.now(pytz.utc).astimezone(india_time)


class ISTDateTime(TypeDecorator):
    """A timezone-aware DateTime column that always comes back out of
    the database already converted to IST, no matter what session
    timezone the DB connection (or a pooler like Neon's pgbouncer)
    actually used when it stored/returned the value. This replaces
    depending on `SET TIME ZONE` at connect time, which can silently
    get reset between pooled connections/requests."""
    impl = DateTime(timezone=True)
    cache_ok = True

    def process_result_value(self, value, dialect):
        if value is None:
            return value
        if value.tzinfo is None:
            # A naive value (can happen on SQLite) is UTC by convention
            # everywhere else in this app (ist_now() stores real instants).
            value = pytz.utc.localize(value)
        return value.astimezone(india_time)


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


# =========================================================
# CURRENCY
# =========================================================
# Symbol + display-code for every currency the "Change Currency" page
# offers. Only the symbol/label changes here — amounts already stored
# in the database are NOT converted with exchange rates (there's no
# FX-rate API in this project), so switching currency changes how
# numbers are *labelled* everywhere, not their underlying value. This
# matches how most personal finance apps handle a "display currency".
CURRENCY_SYMBOLS = {
    "INR": "₹",
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "AED": "د.إ",
    "JPY": "¥",
    "AUD": "A$",
    "CAD": "C$",
    "SGD": "S$",
    "CNY": "¥",
    "CHF": "Fr",
    "SAR": "SAR",
    "RUB": "₽",
    "TRY": "₺",
    "KRW": "₩",
    "BRL": "R$",
    "MXN": "Mex$",
    "ZAR": "R",
    "THB": "฿",
    "IDR": "Rp",
    "MYR": "RM",
    "PHP": "₱",
    "VND": "₫",
    "NZD": "NZ$",
    "PKR": "Rs",
    "BDT": "৳",
    "EGP": "E£",
    "SEK": "kr",
    "PLN": "zł",
}

CURRENCY_NAMES = {
    "INR": "Indian Rupee",
    "USD": "US Dollar",
    "EUR": "Euro",
    "GBP": "British Pound",
    "AED": "UAE Dirham",
    "JPY": "Japanese Yen",
    "AUD": "Australian Dollar",
    "CAD": "Canadian Dollar",
    "SGD": "Singapore Dollar",
    "CNY": "Chinese Yuan",
    "CHF": "Swiss Franc",
    "SAR": "Saudi Riyal",
    "RUB": "Russian Ruble",
    "TRY": "Turkish Lira",
    "KRW": "South Korean Won",
    "BRL": "Brazilian Real",
    "MXN": "Mexican Peso",
    "ZAR": "South African Rand",
    "THB": "Thai Baht",
    "IDR": "Indonesian Rupiah",
    "MYR": "Malaysian Ringgit",
    "PHP": "Philippine Peso",
    "VND": "Vietnamese Dong",
    "NZD": "New Zealand Dollar",
    "PKR": "Pakistani Rupee",
    "BDT": "Bangladeshi Taka",
    "EGP": "Egyptian Pound",
    "SEK": "Swedish Krona",
    "PLN": "Polish Zloty",
}


# =========================================================
# REAL CURRENCY CONVERSION
# =========================================================
# Every amount in this app (Expense.amount, Budget.balance,
# Budget.monthly_budget, User.income, SavingsGoal amounts) is always
# STORED in the DB in one fixed base currency: INR. That never
# changes, no matter what the user has selected to look at.
#
# What changes is:
#   - DISPLAY: every amount shown in a template/PDF/CSV/Excel is
#     converted from INR into the user's selected currency using a
#     live exchange rate (convert_from_base).
#   - INPUT: whenever the user types a new amount (a new expense,
#     budget, income, goal), that number is treated as being written
#     in their currently selected currency, and converted back into
#     INR before it's saved (convert_to_base).
#
# This is what makes "select USD -> everything is in USD, budget,
# income, goal, expenses, all of it" actually work, instead of just
# swapping a symbol.
#
# Rates come from a free, no-API-key exchange rate service and are
# cached in memory for a few hours so the app isn't making a network
# call on every single page load (and still works fine if that
# service is briefly down, via the fallback table below).

BASE_CURRENCY = "INR"

EXCHANGE_RATE_TTL_SECONDS = 6 * 60 * 60  # refresh at most every 6 hours

_exchange_rate_cache = {
    "rates": None, "fetched_at": 0, "source": "", "date": "",
    "live": False, "next_retry": 0,
}

# Rough, manually-set rates (units of that currency per 1 INR), used
# ONLY if the live exchange-rate service can't be reached. These will
# drift out of date over time — they exist purely so the app keeps
# working (rather than crashing or showing nothing) if there's no
# network access to the rate service for a moment.
FALLBACK_RATES_FROM_INR = {
    "INR": 1.0,
    "USD": 0.012,
    "EUR": 0.011,
    "GBP": 0.0094,
    "AED": 0.044,
    "JPY": 1.79,
    "AUD": 0.018,
    "CAD": 0.016,
    "SGD": 0.016,
    "CNY": 0.086,
    "CHF": 0.0105,
    "SAR": 0.045,
    "RUB": 0.95,
    "TRY": 0.46,
    "KRW": 16.0,
    "BRL": 0.063,
    "MXN": 0.22,
    "ZAR": 0.21,
    "THB": 0.38,
    "IDR": 185.0,
    "MYR": 0.049,
    "PHP": 0.65,
    "VND": 290.0,
    "NZD": 0.019,
    "PKR": 3.2,
    "BDT": 1.37,
    "EGP": 0.57,
    "SEK": 0.115,
    "PLN": 0.044,
}


def _parse_er_api(data):
    if data.get("result") == "success" and data.get("rates"):
        return data["rates"], str(data.get("time_last_update_utc", ""))[:16]


def _parse_fawaz(data):
    rates = data.get("inr")
    if isinstance(rates, dict) and rates:
        return {k.upper(): v for k, v in rates.items()}, str(data.get("date", ""))


def _parse_frankfurter(data):
    rates = data.get("rates")
    if isinstance(rates, dict) and rates:
        r = dict(rates)
        r["INR"] = 1.0
        return r, str(data.get("date", ""))


# Free, key-less live exchange-rate feeds, tried in order. If one is down
# or blocked, the next one is used, so a single outage can't freeze rates.
RATE_PROVIDERS = [
    ("open.er-api.com", "https://open.er-api.com/v6/latest/INR", _parse_er_api),
    ("currency-api (jsDelivr)", "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/inr.json", _parse_fawaz),
    ("currency-api (pages.dev)", "https://latest.currency-api.pages.dev/v1/currencies/inr.json", _parse_fawaz),
    ("frankfurter.app (ECB)", "https://api.frankfurter.app/latest?from=INR", _parse_frankfurter),
]


def _fetch_live_rates(budget_seconds=7):
    """Returns (rates, provider_name, as_of_date) or None. Total time is
    capped so a slow provider can't blow past a serverless time limit."""
    deadline = time.time() + budget_seconds
    for name, url, parser in RATE_PROVIDERS:
        remaining = deadline - time.time()
        if remaining <= 0.5:
            break
        try:
            resp = requests.get(url, timeout=min(3, remaining))
            parsed = parser(resp.json())
            if not parsed:
                continue
            rates, date = parsed
            if "USD" not in rates or "EUR" not in rates:
                continue
            clean = {k: float(v) for k, v in rates.items() if k in CURRENCY_SYMBOLS and v}
            clean["INR"] = 1.0
            # reject feeds that only cover a few of our currencies
            if len(clean) >= len(CURRENCY_SYMBOLS) * 0.7:
                return clean, name, date
        except Exception as e:
            print(f"Rate provider {name} failed:", e)
    return None


def _load_rate_row():
    try:
        return ExchangeRateCache.query.order_by(ExchangeRateCache.id.desc()).first()
    except Exception:
        db.session.rollback()
        return None


def get_rates_info():
    """Rates are looked up in this order: process memory -> shared database
    copy (so every Vercel/Render instance and cold start reuses the same
    live rates) -> a fresh call to the live providers. Only if ALL of
    those fail do we reuse older stored rates, and only if the database has
    never held a live rate do we fall back to the rough emergency table."""
    now = time.time()
    mem = _exchange_rate_cache

    if mem["rates"] and now - mem["fetched_at"] < EXCHANGE_RATE_TTL_SECONDS:
        return mem
    if mem["rates"] and now < mem["next_retry"]:
        return mem  # a live refresh failed moments ago; don't hammer providers

    row = _load_rate_row()
    stored = None
    if row:
        try:
            stored = json.loads(row.rates_json)
            age = (datetime.now(pytz.utc) - row.fetched_at).total_seconds()
        except Exception:
            stored, age = None, None
        if stored and age is not None and age < EXCHANGE_RATE_TTL_SECONDS:
            mem.update(rates=stored, fetched_at=now - age, source=row.source or "stored",
                       date=row.rates_date or "", live=True, next_retry=0)
            return mem

    if now >= mem["next_retry"]:
        fetched = _fetch_live_rates()
        if fetched:
            clean, source, date = fetched
            merged = dict(stored or mem["rates"] or {})
            merged.update(clean)  # codes a provider lacks keep their last live value
            try:
                if row is None:
                    row = ExchangeRateCache()
                    db.session.add(row)
                row.rates_json = json.dumps(merged)
                row.source = source
                row.rates_date = date
                row.fetched_at = ist_now()
                db.session.commit()
            except Exception as e:
                db.session.rollback()
                print("Could not store exchange rates:", e)
            mem.update(rates=merged, fetched_at=now, source=source, date=date,
                       live=True, next_retry=0)
            return mem
        mem["next_retry"] = now + 300

    if stored:
        mem.update(rates=stored, fetched_at=now - EXCHANGE_RATE_TTL_SECONDS,
                   source=(row.source or "stored") + " (last known)",
                   date=row.rates_date or "", live=False)
        return mem
    if mem["rates"]:
        mem["live"] = False
        return mem
    mem.update(rates=dict(FALLBACK_RATES_FROM_INR), fetched_at=now - EXCHANGE_RATE_TTL_SECONDS,
               source="emergency-approximate", date="", live=False)
    return mem


def get_exchange_rates():
    return get_rates_info()["rates"]


def get_rates_meta():
    info = get_rates_info()
    return {"source": info["source"], "date": info["date"], "live": info["live"]}


def convert_from_base(amount, to_currency):
    """INR (as stored in the DB) -> the user's selected currency, for
    display."""
    if amount is None:
        return 0
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return amount
    if to_currency == BASE_CURRENCY:
        return round(amount, 2)
    rate = get_exchange_rates().get(to_currency)
    if not rate:
        return round(amount, 2)
    return round(amount * rate, 2)


def convert_to_base(amount, from_currency):
    """The user's selected currency (what they typed into a form) ->
    INR, for saving to the DB."""
    if amount is None:
        return 0
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return amount
    if from_currency == BASE_CURRENCY:
        return round(amount, 2)
    rate = get_exchange_rates().get(from_currency)
    if not rate:
        return round(amount, 2)
    return round(amount / rate, 2)


@app.template_filter("conv")
def jinja_convert_filter(amount):
    """{{ expense.amount | conv }} in any template — converts a
    base-currency (INR) value into whatever the current user has
    selected, using the live rate."""
    currency_code, _ = get_current_user_settings()
    return convert_from_base(amount, currency_code)


def get_current_user_settings():
    """Returns (currency_code, language_code) for whoever is logged in
    right now, falling back to INR/English for logged-out pages (the
    login/signup screens etc.) so templates never crash for a missing
    session."""
    # Cached on flask.g for the duration of ONE request: a page calls
    # t() / the conv filter dozens of times, and without this the admin
    # path would hit the database on every single call. g is per-request
    # (never shared between users), so this can't leak one person's
    # currency/language into another's.
    from flask import g
    cached = getattr(g, "_user_settings", None)
    if cached is not None:
        return cached

    result = ("INR", "en")

    user_id = session.get("user_id")
    user = User.query.get(user_id) if user_id else None
    if user:
        result = (user.currency or "INR"), (getattr(user, "language", None) or "en")
    elif session.get("admin_logged_in"):
        profile = get_admin_profile()
        result = (profile.currency or "INR"), (profile.language or "en")

    g._user_settings = result
    return result


# =========================================================
# LANGUAGE
# =========================================================
# Full page-by-page translation of every one of this app's screens
# into every language below is a much bigger job than can be verified
# in one pass, so this ships as a real, working framework: the
# language is saved per-user, every template already gets a `t()`
# translator function for free (see the context_processor below), and
# the strings that ARE wired up (the ones covered in LANG_STRINGS)
# switch instantly and correctly. Languages/keys not yet added simply
# fall back to English rather than showing a blank or broken label —
# safe to extend gradually, page by page.
SUPPORTED_LANGUAGES = {
    "en": "English",
    "hi": "हिन्दी (Hindi)",
    "es": "Español (Spanish)",
    "fr": "Français (French)",
    "de": "Deutsch (German)",
    "ar": "العربية (Arabic)",
    "ru": "Русский (Russian)",
    "tr": "Türkçe (Turkish)",
    "ja": "日本語 (Japanese)",
}

# TRANSLATIONS holds EVERY static piece of text that was extracted out
# of all 75 templates (~680 strings — menus, buttons, page headers,
# helper text, admin screens, all of it). Each entry is
# {"en": "<original text>", "hi": "<translation>", ...}. English and
# Hindi are both 100% complete, which is why only those two appear in
# SUPPORTED_LANGUAGES above — a language is only added to that list
# once every key here has a real translation for it, so the dropdown
# never offers a language that would silently fall back to English
# halfway through the app. To add a new language: translate every
# value in translations_data.py for that language code, then add it
# to SUPPORTED_LANGUAGES above.
from translations_data import TRANSLATIONS
from countries_data import COUNTRIES


def t(key):
    """Jinja-callable translator: {{ t('some_key') }}. Falls back to
    English, then to the raw key itself, so a missing translation
    never breaks a page — it just shows in English until that key is
    added for that language."""
    _, lang = get_current_user_settings()
    entry = TRANSLATIONS.get(key)
    if not entry:
        return key
    return entry.get(lang) or entry.get("en") or key


# =========================================================
# SMART INSIGHTS (explainable analytics) -- logic lives in insights_engine.py
# =========================================================
# The engine returns reason CODES + numbers; these helpers turn them into
# sentences in the user's language (translation keys with {placeholders}).

def tf(key, **kwargs):
    """t(key) with {placeholders} filled in; never raises."""
    text = t(key)
    try:
        return text.format(**kwargs)
    except Exception:
        return text


def fmt_money(base_amount):
    """Base-currency (INR) amount -> text in the user's currency."""
    cur, _ = get_current_user_settings()
    value = convert_from_base(base_amount or 0, cur)
    return f"{CURRENCY_SYMBOLS.get(cur, '')}{value:,.2f}"


def _eng_expenses(expenses):
    rows = []
    for e in expenses:
        if e.date is None:
            continue
        rows.append({"id": e.id, "category": e.category or "Other",
                     "amount": float(e.amount or 0), "date": e.date,
                     "description": e.description or ""})
    return rows


def _localize_reasons(reasons):
    """[{code, params}] -> sentences. Params named m_xxx are money values."""
    texts = []
    for r in reasons:
        params = {}
        for k, v in r["params"].items():
            if k.startswith("m_"):
                params[k[2:]] = fmt_money(v)
            else:
                params[k] = v
        texts.append(tf(r["code"], **params))
    return texts


def _build_change_view(expenses):
    ch = spending_change(_eng_expenses(expenses), ist_now().date())
    if not ch["has_data"]:
        return None
    if not ch["comparable"]:
        ch["summary"] = t("change_no_previous")
    else:
        key = {"up": "change_up_summary", "down": "change_down_summary",
               "flat": "change_flat_summary"}[ch["direction"]]
        ch["summary"] = tf(key, pct=abs(round(ch["pct"])), delta=fmt_money(abs(ch["delta"])))
    ch["driver"] = None
    if (ch["comparable"] and ch["direction"] != "flat" and ch["lead_category"]
            and ch["lead_share"] is not None):
        ch["driver"] = tf("change_driver", category=ch["lead_category"],
                          share=abs(round(ch["lead_share"])))
    return ch


def _build_quality_view(expenses):
    q = data_quality(_eng_expenses(expenses), ist_now().date())
    q["limit_texts"] = _localize_reasons(q["limitations"])
    return q


def _safe_change_view(expenses):
    try:
        return _build_change_view(expenses)
    except Exception as e:
        print("CHANGE EXPLAINER ERROR:", e)
        return None


def _safe_quality_view(expenses):
    try:
        return _build_quality_view(expenses)
    except Exception as e:
        print("DATA QUALITY ERROR:", e)
        return None


def _build_whatif_view(goals):
    """What-if simulator from ?cut=&extra=&delay=&income=&horizon= (amounts
    are typed in the user's display currency)."""
    user = User.query.get(session["user_id"])
    cur, _ = get_current_user_settings()
    eng = _eng_expenses(Expense.query.filter_by(user_id=user.id).all())
    today = ist_now().date()
    balance = float(user.income or 0) - sum(e["amount"] for e in eng)

    def num(name):
        try:
            return max(float((request.args.get(name) or "").strip() or 0), 0.0)
        except ValueError:
            return 0.0

    def whole(name, default):
        try:
            return int((request.args.get(name) or "").strip() or default)
        except ValueError:
            return default

    if (request.args.get("income") or "").strip():
        monthly_income = convert_to_base(num("income"), cur)
    else:
        monthly_income = float(sum(
            x.amount for x in Commitment.query.filter_by(
                user_id=user.id, active=True, kind="income").all()))

    result = what_if(
        balance, monthly_income, monthly_spend_estimate(eng, today),
        [{"name": g.goal_name or "", "target": float(g.goal_amount or 0),
          "saved": float(g.saved_amount or 0)} for g in goals],
        cut=convert_to_base(num("cut"), cur), extra=convert_to_base(num("extra"), cur),
        delay=whole("delay", 0), horizon=whole("horizon", 6))
    result["warn_texts"] = [t(k) for k in result["warnings"]]
    return result


@app.context_processor
def inject_currency_and_language():
    """Makes `currency_symbol`, `currency_code` and `t()` available in
    EVERY template automatically, with no changes needed to any of the
    individual render_template() calls throughout this file."""
    currency_code, lang_code = get_current_user_settings()
    return {
        "currency_symbol": CURRENCY_SYMBOLS.get(currency_code, "₹"),
        "currency_code": currency_code,
        "current_language": lang_code,
        "t": t,
        "tf": tf,
    }


# =========================
# CLOUDINARY HELPERS
# =========================
# These helpers let old-style local filenames (from before the Cloudinary
# migration) keep working in templates/PDFs while every new upload uses
# full Cloudinary secure_url values. This is what fixes the
# "Internal Server Error" on Vercel: Vercel's filesystem is read-only
# except for /tmp, so anything saved with file.save(local_path) or
# os.remove(local_path) crashes there. Cloudinary removes the need to
# write image files to disk at all.

import tempfile

def cloudinary_public_id_from_url(url):
    """Given a Cloudinary secure_url, recover the public_id needed for destroy()."""
    try:
        after_upload = url.split("/upload/", 1)[1]
        # strip a leading version segment like v1699999999/
        after_upload = re.sub(r"^v[0-9]+/", "", after_upload)
        public_id, _ext = os.path.splitext(after_upload)
        return public_id
    except Exception:
        return None

def delete_cloudinary_image(url):
    """Best-effort delete of a Cloudinary image given its secure_url. Never raises."""
    if not url or not isinstance(url, str) or not url.startswith("http"):
        return
    public_id = cloudinary_public_id_from_url(url)
    if not public_id:
        return
    try:
        cloudinary.uploader.destroy(public_id, resource_type="image")
    except Exception as e:
        print("Cloudinary delete error:", e)

def upload_image_to_cloudinary(file_storage, folder):
    """Uploads a Flask file storage object to Cloudinary and returns the secure_url."""
    filename = str(uuid.uuid4()) + "_" + secure_filename(file_storage.filename)
    upload_result = cloudinary.uploader.upload(
        file_storage,
        public_id=filename.rsplit(".", 1)[0],
        folder=folder,
        resource_type="image"
    )
    return upload_result["secure_url"]

def download_image_to_tempfile(url):
    """Downloads a Cloudinary (or any http) image to a local temp file for
    embedding into a PDF or a backup zip. Returns the local path, or None."""
    try:
        resp = requests.get(url, timeout=15)
        resp.raise_for_status()
        ext = os.path.splitext(url.split("?")[0])[1] or ".jpg"
        fd, tmp_path = tempfile.mkstemp(suffix=ext)
        with os.fdopen(fd, "wb") as f:
            f.write(resp.content)
        return tmp_path
    except Exception as e:
        print("Image download error:", e)
        return None

def get_image_size_bytes(img, local_folder=None):
    """Returns the byte size of an image, whether it's a Cloudinary URL
    (HEAD request) or a legacy local file path. Returns 0 on any failure."""
    try:
        if isinstance(img, str) and img.startswith("http"):
            resp = requests.head(img, timeout=5)
            return int(resp.headers.get("Content-Length", 0))
        else:
            local_path = os.path.join(local_folder or app.config["UPLOAD_FOLDER"], img)
            if os.path.exists(local_path):
                return os.path.getsize(local_path)
    except Exception:
        pass
    return 0


# =========================================================
# STORAGE MONITOR (Cloudinary + Neon) -- admin only
# =========================================================
# Limits for the warning bars. Defaults are the free tiers; override in the
# hosting dashboard (no code change): NEON_STORAGE_LIMIT_MB (free = 512) and
# CLOUDINARY_STORAGE_LIMIT_MB.
NEON_STORAGE_LIMIT_MB = float(os.getenv("NEON_STORAGE_LIMIT_MB", "512"))
CLOUDINARY_STORAGE_LIMIT_MB = float(os.getenv("CLOUDINARY_STORAGE_LIMIT_MB", "25600"))

_cloudinary_inventory_cache = {"data": None, "at": 0}
_PUBLIC_ID_RE = re.compile(r"/upload/(?:v\d+/)?(.+?)(?:\.[A-Za-z0-9]+)?(?:\?.*)?$")


def public_id_from_url(url):
    m = _PUBLIC_ID_RE.search(url or "")
    return m.group(1) if m else (url or "")


def get_cloudinary_inventory(max_pages=6, ttl=300):
    """Lists every image under spendwise/ with ONE Admin-API call per 500
    images (not one HTTP request per image) and caches it for 5 minutes,
    keeping the page fast on Vercel and inside Cloudinary's API rate limit."""
    now = time.time()
    cache = _cloudinary_inventory_cache
    if cache["data"] is not None and now - cache["at"] < ttl:
        return cache["data"]
    result = {"ok": False, "by_pid": {}, "images": 0, "bytes": 0,
              "profile_images": 0, "receipt_images": 0}
    try:
        import cloudinary.api
        cursor = None
        for _ in range(max_pages):
            kwargs = dict(type="upload", resource_type="image", prefix="spendwise/", max_results=500)
            if cursor:
                kwargs["next_cursor"] = cursor
            page = cloudinary.api.resources(**kwargs)
            for r in page.get("resources", []):
                size = int(r.get("bytes") or 0)
                pid = r.get("public_id", "")
                result["by_pid"][pid] = size
                result["images"] += 1
                result["bytes"] += size
                if pid.startswith("spendwise/profile_pics/") or pid.startswith("spendwise/admin_profiles/"):
                    result["profile_images"] += 1
                else:
                    result["receipt_images"] += 1
            cursor = page.get("next_cursor")
            if not cursor:
                break
        result["ok"] = True
    except Exception as e:
        print("Cloudinary inventory failed:", e)
    if result["ok"]:
        cache["data"] = result
        cache["at"] = now
    return result


def get_database_storage_stats():
    """Neon/Postgres size (whole database + the tables that matter); falls
    back to the SQLite file size for local development."""
    from sqlalchemy import text
    stats = {"ok": False, "engine": "postgres" if database_url else "sqlite",
             "total": 0, "users": 0, "expenses": 0, "logs": 0, "other": 0}
    try:
        if database_url:
            def q(sql, **params):
                return int(db.session.execute(text(sql), params).scalar() or 0)
            def rel(name):
                return q("SELECT pg_total_relation_size(to_regclass(:n))", n=name)
            total = q("SELECT pg_database_size(current_database())")
            users = rel('"user"')
            expenses = rel("expense")
            logs = rel("login_history") + rel("user_activity_log")
        else:
            total = users = expenses = logs = 0
            for p in ("instance/expense_tracker.db", "expense_tracker.db"):
                if os.path.exists(p):
                    total = os.path.getsize(p)
                    break
        stats.update(ok=True, total=total, users=users, expenses=expenses, logs=logs,
                     other=max(total - users - expenses - logs, 0))
    except Exception as e:
        db.session.rollback()
        print("Database size lookup failed:", e)
    return stats


def storage_health(used_bytes, limit_mb):
    """Normal / 70% / 85% / 95% warning level for a storage bar."""
    limit = float(limit_mb) * 1024 * 1024
    pct = round(used_bytes / limit * 100, 1) if limit > 0 else 0
    if pct >= 95:
        key, color = "storage_95_used", "#ef4444"
    elif pct >= 85:
        key, color = "storage_85_used", "#f97316"
    elif pct >= 70:
        key, color = "storage_70_used", "#eab308"
    else:
        key, color = "storage_normal", "#22c55e"
    return {"pct": pct, "bar": min(pct, 100), "key": key, "color": color}


@app.template_filter("img_url")
def img_url_filter(value, folder="uploads", default="default.png"):
    """Use in templates instead of url_for('static', filename=...):
    {{ img_value | img_url }}                     -> defaults to uploads/ folder
    {{ user.profile_pic | img_url('profile_pics') }}
    New values are full Cloudinary URLs and are returned as-is; old local
    filenames (from before the migration) still resolve to /static/<folder>/."""
    if not value:
        value = default
    if isinstance(value, str) and (value.startswith("http://") or value.startswith("https://")):
        return value
    return url_for("static", filename=f"{folder}/{value}")

def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if "user_id" not in session:
            return redirect("/")
        return f(*args, **kwargs)
    return wrapper

def admin_required(f):

    @wraps(f)
    def decorated_function(*args, **kwargs):

        if "admin_logged_in" not in session:

            return redirect("/open_admin_panel")

        return f(*args, **kwargs)

    return decorated_function

@app.route("/test")
def test():

    return "TEST WORKING"

# User Table
class User(db.Model):

    id = db.Column(db.Integer, primary_key=True)

    username = db.Column(db.String(50), unique=True, nullable=False)

    email = db.Column(db.String(100), nullable=False)

    password = db.Column(db.String(300), nullable=False)

    security_question = db.Column(db.String(200),nullable=False)

    security_answer = db.Column(db.String(300),nullable=False)

    budget = db.Column(db.Float, default=0)

    income = db.Column(db.Float, default=0)

    created_at = db.Column(ISTDateTime(),default=ist_now)

    two_step_enabled = db.Column(db.Boolean,default=False)

    currency = db.Column(db.String(20),default="INR")
    language = db.Column(db.String(10),default="en")
    country = db.Column(db.String(80))

    profile_pic = db.Column(db.String(300),default="default.png")

    failed_attempts = db.Column(db.Integer,default=0)

    account_locked = db.Column(db.Boolean,default=False)

    lock_time = db.Column(ISTDateTime(),nullable=True)

    is_locked = db.Column(db.Boolean,default=False)

    is_admin = db.Column(db.Boolean,default=False)
    
    admin_password = db.Column(db.String(300))

    admin_security_question = db.Column(db.String(300))

    admin_security_answer = db.Column(db.String(300))

    expenses = db.relationship("Expense",backref="user",lazy=True,cascade="all, delete")


class Budget(db.Model):

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    balance = db.Column(
        db.Float,
        nullable=False
    )

    monthly_budget = db.Column(
        db.Float,
        nullable=False
    )

    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id")
    )

class Expense(db.Model):

    id = db.Column(db.Integer, primary_key=True)

    category = db.Column(db.String(100), nullable=False)

    description = db.Column( db.String(500) )

    amount = db.Column(db.Float, nullable=False)

    date = db.Column(db.Date, nullable=False)

    image = db.Column(db.String(300))
    
    images = db.Column( db.Text)

    user_id = db.Column(db.Integer, db.ForeignKey("user.id"))


class LoginHistory(db.Model):

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id")
    )

    login_time = db.Column(
        ISTDateTime(),
        default=ist_now
    )

    ip_address = db.Column(
        db.String(100)
    )


class UserActivityLog(db.Model):

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    username = db.Column(
        db.String(200)
    )

    email = db.Column(
        db.String(200)
    )

    action = db.Column(
        db.String(100)
    )

    action_time = db.Column(
        ISTDateTime(),
        default=ist_now
    )

    extra_info = db.Column(
        db.String(500)
    )

class AdminProfile(db.Model):

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    profile_pic = db.Column(
        db.String(300)
    )

    # DB-backed admin credentials. These replace rewriting the .env file
    # at runtime: that approach crashed on Vercel's read-only filesystem,
    # didn't persist on Render restarts, and didn't even affect the
    # running process (which always re-read os.getenv(...) fresh). The
    # password is stored hashed, same as regular user passwords.
    panel_password_hash = db.Column(
        db.String(300)
    )

    email = db.Column(
        db.String(200)
    )

    currency = db.Column(
        db.String(20),
        default="INR"
    )

    language = db.Column(
        db.String(10),
        default="en"
    )

    country = db.Column(
        db.String(80)
    )


class ExchangeRateCache(db.Model):
    """One row holding the latest live exchange rates, shared by every
    server instance so a cold start never has to guess."""
    id = db.Column(db.Integer, primary_key=True)
    rates_json = db.Column(db.Text, nullable=False)
    source = db.Column(db.String(80))
    rates_date = db.Column(db.String(40))
    fetched_at = db.Column(ISTDateTime(), default=ist_now)


try:
    with app.app_context():
        ExchangeRateCache.__table__.create(bind=db.engine, checkfirst=True)
except Exception as _e:
    print("ExchangeRateCache table check failed:", _e)


def get_admin_profile():
    """There is only ever one admin, so this fetches (or creates) the
    single AdminProfile row. Storing the picture here instead of in the
    session means it survives server restarts, browser closes, and
    logging in from Render vs Vercel — unlike a session-only value."""
    profile = AdminProfile.query.first()

    if not profile:
        profile = AdminProfile(profile_pic=None)
        db.session.add(profile)
        db.session.commit()

    # One-time bootstrap: the very first time this runs, seed the DB
    # credentials from the ADMIN_PANEL_PASSWORD / ADMIN_EMAIL env vars,
    # so nothing breaks for an existing deploy. After this runs once,
    # the env vars are no longer read for these two values.
    seeded = False

    if not profile.panel_password_hash and os.getenv("ADMIN_PANEL_PASSWORD"):
        profile.panel_password_hash = generate_password_hash(
            os.getenv("ADMIN_PANEL_PASSWORD")
        )
        seeded = True

    if not profile.email and os.getenv("ADMIN_EMAIL"):
        profile.email = os.getenv("ADMIN_EMAIL")
        seeded = True

    if seeded:
        db.session.commit()

    return profile


def check_admin_password(entered_password):
    """Single source of truth for verifying the admin panel password."""
    profile = get_admin_profile()
    if not profile.panel_password_hash:
        return False
    return check_password_hash(profile.panel_password_hash, entered_password or "")

class NotificationSettings(db.Model):

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id"),
        unique=True
    )

    notifications_enabled = db.Column(
        db.Boolean,
        default=True
    )

    budget_alerts = db.Column(
        db.Boolean,
        default=True
    )

    inactivity_alerts = db.Column(
        db.Boolean,
        default=True
    )

    expense_reminders = db.Column(
        db.Boolean,
        default=True
    )


@app.route("/set_budget", methods=["GET", "POST"])
def set_budget():

    if "user_id" not in session:
        return redirect("/")

    budget = Budget.query.filter_by(
        user_id=session["user_id"]
    ).first()

    if request.method == "POST":

        user_currency, _ = get_current_user_settings()

        balance = convert_to_base(
            request.form.get("balance"), user_currency
        )

        monthly_budget = convert_to_base(
            request.form.get("monthly_budget"), user_currency
        )

        if budget:

            budget.balance = balance
            budget.monthly_budget = monthly_budget

        else:

            budget = Budget(
                balance=balance,
                monthly_budget=monthly_budget,
                user_id=session["user_id"]
            )

            db.session.add(budget)

        db.session.commit()

        return redirect("/dashboard")

    return render_template(
        "set_budget.html",
        budget=budget
    )

@app.route("/notifications_settings")
def notifications_settings():

    if "user_id" not in session:

        return redirect("/")

    settings = NotificationSettings.query.filter_by(
        user_id=session["user_id"]
    ).first()

    if not settings:

        settings = NotificationSettings(
            user_id=session["user_id"]
        )

        db.session.add(settings)

        db.session.commit()

    return render_template(

        "notifications_settings.html",

        settings=settings

    )


@app.route("/save_notification_settings", methods=["POST"])
def save_notification_settings():

    if "user_id" not in session:

        return redirect("/")

    user_id = session["user_id"]

    settings = NotificationSettings.query.filter_by(
        user_id=user_id
    ).first()

    if not settings:

        settings = NotificationSettings(
            user_id=user_id
        )

        db.session.add(settings)

    settings.notifications_enabled = (
        True if request.form.get("notifications_enabled")
        else False
    )

    settings.budget_alerts = (
        True if request.form.get("budget_alerts")
        else False
    )

    settings.inactivity_alerts = (
        True if request.form.get("inactivity_alerts")
        else False
    )

    settings.expense_reminders = (
        True if request.form.get("expense_reminders")
        else False
    )

    db.session.commit()

    return redirect("/dashboard")

@app.route("/search_expenses")
def search_expenses():

    if "user_id" not in session:
        return redirect("/")

    return render_template(
        "search_expenses.html"
    )

@app.route(
    "/search/category",
    methods=["GET", "POST"]
)
def search_category():

    if "user_id" not in session:
        return redirect("/")

    expenses = []

    if request.method == "POST":

        category = request.form.get(
            "category"
        )

        expenses = Expense.query.filter(
            Expense.category.ilike(
                f"%{category}%"
            ),
            Expense.user_id == session["user_id"]
        ).all()

    return render_template(
        "search_category.html",
        expenses=expenses
    )
@app.route(
    "/search/date",
    methods=["GET", "POST"]
)
def search_date():

    if "user_id" not in session:
        return redirect("/")

    expenses = []

    if request.method == "POST":

        date_str = request.form.get("date")

        try:
            date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except:
            return "Invalid date"

        expenses = Expense.query.filter_by(
            date=date,
            user_id=session["user_id"]
        ).all()

    return render_template(
        "search_date.html",
        expenses=expenses
    )

@app.route(
    "/search/month",
    methods=["GET", "POST"]
)
def search_month():

    if "user_id" not in session:
        return redirect("/")

    expenses = []

    if request.method == "POST":

        month = request.form.get("month")

        expenses = Expense.query.filter(
                extract('month', Expense.date) == int(month),
                Expense.user_id == session["user_id"]
            ).all()

    return render_template(
        "search_month.html",
        expenses=expenses
    )

@app.route(
    "/search/amount",
    methods=["GET", "POST"]
)
def search_amount():

    if "user_id" not in session:
        return redirect("/")

    expenses = []

    if request.method == "POST":

        cur = get_current_user_settings()[0]
        amount = convert_to_base(request.form.get("amount"), cur)

        # amounts are stored converted + rounded, so match within a
        # tiny tolerance instead of an exact float equality
        tol = convert_to_base(0.01, cur) + 0.01

        expenses = Expense.query.filter(
            Expense.user_id == session["user_id"],
            Expense.amount >= amount - tol,
            Expense.amount <= amount + tol
        ).all()

    return render_template(
        "search_amount.html",
        expenses=expenses
    )

@app.route("/", methods=["GET", "POST"])
def home():

    if request.method == "POST":

        username = request.form.get(
            "username"
        )

        password = request.form.get(
            "password"
        )



        # ===================================
        # SUPER ADMIN LOGIN (.env)
        # ===================================

        admin_username = os.getenv(
            "ADMIN_USERNAME"
        )

        admin_password = os.getenv(
            "ADMIN_PASSWORD"
        )

        if (

            username == admin_username

            and

            password == admin_password

        ):

            session["admin_access"] = True

            session["admin_candidate"] = (
                admin_username
            )

            return redirect(
                "/admin_options"
            )

        # ===================================
        # NORMAL USER LOGIN
        # ===================================

        user = User.query.filter_by(
            username=username
        ).first()

        if user:

            # =========================
            # AUTO UNLOCK AFTER 15 MIN
            # =========================

            if user.account_locked:

                if user.lock_time:

                    unlock_time = (

                        user.lock_time +

                        timedelta(minutes=15)

                    )

                    if ist_now() >= unlock_time:

                        user.account_locked = False

                        user.failed_attempts = 0

                        user.lock_time = None

                        db.session.commit()

                    else:

                        remaining = (

                            unlock_time -

                            ist_now()

                        )

                        minutes_left = (

                            int(

                                remaining.total_seconds() // 60

                            ) + 1

                        )

                        return f"""

                        <h2 style='
                            color:red;
                            text-align:center;
                            margin-top:50px;
                        '>

                        Account Locked 🔒

                        <br><br>

                        Try again after
                        {minutes_left} minute(s)

                        </h2>

                        """

            # =========================
            # PASSWORD CHECK
            # =========================

            if check_password_hash(

                user.password,

                password

            ):

                user.failed_attempts = 0

                user.account_locked = False

                user.lock_time = None

                db.session.commit()

                # =========================
                # TWO STEP LOGIN
                # =========================

                if user.two_step_enabled:

                    otp = random.randint(
                        100000,
                        999999
                    )

                    session["login_otp"] = str(
                        otp
                    )

                    session["temp_user_id"] = (
                        user.id
                    )
                    

                    send_otp_email(user.email, otp)

                    return redirect(
                        "/verify_login_otp"
                    )

                # =========================
                # NORMAL LOGIN SUCCESS
                # =========================

                session["user_id"] = (
                    user.id
                )

                session["username"] = (
                    user.username
                )

                history = LoginHistory(
                    user_id=user.id,
                    ip_address=request.remote_addr,
                    login_time=ist_now()
                )

                db.session.add(history)
                db.session.commit()

                return redirect(
                    "/dashboard"
                )

            else:

                # =========================
                # WRONG PASSWORD
                # =========================

                user.failed_attempts += 1

                if user.failed_attempts >= 5:

                    activity = UserActivityLog(

                        username=user.username,

                        email=user.email,

                        action="ACCOUNT BLOCKED",

                        extra_info="Too many wrong password Attempts"
                    )

                    db.session.add(activity)

                    db.session.commit()
                    

                    user.account_locked = True

                    user.lock_time =ist_now()

                    db.session.commit()

                    return """

                    <h2 style='
                        color:red;
                        text-align:center;
                        margin-top:50px;
                    '>

                    Account Locked 🔒

                    <br><br>

                    Too many wrong attempts.

                    Try again after 15 minutes.

                    </h2>

                    """

                db.session.commit()

                remaining = (
                    5 - user.failed_attempts
                )

                return f"""

                <h2 style='
                    color:orange;
                    text-align:center;
                    margin-top:50px;
                '>

                Wrong Password ❌

                <br><br>

                Attempts Left:
                {remaining}

                </h2>

                """

        else:

            return """

            <h2 style='
                color:red;
                text-align:center;
                margin-top:50px;
            '>

            Invalid Username ❌

            </h2>

            """

    return render_template(
        "login.html"
    )

@app.route(
    "/verify_login_otp",
    methods=["GET", "POST"]
)
def verify_login_otp():

    if request.method == "POST":

        entered_otp = request.form.get(
            "otp"
        )

        real_otp = session.get(
            "login_otp"
        )

        if entered_otp == real_otp:

            user = User.query.get(
                session["temp_user_id"]
            )

            session["user_id"] = user.id
            session["username"] = user.username

            session.pop("login_otp", None)
            session.pop("temp_user_id", None)

            flash(
                "Login Successful ✅",
                "success"
            )

            return redirect("/dashboard")

        else:

            flash(
                "Wrong OTP ❌",
                "danger"
            )

    return render_template(
        "verify_login_otp.html"
    )

@app.route("/signup", methods=["GET", "POST"])
def signup():

    if request.method == "POST":

        username = request.form.get(
            "username"
        )

        email = request.form.get(
            "email"
        )

        password = generate_password_hash(
            request.form.get("password")
        )

        budget = float(
            request.form.get("budget", 0)
        )

        income = float(
            request.form.get("income", 0)
        )

        security_question = request.form.get(
            "security_question"
        )

        security_answer = generate_password_hash(

            request.form.get(
                "security_answer"
            ).strip().lower()

        )

        # =========================
        # CHECK EXISTING USER
        # =========================

        existing_user = User.query.filter_by(
            username=username
        ).first()

        if existing_user:

            return """
            <h2 style='
                color:red;
                text-align:center;
                margin-top:50px;
            '>

            User already exists ❌

            <br><br>

            <a href='/signup'>

                Back

            </a>

            </h2>
            """

        # =========================
        # CREATE NORMAL USER
        # =========================

        new_user = User(

            username=username,

            email=email,

            password=password,

            budget=budget,

            income=income,

            security_question=
            security_question,

            security_answer=
            security_answer

        )

        db.session.add(new_user)

        activity = UserActivityLog(

            username=username,

            email=email,

            action="ACCOUNT CREATED",

            extra_info="New user account created"
        )

        db.session.add(activity)

        db.session.commit()

        return redirect("/")

    return render_template(
        "signup.html"
    )

@app.route("/upload_profile_pic",methods=["POST"])
@login_required
def upload_profile_pic():

    user = User.query.get(
        session["user_id"]
    )

    file = request.files.get(
        "profile_pic"
    )

    if file and file.filename != "" and allowed_file(file.filename):

        old_pic = user.profile_pic

        profile_url = upload_image_to_cloudinary(
            file, folder="spendwise/profile_pics"
        )

        user.profile_pic = profile_url

        # clean up the previous Cloudinary picture, if any
        delete_cloudinary_image(old_pic)

        db.session.commit()

        flash(
            "Profile picture updated ✅",
            "success"
        )

    elif file and file.filename != "":

        flash(
            "Only PNG/JPG/JPEG images are allowed ❌",
            "error"
        )

    return redirect("/dashboard")
        
@app.route("/delete_profile_pic")
@login_required
def delete_profile_pic():

    user = User.query.get(
        session["user_id"]
    )

    delete_cloudinary_image(user.profile_pic)

    user.profile_pic = "default.png"

    db.session.commit()

    flash(
        "Profile picture removed 🗑️",
        "warning"
    )

    return redirect("/dashboard")

@app.route(
    "/recover_by_security/<int:user_id>",
    methods=["POST"]
)
def recover_by_security(user_id):

    user = User.query.get(user_id)

    entered_answer = request.form.get(
        "security_answer"
    ).strip().lower()

    if check_password_hash(

        user.security_answer,

        entered_answer

    ):

        session["reset_user_id"] = user.id

        return redirect("/reset_password")

    else:

        flash("Wrong Security Answer")

        return redirect("/forgot_password")

@app.route(
    "/recover_by_email",
    methods=["GET", "POST"]
)
def recover_by_email():

    error = None

    success = None

    if request.method == "POST":

        # STEP 1

        if "step" not in request.form:

            email = request.form.get(
                "email"
            )

            user = User.query.filter_by(
                email=email
            ).first()

            if user:

                current_time = time.time()

                last_otp_time = session.get(
                    "otp_time"
                )

                if last_otp_time:

                    remaining = max(0, 60 - int(current_time - last_otp_time))
                    if remaining > 0:

                        error = (
                            f"Wait {remaining} seconds before requesting another OTP"
                        )

                        return render_template(

                            "recover_by_email.html",

                            error=error
                        )

                otp = str(
                    random.randint(100000, 999999)
                )

                session["otp"] = otp

                session["reset_email"] = email

                session["otp_time"] = current_time
                send_otp_email(user.email, otp)
                return render_template(

                    "recover_by_email.html",

                    step=2
                )

            else:

                error = "Email not found"

        # STEP 2

        else:

            otp = request.form.get("otp")

            new_password = request.form.get(
                "new_password"
            )

            saved_otp = session.get("otp")

            otp_time = session.get("otp_time")

            current_time = time.time()

            if not otp_time:
                error = "OTP session expired"

            elif current_time - otp_time > 600:
                error = "OTP Expired"

            elif otp == saved_otp:

                email = session.get(
                    "reset_email"
                )

                user = User.query.filter_by(
                    email=email
                ).first()

                user.password = generate_password_hash(new_password)

                activity = UserActivityLog(

                    username=user.username,

                    email=user.email,

                    action="PASSWORD RESET",

                    extra_info="User reset account password"
                )

                db.session.add(activity)
                
                db.session.commit()

                session.pop("otp", None)

                session.pop(
                    "reset_email",
                    None
                )

                success = (
                    "Password Reset Successful"
                )

                

            else:

                error = "Invalid OTP"

    return render_template(

        "recover_by_email.html",

        error=error,

        success=success
    )

@app.route("/current_balance")
def current_balance():

    if "user_id" not in session:
        return redirect("/")

    user = User.query.get(
        session["user_id"]
    )

    expenses = Expense.query.filter_by(
        user_id=session["user_id"]
    ).all()

    total_expense = 0

    total_expense = sum(exp.amount for exp in expenses)

    balance = user.income - total_expense

    return render_template(

        "current_balance.html",

        balance=balance
    )

@app.route("/dashboard")
@login_required
def dashboard():

    user = User.query.get(
    session["user_id"]
)

    expenses = Expense.query.filter_by(
        user_id=session["user_id"]
    ).all()

    total_expense = 0

    for expense in expenses:

        total_expense += expense.amount
    remaining_budget = user.budget - total_expense
    current_balance = user.income - total_expense

    budget = Budget.query.filter_by(
    user_id=session["user_id"]
    ).first()

    if budget:

        total_balance = (budget.balance - total_expense)
        monthly_budget = (budget.monthly_budget)
    
    else:

        total_balance = 0
        monthly_budget = 0

    total_savings = total_balance

    chart_data = build_chart_data(expenses, request.args.get("month"))

    period = chart_data["selected_month"]
    period_amounts = [
        e.amount for e in expenses
        if period == "all" or str(e.date)[:7] == period
    ]
    chart_data["highest_amount"] = max(period_amounts, default=0)
    chart_data["average_amount"] = (
        sum(period_amounts) / len(period_amounts) if period_amounts else 0
    )
    chart_data["recent"] = sorted(
        expenses, key=lambda e: (e.date, e.id), reverse=True
    )[:5]

    return render_template(
        "dashboard.html",
        user=user,
        total_expense=total_expense,
        total_balance=total_balance,
        total_savings=total_savings,
        username=session["username"],
        balance=current_balance,
        budget=remaining_budget,
        **chart_data
    )


@app.route("/account_details")
@login_required
def account_details():

    user = User.query.get(session["user_id"])

    expenses = Expense.query.filter_by(
        user_id=session["user_id"]
    ).all()

    total_spending = sum(
        expense.amount for expense in expenses
    )

    current_balance = user.income - total_spending

    login_history = LoginHistory.query.filter_by(
        user_id=user.id
    ).order_by(
        LoginHistory.login_time.desc()
    ).all()

    return render_template(
        "account_details.html",
        user=user,
        current_balance=current_balance,
        login_history=login_history
    )

@app.route("/add_expense", methods=["GET", "POST"])
@login_required
def add_expense():

    if request.method == "POST":

        category = request.form["category"]

        description = request.form["description"]

        amount_str = request.form.get("amount")

        try:
            amount = convert_to_base(
                float(amount_str), get_current_user_settings()[0]
            )
        except:
            flash("Invalid amount")
            return redirect("/add_expense")

        expense_date = datetime.strptime(
            request.form["date"],
            "%Y-%m-%d"
        ).date()

        uploaded_files = request.files.getlist(
            "images"
        )

        image_list = []

        for file in uploaded_files:

            if file and allowed_file(file.filename):

                image_url = upload_image_to_cloudinary(
                    file, folder="spendwise/expenses"
                )

                image_list.append(image_url)

        expense = Expense(

            category=category,

            description=description,

            amount=amount,

            date=expense_date,

            image=image_list[0]
            if image_list else None,

            images=json.dumps(
                image_list
            ),

            user_id=session["user_id"]
        )

        db.session.add(expense)

        db.session.commit()

        flash(
            "Expense Added Successfully!"
        )

        return redirect("/dashboard")

    return render_template(
        "add_expense.html"
    )

@app.route("/logout")
def logout():

    session.clear()

    return redirect("/")

@app.route("/expense_management")
@login_required
def expense_management():

    return render_template(
        "expense_management.html"
    )

@app.route("/edit_expense_list")
@login_required
def edit_expense_list():

    expenses = Expense.query.filter_by(
        user_id=session["user_id"]
    ).all()

    return render_template(
        "edit_expense_list.html",
        expenses=expenses
    )

@app.route("/edit_expense/<int:id>", methods=["GET", "POST"])
@login_required
def edit_expense(id):

    expense = Expense.query.get_or_404(id)

    if expense.user_id != session["user_id"]:
        return redirect("/dashboard")

    # Load existing images safely
    existing_images = []
    if expense.images:
        try:
            existing_images = json.loads(expense.images)
        except:
            existing_images = []

    if request.method == "POST":

        expense.category = request.form["category"]
        expense.description = request.form["description"]
        expense.amount = convert_to_base(
            request.form["amount"], get_current_user_settings()[0]
        )
        expense.date = datetime.strptime(
            request.form["date"], "%Y-%m-%d"
        ).date()

        # REMOVE SELECTED IMAGES
        remove_images = request.form.getlist("remove_images")

        for img in remove_images:
            if img in existing_images:
                existing_images.remove(img)

                if img.startswith("http"):
                    # Cloudinary-hosted image
                    delete_cloudinary_image(img)
                else:
                    # legacy local file (pre-Cloudinary)
                    img_path = os.path.join(
                        app.config["UPLOAD_FOLDER"], img
                    )
                    if os.path.exists(img_path):
                        os.remove(img_path)

        # ADD NEW IMAGES
        new_files = request.files.getlist("new_images")

        for file in new_files:
            if file and allowed_file(file.filename):
                image_url = upload_image_to_cloudinary(
                    file, folder="spendwise/expenses"
                )
                existing_images.append(image_url)

        # ✅ IMPORTANT FIX
        expense.images = json.dumps(existing_images)

        # optional: keep first image for preview
        expense.image = existing_images[0] if existing_images else None

        db.session.commit()

        flash("Expense Updated Successfully!")
        return redirect("/edit_expense_list")

    return render_template(
        "edit_expense.html",
        expense=expense,
        image_list=existing_images
    )

@app.route("/delete_expense_list")
@login_required
def delete_expense_list():

    expenses = Expense.query.filter_by(
        user_id=session["user_id"]
    ).all()

    return render_template(
        "delete_expense_list.html",
        expenses=expenses
    )

@app.route("/delete_expense/<int:id>")
@login_required
def delete_expense(id):

    expense = Expense.query.filter_by(
        id=id,
        user_id=session["user_id"]
    ).first()

    if not expense:
        return "Expense not found"

    # delete all images properly
    if expense.images:
        try:
            image_list = json.loads(expense.images)

            for img in image_list:
                if img.startswith("http"):
                    delete_cloudinary_image(img)
                else:
                    img_path = os.path.join(app.config["UPLOAD_FOLDER"], img)
                    if os.path.exists(img_path):
                        os.remove(img_path)

        except Exception as e:
            print("Image delete error:", e)

    db.session.delete(expense)
    db.session.commit()

    return redirect("/delete_expense_list")

@app.route("/analytics")
@login_required
def analytics():

    expenses = Expense.query.filter_by(
        user_id=session["user_id"]
    ).all()

    category_totals = {}

    for expense in expenses:

        if expense.category in category_totals:

            category_totals[
                expense.category
            ] += expense.amount

        else:

            category_totals[
                expense.category
            ] = expense.amount

    labels = list(category_totals.keys())

    amounts = list(category_totals.values())

    plt.figure(figsize=(8, 8))

    colors = ["#1f77b4",
              "#d62728",
              "#ff7f0e",
              "#2ca02c",
              "#4a90e2",
              "#50e3c2",
              "#f5a623",
              "#e2849e",
              "#2b5c8f",
              "#4682b4",
              "#00a896",
              "#028090",
              "#ff007f",
              "#00f5ff",
              "#7fff00",
              "#e066ff",
              "#ff4500",
              "#ff8c00",
              "#ffd700",
              "#ff1493",
              "#00bfff",
              "#00fa9a",
              "#00ffff",
              "#1e90ff",
              "#ff3366",
              "#33ccff",
              "#33cc66",
              "#ffcc00"]

    plt.pie(

        amounts,

        labels=labels,

        autopct='%1.1f%%',

        colors=colors
    )

    plt.title("Expense Distribution")

    chart_path = os.path.join(

        "static",

        chart_path = f"expense_charts_{session['user_id']}_{time.time()}.png"
        )

    plt.savefig(chart_path)

    plt.clf()

    plt.close()

    return render_template(
        "analytics.html", chart_url=chart_path
    )

@app.template_filter("from_json")
def from_json(value):

    try:
        return json.loads(value)
    except:
        return []

@app.route("/forgot_password", methods=["GET", "POST"])
def forgot_password():

    if request.method == "POST":

        username = request.form.get("username")

        email = request.form.get("email")

        user = User.query.filter_by(

            username=username,

            email=email

        ).first()

        if not user:

            flash("Invalid Username or Email")

            return redirect("/forgot_password")

        otp = random.randint(100000, 999999)

        session["reset_otp"] = str(otp)

        session["reset_user_id"] = user.id

        session["otp_time"] = time.time()

        sent = send_otp_email(user.email, otp)

        if sent:
            flash("OTP sent successfully")
            return redirect("/verify_reset_otp")
        else:
            flash("Failed to send OTP. Please try again.")
            return redirect("/forgot_password")

    return render_template("forgot_password.html")


@app.route("/verify_reset_otp", methods=["GET", "POST"])
def verify_reset_otp():

    if request.method == "POST":

        entered_otp = request.form.get("otp")
        real_otp = session.get("reset_otp")

        if time.time() - session.get("otp_time", 0) > 600:

            session.pop("reset_otp", None)
            session.pop("otp_time", None)
            session.pop("reset_user_id", None)

            flash("OTP has expired. Please request a new OTP.")
            return redirect("/forgot_password")

        if entered_otp == real_otp:

            session.pop("reset_otp", None)
            session.pop("otp_time", None)

            return redirect("/reset_password")

        else:

            flash("Wrong OTP")

    return render_template("verify_reset_otp.html")

@app.route(
    "/reset_password",
    methods=["GET", "POST"]
)
def reset_password():

    if "reset_user_id" not in session:

        return redirect("/forgot_password")

    user = User.query.get(

        session["reset_user_id"]

    )

    if request.method == "POST":

        new_password = request.form.get(
            "new_password"
        )

        confirm_password = request.form.get(
            "confirm_password"
        )

        if new_password != confirm_password:

            flash("Passwords do not match")

            return redirect("/reset_password")

        user.password = generate_password_hash(
            new_password
        )

        db.session.commit()

        session.pop("reset_user_id", None)

        flash("Password Reset Successful")

        activity = UserActivityLog(

        username=user.username,

        email=user.email,

        action="PASSWORD RESET",

        extra_info="User reset accont password"
    )

        db.session.add(activity)

        db.session.commit()

        return redirect("/")

    return render_template(
        "reset_password.html"
    )

@app.route(
    "/security_question_search",
    methods=["POST"]
)
def security_question_search():

    username = request.form.get("username")

    user = User.query.filter_by(

        username=username

    ).first()

    if not user:

        flash("Username not found")

        return redirect("/forgot_password")

    return render_template(

        "recover_by_security.html",

        user=user

    )

@app.route(
    "/forgot_username",
    methods=["GET", "POST"]
)
def forgot_username():

    usernames = []

    if request.method == "POST":

        email = request.form.get("email")

        users = User.query.filter_by(
            email=email
        ).all()

        for user in users:

            usernames.append(
                user.username
            )

    return render_template(

        "forgot_username.html",

        usernames=usernames
    )

@app.route("/view_analyze")
def view_analyze():

    if "user_id" not in session:
        return redirect("/")

    return render_template(
        "view_analyze.html"
    )

@app.route("/analytics_menu")
def analytics_menu():

    if "user_id" not in session:
        return redirect("/")

    return render_template(
        "analytics_menu.html"
    )

def build_chart_data(expenses, requested_month):
    """Monthly trend + category totals for the dashboard charts."""

    # ---------------------------------------------------------
    # CHART DATA
    # ---------------------------------------------------------
    # The old version combined every expense into one category
    # chart. That is fine for a small dataset, but becomes hard
    # to read when expenses span many months.
    #
    # New behavior:
    # 1. Monthly trend = one value per month (never one point
    #    per transaction).
    # 2. Category charts = only the selected month.
    # 3. "All Time" is available when the user wants the full
    #    history.
    # ---------------------------------------------------------

    monthly_totals = {}
    monthly_category_totals = {}

    for expense in expenses:
        if not expense.date:
            continue

        expense_date = str(expense.date)
        month_key = expense_date[:7]  # YYYY-MM

        if len(month_key) != 7:
            continue

        monthly_totals[month_key] = (
            monthly_totals.get(month_key, 0) + float(expense.amount or 0)
        )

        if month_key not in monthly_category_totals:
            monthly_category_totals[month_key] = {}

        category = expense.category or "Uncategorized"

        monthly_category_totals[month_key][category] = (
            monthly_category_totals[month_key].get(category, 0)
            + float(expense.amount or 0)
        )

    # Sort months chronologically.
    available_months = sorted(monthly_totals.keys())

    # Default to the latest month so a large history does not
    # immediately produce an unreadable category chart.
    requested_month = (requested_month or "").strip()

    if requested_month == "all":
        selected_month = "all"
    elif requested_month in available_months:
        selected_month = requested_month
    elif available_months:
        selected_month = available_months[-1]
    else:
        selected_month = "all"

    # Monthly trend data.
    months = available_months
    monthly_amounts = [
        round(monthly_totals[month], 2)
        for month in months
    ]

    # Category data for selected month / all-time.
    if selected_month == "all":
        category_totals = {}

        for month_data in monthly_category_totals.values():
            for category, amount in month_data.items():
                category_totals[category] = (
                    category_totals.get(category, 0) + amount
                )
    else:
        category_totals = monthly_category_totals.get(
            selected_month,
            {}
        )

    categories = list(category_totals.keys())
    amounts = [
        round(category_totals[category], 2)
        for category in categories
    ]

    selected_total = round(sum(amounts), 2)

    # Number of transactions in the selected period.
    if selected_month == "all":
        selected_transaction_count = len(expenses)
    else:
        selected_transaction_count = sum(
            1
            for expense in expenses
            if expense.date
            and str(expense.date)[:7] == selected_month
        )

    # Human-readable month labels for the UI.
    month_labels = []

    for month in months:
        try:
            month_labels.append(
                datetime.strptime(
                    month,
                    "%Y-%m"
                ).strftime("%b %Y")
            )
        except ValueError:
            month_labels.append(month)

    return dict(
        categories=categories,
        amounts=amounts,
        months=months,
        month_labels=month_labels,
        monthly_amounts=monthly_amounts,
        available_months=available_months,
        selected_month=selected_month,
        selected_total=selected_total,
        selected_transaction_count=selected_transaction_count,
    )


# Charts now live on the dashboard. This keeps old bookmarks/links working.
@app.route("/expense_charts")
@login_required
def expense_charts():
    return redirect(url_for("dashboard", month=request.args.get("month")))


@app.route("/expense_statistics")
def expense_statistics():

    if "user_id" not in session:
        return redirect("/")

    expenses = Expense.query.filter_by(
        user_id=session["user_id"]
    ).all()

    total_expense = 0

    highest = 0

    lowest = 0

    average = 0

    total_categories = 0

    categories = set()

    if expenses:

        amounts = []

        for expense in expenses:

            total_expense += expense.amount

            amounts.append(
                expense.amount
            )

            categories.add(
                expense.category
            )

        highest = max(amounts)

        lowest = min(amounts)

        average = round(
            total_expense / len(expenses),
            2
        )

        total_categories = len(
            categories
        )

    return render_template(

        "expense_statistics.html",
        change=_safe_change_view(expenses),

        total_expense=total_expense,

        highest=highest,

        lowest=lowest,

        average=average,

        total_categories=total_categories,

        total_transactions=len(expenses)
    )

@app.route("/expense_predictions")
@login_required
def expense_predictions():

    expenses = Expense.query.filter_by(
        user_id=session["user_id"]
    ).order_by(
        Expense.date.asc()
    ).all()

    # ------------------------------------------
    # Basic statistics
    # ------------------------------------------

    total_expense = sum(
        float(expense.amount or 0)
        for expense in expenses
    )

    total_transactions = len(expenses)

    average = (
        total_expense / total_transactions
        if total_transactions > 0
        else 0
    )

    # ------------------------------------------
    # Machine Learning forecast
    # ------------------------------------------

    try:
        forecast = predict_future_spending(
            expenses,
            future_days=30
        )
    except Exception as e:
        print("ML FORECAST ERROR:", e)
        forecast = {
            "success": False,
            "predicted_total": 0.0,
            "daily_predictions": [],
            "message": (
                "ML forecasting is temporarily unavailable."
            )
        }

    if forecast.get("success"):

        prediction = float(
            forecast.get("predicted_total", 0)
        )

        trend = "ML Forecast Available"

    else:

        prediction = 0.0
        trend = "Not Enough Data"

    forecast_message = forecast.get(
        "message",
        "No forecast message available."
    )

    return render_template(
        "expense_predictions.html",
        dq=_safe_quality_view(expenses),
        average=round(average, 2),
        prediction=round(prediction, 2),
        trend=trend,
        total_expense=round(total_expense, 2),
        forecast_message=forecast_message,
        forecast_success=forecast.get(
            "success",
            False
        ),
        daily_predictions=forecast.get(
            "daily_predictions",
            []
        )
    )


@app.route("/ai_insights")
@login_required
def ai_insights():

    user = User.query.get(
        session["user_id"]
    )

    if not user:
        return redirect("/")

    expenses = Expense.query.filter_by(
        user_id=session["user_id"]
    ).order_by(
        Expense.date.asc()
    ).all()

    # ------------------------------------------
    # Total spending
    # ------------------------------------------

    total_expense = sum(
        float(expense.amount or 0)
        for expense in expenses
    )

    # ------------------------------------------
    # Category-wise spending
    # ------------------------------------------

    category_totals = {}

    for expense in expenses:

        category = expense.category or "Other"

        category_totals[category] = (
            category_totals.get(category, 0.0)
            + float(expense.amount or 0)
        )

    highest_category = "None"
    highest_amount = 0.0

    if category_totals:

        highest_category = max(
            category_totals,
            key=category_totals.get
        )

        highest_amount = category_totals[
            highest_category
        ]

    # ------------------------------------------
    # Machine Learning forecast
    # ------------------------------------------

    try:
        forecast = predict_future_spending(
            expenses,
            future_days=30
        )
    except Exception as e:
        print("ML FORECAST ERROR:", e)
        forecast = {
            "success": False,
            "predicted_total": 0.0,
            "daily_predictions": [],
            "message": (
                "ML forecasting is temporarily unavailable."
            )
        }

    predicted_total = (
        float(forecast.get("predicted_total", 0))
        if forecast.get("success")
        else None
    )

    # ------------------------------------------
    # Machine Learning anomaly detection
    # ------------------------------------------

    try:
        anomaly_result = detect_anomalies(
            expenses
        )
    except Exception as e:
        print("ML ANOMALY ERROR:", e)
        anomaly_result = {
            "success": False,
            "anomalies": [],
            "count": 0,
            "message": (
                "ML anomaly detection is temporarily unavailable."
            )
        }

    anomalies = anomaly_result.get(
        "anomalies",
        []
    )

    # ---- explainable anomalies: WHY each expense was flagged ----
    pattern_alerts = []
    try:
        eng_rows = _eng_expenses(expenses)
        explained = explain_anomalies(
            eng_rows, flagged_ids={a.get("id") for a in anomalies})
        for a in anomalies:
            item = explained.get(a.get("id"))
            a["why"] = _localize_reasons(item["reasons"]) if item else []
        pattern_alerts = _localize_reasons(
            category_month_alerts(eng_rows, ist_now().date()))
    except Exception as e:
        print("ANOMALY EXPLAIN ERROR:", e)

    # ------------------------------------------
    # AI recommendation layer
    # ------------------------------------------

    try:
        advice = generate_financial_recommendation(
            user=user,
            expenses=expenses,
            forecast=forecast,
            anomalies=anomalies
        )

    except Exception as e:

        print("AI ERROR:", e)

        advice = (
            "AI recommendations are temporarily "
            "unavailable. Please check the AI service "
            "configuration and try again."
        )

    return render_template(
        "ai_insights.html",
        pattern_alerts=pattern_alerts,

        total_expense=round(
            total_expense,
            2
        ),

        highest_category=highest_category,

        highest_amount=round(
            highest_amount,
            2
        ),

        insight=(
            "AI analysis based on your actual spending "
            "behaviour, combined with machine-learning "
            "forecasting and anomaly detection."
        ),

        advice=advice,

        predicted_total=predicted_total,

        anomalies=anomalies,

        anomaly_count=len(anomalies),

        forecast_success=forecast.get(
            "success",
            False
        ),

        forecast_message=forecast.get(
            "message",
            ""
        ),

        anomaly_success=anomaly_result.get(
            "success",
            False
        ),

        anomaly_message=anomaly_result.get(
            "message",
            ""
        )
    )

@app.route("/budget_warnings")
def budget_warnings():

    if "user_id" not in session:
        return redirect("/")

    user = User.query.get(
        session["user_id"]
    )

    expenses = Expense.query.filter_by(
        user_id=session["user_id"]
    ).all()

    total_expense = 0

    for expense in expenses:

        total_expense += expense.amount

    remaining = user.budget - total_expense

    status = ""

    warning = ""

    if total_expense > user.budget:

        status = "Budget Exceeded"

        warning = (
            "Warning! You have crossed your monthly budget."
        )

    elif remaining < user.budget * 0.2:

        status = "Budget Near Limit"

        warning = (
            "Careful! Your remaining budget is very low."
        )

    else:

        status = "Budget Safe"

        warning = (
            "Great! Your spending is under control."
        )

    return render_template(

        "budget_warnings.html",

        budget=user.budget,

        total_expense=total_expense,

        remaining=remaining,

        status=status,

        warning=warning
    )

@app.route("/all_expenses")
def all_expenses():

    if "user_id" not in session:
        return redirect("/")

    expenses = Expense.query.filter_by(
        user_id=session.get("user_id")
    ).all()

    return render_template(
        "all_expenses.html",
        expenses=expenses
    )

@app.route("/category_spending")
def category_spending():

    if "user_id" not in session:
        return redirect("/")

    expenses = Expense.query.filter_by(
        user_id=session.get("user_id")
    ).all()

    category_totals = {}

    for expense in expenses:

        if expense.category in category_totals:

            category_totals[
                expense.category
            ] += expense.amount

        else:

            category_totals[
                expense.category
            ] = expense.amount

    return render_template(

        "category_spending.html",

        category_totals=category_totals
    )
@app.route("/filter_expenses")
def filter_expenses():

    if "user_id" not in session:
        return redirect("/")

    expenses = Expense.query.filter_by(
        user_id=session.get("user_id")
    ).all()

    return render_template(
        "filter_expenses.html",
        expenses=expenses
    )

@app.route("/sort_expenses")
def sort_expenses():

    if "user_id" not in session:
        return redirect("/")

    highest = Expense.query.filter_by(
        user_id=session.get("user_id")
    ).order_by(
        Expense.amount.desc()
    ).all()

    lowest = Expense.query.filter_by(
        user_id=session.get("user_id")
    ).order_by(
        Expense.amount.asc()
    ).all()

    return render_template(

        "sort_expenses.html",

        highest=highest,

        lowest=lowest
    )

@app.route("/monthly_report")
@login_required
def monthly_report():

    user_id = session["user_id"]

    expenses = Expense.query.filter_by(
        user_id=user_id
    ).all()

    current_year = ist_now().year
    current_month = ist_now().month

    monthly_expenses = []

    total_monthly = 0

    for expense in expenses:

        if (
            expense.date.year == current_year
            and
            expense.date.month == current_month
        ):

            monthly_expenses.append(expense)

            total_monthly += float(expense.amount)

    print(total_monthly)

    return render_template(
        "monthly_report.html",
        expenses=monthly_expenses,
        total_monthly=total_monthly
    )

@app.route("/expense_gallery")
def expense_gallery():

    if "user_id" not in session:
        return redirect("/")

    expenses = Expense.query.filter_by(
        user_id=session.get("user_id")
    ).all()

    return render_template(

        "expense_gallery.html",

        expenses=expenses
    )

@app.route("/money_budget")
def money_budget():

    return render_template(
        "money_budget.html"
    )

@app.route("/total_spending")
@login_required
def total_spending():

    user_id = session["user_id"]

    expenses = Expense.query.filter_by(
        user_id=user_id
    ).all()

    total = 0

    for expense in expenses:

        total += float(expense.amount)

    return render_template(
        "total_spending.html",
        total=total,
        expenses=expenses
    )

@app.route("/add_income", methods=["GET", "POST"])
def add_income():

    if "user_id" not in session:
        return redirect("/")

    if request.method == "POST":

        user = User.query.get(
            session["user_id"]
        )

        income = convert_to_base(
            request.form["income"], user.currency or "INR"
        )

        user.income += income

        db.session.commit()

        return redirect("/dashboard")

    return render_template(
        "add_income.html"
    )

@app.route(
    "/edit_budget",
    methods=["GET", "POST"]
)
def edit_budget():

    if "user_id" not in session:
        return redirect("/")

    user = User.query.get(
        session["user_id"]
    )

    if request.method == "POST":

        user.budget = convert_to_base(
            request.form["budget"], user.currency or "INR"
        )

        db.session.commit()

        return redirect(
            "/money_budget"
        )

    return render_template(
        "edit_budget.html"
    )

class SavingsGoal(db.Model):

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id")
    )

    goal_name = db.Column(
        db.String(100)
    )

    goal_amount = db.Column(
        db.Float
    )

    saved_amount = db.Column(
        db.Float,
        default=0
    )

# =========================================================
# FINANCIAL COMMITMENTS CALENDAR (rent, bills, EMI, subscriptions, income)
# =========================================================
COMMITMENT_KIND_KEYS = {k: "commit_kind_" + k for k in COMMITMENT_KINDS}


class Commitment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False, index=True)
    title = db.Column(db.String(120), nullable=False)
    kind = db.Column(db.String(20), nullable=False)
    amount = db.Column(db.Float, nullable=False)       # stored in INR like every amount
    day_of_month = db.Column(db.Integer, nullable=False)
    active = db.Column(db.Boolean, default=True)
    created_at = db.Column(ISTDateTime(), default=ist_now)


try:
    with app.app_context():
        Commitment.__table__.create(bind=db.engine, checkfirst=True)
except Exception as _e:
    print("Commitment table check failed:", _e)


@app.route("/commitments")
@login_required
def commitments():
    user = User.query.get(session["user_id"])
    today = ist_now().date()
    try:
        year = int(request.args.get("y", today.year))
        month = int(request.args.get("m", today.month))
    except ValueError:
        year, month = today.year, today.month
    if not (1 <= month <= 12) or not (today.year - 1 <= year <= today.year + 2):
        year, month = today.year, today.month

    rows = Commitment.query.filter_by(user_id=user.id).order_by(
        Commitment.day_of_month.asc(), Commitment.id.asc()).all()
    items = [{"id": r.id, "title": r.title, "kind": r.kind, "amount": float(r.amount),
              "day": r.day_of_month, "active": bool(r.active)} for r in rows]

    eng = _eng_expenses(Expense.query.filter_by(user_id=user.id).all())
    balance = float(user.income or 0) - sum(e["amount"] for e in eng)
    daily = average_daily_spend(eng, today)

    cal = build_calendar(items, balance, year, month, today, daily)
    safe = safe_to_spend(items, balance, today, daily)
    prev_y, prev_m = (year - 1, 12) if month == 1 else (year, month - 1)
    next_y, next_m = (year + 1, 1) if month == 12 else (year, month + 1)

    return render_template(
        "commitments.html",
        items=items, cal=cal, safe=safe, balance=balance, daily=daily,
        kinds=[(k, COMMITMENT_KIND_KEYS[k]) for k in COMMITMENT_KINDS],
        kind_keys=COMMITMENT_KIND_KEYS,
        prev=(prev_y, prev_m), nxt=(next_y, next_m)
    )


@app.route("/commitments/add", methods=["POST"])
@login_required
def add_commitment():
    title = (request.form.get("title") or "").strip()[:120]
    kind = request.form.get("kind")
    try:
        amount = float(request.form.get("amount") or 0)
        day = int(request.form.get("day") or 0)
    except ValueError:
        amount, day = 0, 0
    if (not title or kind not in COMMITMENT_KINDS or not (0 < amount < 1e12)
            or not (1 <= day <= 31)):
        flash(t("commit_invalid"), "danger")
        return redirect("/commitments")
    cur, _ = get_current_user_settings()
    db.session.add(Commitment(
        user_id=session["user_id"], title=title, kind=kind,
        amount=convert_to_base(amount, cur), day_of_month=day))
    db.session.commit()
    flash(t("commit_added"), "success")
    return redirect("/commitments")


@app.route("/commitments/toggle/<int:cid>", methods=["POST"])
@login_required
def toggle_commitment(cid):
    row = Commitment.query.filter_by(id=cid, user_id=session["user_id"]).first()
    if row:
        row.active = not row.active
        db.session.commit()
    return redirect("/commitments")


@app.route("/commitments/delete/<int:cid>", methods=["POST"])
@login_required
def delete_commitment(cid):
    row = Commitment.query.filter_by(id=cid, user_id=session["user_id"]).first()
    if row:
        db.session.delete(row)
        db.session.commit()
        flash(t("commit_deleted"), "success")
    return redirect("/commitments")


@app.route("/savings_goal", methods=["GET", "POST"])
def savings_goal():

    if "user_id" not in session:
        return redirect("/")

    if request.method == "POST":

        goal_name = request.form["goal_name"]

        user_currency, _ = get_current_user_settings()

        goal_amount = convert_to_base(
            request.form["goal_amount"], user_currency
        )

        saved_amount = convert_to_base(
            request.form.get(
                "saved_amount",
                0
            ) or 0,
            user_currency
        )

        goal = SavingsGoal(

            user_id=session["user_id"],

            goal_name=goal_name,

            goal_amount=goal_amount,

            saved_amount=saved_amount
        )

        db.session.add(goal)

        db.session.commit()

        return redirect("/savings_goal")

    goals = SavingsGoal.query.filter_by(
        user_id=session["user_id"]
    ).all()

    whatif = None
    if request.args.get("whatif"):
        try:
            whatif = _build_whatif_view(goals)
        except Exception as e:
            print("WHAT-IF ERROR:", e)
    return render_template(
        "savings_goal.html",
        goals=goals,
        whatif=whatif
    )

@app.route("/edit_goal/<int:id>", methods=["GET", "POST"])
@login_required
def edit_goal(id):

    goal = SavingsGoal.query.filter_by(
    id=id,
    user_id=session["user_id"]
    ).first()

    if request.method == "POST":

        goal.goal_name = request.form["goal_name"]

        user_currency, _ = get_current_user_settings()

        goal.goal_amount = convert_to_base(
            request.form["goal_amount"], user_currency
        )

        goal.saved_amount = convert_to_base(
            request.form.get(
                "saved_amount",
                0
            ) or 0,
            user_currency
        )

        db.session.commit()

        return redirect("/savings_goal")

    return render_template(
        "edit_goal.html",
        goal=goal
    )

@app.route("/delete_goal/<int:id>")
@login_required
def delete_goal(id):

    goal = SavingsGoal.query.filter_by(
    id=id,
    user_id=session["user_id"]
    ).first()

    if not goal:
        return "Goal not found"

    db.session.delete(goal)

    db.session.commit()

    return redirect("/savings_goal")

@app.route(
    "/split_expenses",
    methods=["GET", "POST"]
)
def split_expenses():

    result = None

    if request.method == "POST":

        amount = float(
            request.form["amount"]
        )

        people = int(
            request.form["people"]
        )

        if people == 0:
            result = "Invalid input"
        else:
            result = amount / people

    return render_template(

        "split_expenses.html",

        result=result
    )

@app.route("/export_center")
@login_required
def export_center():

    return render_template(
        "export_center.html"
    )

@app.route(
    "/export_csv",
    methods=["GET", "POST"]
)
@login_required
def export_csv():

    expenses = Expense.query.filter_by(
        user_id=session["user_id"]
    ).all()

    include_description = request.form.get(
        "include_description"
    )

    user_currency, _ = get_current_user_settings()

    fd, file_name = tempfile.mkstemp(
        prefix=f"expenses_{session['user_id']}_",
        suffix=".csv"
    )
    os.close(fd)

    with open(

        file_name,

        mode="w",

        newline="",

        encoding="utf-8"

    ) as file:

        writer = csv.writer(file)

        headers = [

            "Category",
            f"Amount ({user_currency})",
            "Date"

        ]

        if include_description:

            headers.append(
                "Description"
            )

        writer.writerow(headers)

        for expense in expenses:

            row = [

                expense.category,
                convert_from_base(expense.amount, user_currency),
                expense.date

            ]

            if include_description:

                row.append(
                    expense.description
                )

            writer.writerow(row)

    @after_this_request
    def _cleanup_csv(response):
        try:
            os.remove(file_name)
        except Exception:
            pass
        return response

    return send_file(

        file_name,

        as_attachment=True,
        download_name=f"expenses_{session['user_id']}.csv"

    )

@app.route("/export_pdf_menu")
@login_required
def export_pdf_menu():

    return render_template(
        "export_pdf_menu.html"
    )

@app.route("/export_all_pdf")
@login_required
def export_all_pdf():

    expenses = Expense.query.filter_by(
        user_id=session["user_id"]
    ).all()

    user_currency, _ = get_current_user_settings()

    pdf = FPDF()

    pdf.add_page()

    pdf.set_font(
        "Arial",
        "B",
        16
    )

    pdf.cell(
        200,
        10,
        txt="Expense Report",
        ln=True,
        align="C"
    )

    pdf.ln(10)

    pdf.set_font(
        "Arial",
        size=12
    )

    total = 0

    for expense in expenses:

        total += expense.amount

        line = (
            f"{expense.category} | "
            f"{user_currency} {convert_from_base(expense.amount, user_currency)} | "
            f"{expense.date}"
        )

        pdf.multi_cell(
            0,
            10,
            line
        )

    pdf.ln(10)

    pdf.set_font(
        "Arial",
        "B",
        14
    )

    pdf.cell(
        200,
        10,
        txt=f"Total Spending: {user_currency} {convert_from_base(total, user_currency)}",
        ln=True
    )

    fd, file_name = tempfile.mkstemp(
        prefix=f"expense_report_{session['user_id']}_",
        suffix=".pdf"
    )
    os.close(fd)
    pdf.output(file_name)

    response = send_file(
       file_name, as_attachment=True,
       download_name=f"expense_report_{session['user_id']}.pdf"
    )
    os.remove(file_name)
    return response


@app.route("/export_monthly_pdf")
@login_required
def export_monthly_pdf():

    expenses = Expense.query.filter_by(
        user_id=session["user_id"]
    ).all()

    user_currency, _ = get_current_user_settings()

    pdf = FPDF()

    pdf.add_page()

    pdf.set_font(
        "Arial",
        "B",
        16
    )

    pdf.cell(
        200,
        10,
        txt="Monthly Expense Report",
        ln=True,
        align="C"
    )

    total = 0

    for expense in expenses:

        total += expense.amount

        pdf.multi_cell(

            0,

            10,

            f"{expense.category} | {user_currency} {convert_from_base(expense.amount, user_currency)}"

        )

    pdf.ln(10)

    pdf.cell(

        200,

        10,

        txt=f"Monthly Total: {user_currency} {convert_from_base(total, user_currency)}",

        ln=True

    )

    fd, file_name = tempfile.mkstemp(
        prefix=f"monthly_{session['user_id']}_",
        suffix=".pdf"
    )
    os.close(fd)
    pdf.output(file_name)
    response = send_file(file_name, as_attachment=True,
       download_name=f"monthly_report_{session['user_id']}.pdf"
    )

    os.remove(file_name)
    return response


@app.route("/export_date_range_pdf")
@login_required
def export_date_range_pdf():

    expenses = Expense.query.filter_by(
        user_id=session["user_id"]
    ).all()

    return render_template(

        "date_range_pdf.html",

        expenses=expenses
    )

@app.route("/generate_date_pdf",methods=["POST"])
@login_required
def generate_date_pdf():

    if request.method != "POST":
        return redirect("/export_date_range_pdf")

    start = request.form.get("start")
    end = request.form.get("end")

    start = datetime.strptime(start, "%Y-%m-%d").date()
    end = datetime.strptime(end, "%Y-%m-%d").date()

    expenses = Expense.query.filter(

        Expense.user_id == session["user_id"],

        Expense.date >= start,

        Expense.date <= end

    ).all()

    user_currency, _ = get_current_user_settings()

    pdf = FPDF()

    pdf.add_page()

    pdf.set_font(
        "Arial",
        size=12
    )

    total = 0

    for expense in expenses:

        total += expense.amount

        pdf.multi_cell(

            0,

            10,

            f"{expense.category} | {user_currency} {convert_from_base(expense.amount, user_currency)}"

        )

    pdf.ln(10)

    pdf.cell(

        200,

        10,

        txt=f"Total: {user_currency} {convert_from_base(total, user_currency)}",

        ln=True

    )

    fd, file_name = tempfile.mkstemp(
        prefix=f"date_range_report_{session['user_id']}_",
        suffix=".pdf"
    )
    os.close(fd)
    pdf.output(file_name)
    response = send_file(

        file_name, as_attachment=True,
        download_name="date_range_report.pdf"
    )
    os.remove(file_name)
    return response


@app.route(
    "/export_excel",
    methods=["GET", "POST"]
)
@login_required
def export_excel():

    expenses = Expense.query.filter_by(
        user_id=session["user_id"]
    ).all()

    include_description = request.form.get(
        "include_description"
    )

    user_currency, _ = get_current_user_settings()

    data = []

    for expense in expenses:

        row = {

            "Category": expense.category,
            f"Amount ({user_currency})": convert_from_base(expense.amount, user_currency),
            "Date": expense.date

        }

        if include_description:

            row["Description"] = (
                expense.description
            )

        data.append(row)

    df = pd.DataFrame(data)

    fd, file_name = tempfile.mkstemp(
        prefix=f"expenses_{session['user_id']}_",
        suffix=".xlsx"
    )
    os.close(fd)

    df.to_excel(

        file_name,

        index=False

    )

    @after_this_request
    def _cleanup_excel(response):
        try:
            os.remove(file_name)
        except Exception:
            pass
        return response

    return send_file(

        file_name,

        as_attachment=True,
        download_name=f"expenses_{session['user_id']}.xlsx"

    )

@app.route("/print_statement")
def print_statement():

    if "user_id" not in session:
        return redirect("/")

    expenses = Expense.query.filter_by(
        user_id=session["user_id"]
    ).all()

    return render_template(

        "print_statement.html",

        expenses=expenses
    )

@app.route("/advanced_export_pdf", methods=["GET", "POST"])
@login_required
def advanced_export_pdf():

    user_id = session["user_id"]
    user_currency, _ = get_current_user_settings()

    # =========================================
    # FILTERS
    # =========================================

    export_type = request.form.get("export_type", "all")

    include_images = request.form.get("include_images") == "on"
    include_description = request.form.get("include_description") == "on"

    # ✅ FIX: charts ALWAYS included by default
    include_charts = True if request.method == "GET" else (request.form.get("include_charts") != "off")

    current_month = ist_now().strftime("%Y-%m")

    # =========================================
    # GET EXPENSES
    # =========================================

    all_expenses = Expense.query.filter_by(user_id=user_id).all()
    expenses = []

    start_date = request.form.get("start_date")
    end_date = request.form.get("end_date")

    for expense in all_expenses:
        expense_date = str(expense.date)

        if export_type == "all":
            expenses.append(expense)

        elif export_type == "monthly":
            if expense_date.startswith(current_month):
                expenses.append(expense)

        elif export_type == "date_range":
            if start_date and end_date:
                try:
                    expense_date_obj = datetime.strptime(expense_date, "%Y-%m-%d")
                    start_date_obj = datetime.strptime(start_date, "%Y-%m-%d")
                    end_date_obj = datetime.strptime(end_date, "%Y-%m-%d")

                    if start_date_obj <= expense_date_obj <= end_date_obj:
                        expenses.append(expense)
                except:
                    pass

    # =========================================
    # EXPORT FOLDER
    # =========================================

    # Use the OS temp directory (writable on Render AND on Vercel's
    # read-only serverless filesystem, unlike a "static/exports" folder)
    export_folder = tempfile.mkdtemp(prefix="spendwise_export_")

    # =========================================
    # IMAGE COMPRESS FUNCTION
    # =========================================

    def compress_image(input_path, output_path):
        img = Image.open(input_path)
        img = img.convert("RGB")
        img.thumbnail((800, 800))  # size control
        img.save(output_path, "JPEG", quality=60)  # quality control

    # =========================================
    # CREATE CHART (ALWAYS CREATE IF DATA EXISTS)
    # =========================================

    category_data = {}

    for expense in expenses:
        category_data[expense.category] = category_data.get(expense.category, 0) + expense.amount

    categories = list(category_data.keys())
    amounts = list(category_data.values())

    chart_path = os.path.join(
        export_folder,
        f"chart_{user_id}_{int(time.time())}.png"
    )

    # ✅ FIX: chart ALWAYS generate if data exists
    if len(categories) > 0:
        plt.figure(figsize=(5, 5))  # slightly bigger for better clarity
        plt.pie(amounts, labels=categories, autopct="%1.1f%%")
        plt.title("Expense Distribution")

        plt.savefig(chart_path, dpi=150, bbox_inches='tight')  # better quality
        plt.close()

    # =========================================
    # PDF START
    # =========================================

    pdf = FPDF(unit='mm', format='A4')
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    # =========================================
    # TITLE
    # =========================================

    pdf.set_font("Arial", "B", 24)
    pdf.cell(190, 15, "Expense Tracker Report", ln=True, align="C")
    pdf.ln(10)

    # =========================================
    # REPORT TYPE
    # =========================================

    pdf.set_font("Arial", "B", 13)

    report_name = "All Expenses Report"
    if export_type == "monthly":
        report_name = "Monthly Expense Report"
    elif export_type == "date_range":
        report_name = "Date Range Expense Report"

    pdf.cell(190, 10, report_name, ln=True)
    pdf.ln(5)

    # =========================================
    # STATISTICS
    # =========================================

    total_spending = sum(exp.amount for exp in expenses)
    total_expenses = len(expenses)
    average_expense = round(total_spending / total_expenses, 2) if total_expenses > 0 else 0

    pdf.set_font("Arial", "B", 14)
    pdf.cell(190, 10, "Statistics", ln=True)

    pdf.set_font("Arial", "", 12)
    pdf.cell(190, 8, f"Total Expenses : {total_expenses}", ln=True)
    pdf.cell(190, 8, f"Total Spending : {user_currency} {convert_from_base(total_spending, user_currency)}", ln=True)
    pdf.cell(190, 8, f"Average Expense : {user_currency} {convert_from_base(average_expense, user_currency)}", ln=True)

    pdf.ln(10)

    # =========================================
    # CHART (ALWAYS ADD IF FILE EXISTS)
    # =========================================

    if os.path.exists(chart_path):
        pdf.set_font("Arial", "B", 14)
        pdf.cell(190, 10, "Expense Analytics Chart", ln=True)

        pdf.image(chart_path, x=25, w=150)  # bigger chart
        pdf.ln(95)

    # =========================================
    # TABLE HEADER
    # =========================================

    pdf.set_font("Arial", "B", 14)
    pdf.cell(190, 10, "Expense Details", ln=True)

    pdf.set_font("Arial", "B", 11)

    pdf.cell(50, 10, "Category", 1)
    pdf.cell(35, 10, "Amount", 1)
    pdf.cell(45, 10, "Date", 1)

    if include_description:
        pdf.cell(60, 10, "Description", 1)

    pdf.ln()

    # =========================================
    # TABLE DATA
    # =========================================

    pdf.set_font("Arial", "", 10)

    if len(expenses) == 0:
        pdf.cell(190, 10, "No Expenses Found", 1, ln=True)

    else:
        for expense in expenses:

            pdf.cell(50, 10, str(expense.category), 1)
            pdf.cell(35, 10, f"{user_currency} {convert_from_base(expense.amount, user_currency)}", 1)
            pdf.cell(45, 10, str(expense.date), 1)

            if include_description:
                desc = str(expense.description)[:28] if getattr(expense, "description", "") else ""
                pdf.cell(60, 10, desc, 1)

            pdf.ln()

            # =========================================
            # IMAGE SECTION
            # =========================================

            if include_images and expense.images:
                try:
                    image_list = json.loads(expense.images)
                except:
                    image_list = [expense.images]

                for image_name in image_list:

                    # New images are full Cloudinary URLs; old ones (from
                    # before the migration) may still be local filenames.
                    if isinstance(image_name, str) and image_name.startswith("http"):
                        image_path = download_image_to_tempfile(image_name)
                    else:
                        local_path = os.path.join(
                            "static", "uploads", secure_filename(image_name)
                        )
                        image_path = local_path if os.path.exists(local_path) else None

                    if image_path and os.path.exists(image_path):
                        try:
                            name, ext = os.path.splitext(image_path)
                            compressed_path = f"{name}_compressed.jpg"

                            compress_image(image_path, compressed_path)

                            pdf.cell(190, 10, "Attached Receipt/Image", ln=True)
                            pdf.image(compressed_path, w=110)
                            pdf.ln(85)

                        except Exception as e:
                            print("PDF Image Error:", e)

    # =========================================
    # FOOTER
    # =========================================

    pdf.ln(10)
    pdf.set_font("Arial", "I", 10)
    pdf.cell(190, 10, f"Generated On : {ist_now()}", ln=True, align="C")

    # =========================================
    # SAVE PDF
    # =========================================

    pdf_path = os.path.join(
        export_folder,
        f"expense_report_{user_id}_{int(time.time())}.pdf"
    )

    pdf.output(pdf_path)

    return send_file(pdf_path, as_attachment=True)

@app.route("/settings_storage")
@login_required
def settings_storage():

    user = User.query.get(
        session["user_id"]
    )

    expenses = Expense.query.filter_by(
        user_id=user.id
    ).all()

    total_images = 0

    total_size = 0

    for expense in expenses:

        image_list = []

        # NEW MULTIPLE IMAGES
        if expense.images:

            try:

                image_list = json.loads(
                    expense.images
                )

            except:

                image_list = []

        # OLD SINGLE IMAGE SUPPORT
        elif expense.image:

            image_list = [expense.image]

        for img in image_list:

            size = get_image_size_bytes(img)

            if size:
                total_images += 1
                total_size += size

    storage_mb = round(
        total_size / (1024 * 1024),
        2
    )

    return render_template(

        "settings_storage.html",

        user=user,

        total_images=total_images,

        storage_mb=storage_mb
    )

@app.route(
    "/change_password",
    methods=["GET", "POST"]
)
@login_required
def change_password():

    user = User.query.get(
        session["user_id"]
    )

    if request.method == "POST":

        old_password = request.form.get(
            "old_password"
        )

        new_password = request.form.get(
            "new_password"
        )

        if check_password_hash(
            user.password,
            old_password
        ):

            user.password = generate_password_hash(
                new_password
            )

            db.session.commit()

            flash(
                "Password changed successfully ✅",
                "success"
            )

        else:

            flash(
                "Wrong old password ❌",
                "danger"
            )

        return redirect(
            "/change_password"
        )

    return render_template(
        "change_password.html"
    )

@app.route(
    "/change_email",
    methods=["GET", "POST"]
)
@login_required
def change_email():

    user = User.query.get(
        session["user_id"]
    )

    if request.method == "POST":

        new_email = request.form.get(
            "new_email"
        )

        user.email = new_email

        db.session.commit()

        flash(
            "Email updated successfully ✅",
            "success"
        )

        return redirect(
            "/change_email"
        )

    return render_template(
        "change_email.html"
    )

@app.route(
    "/change_security_question",
    methods=["GET", "POST"]
)
@login_required
def change_security_question():

    user = User.query.get(
        session["user_id"]
    )

    if request.method == "POST":

        question = request.form.get(
            "security_question"
        )

        answer = request.form.get(
            "security_answer"
        ).strip().lower()

        user.security_question = question

        user.security_answer = generate_password_hash(
            answer
        )

        db.session.commit()

        flash(
            "Security question updated ✅",
            "success"
        )

        return redirect(
            "/change_security_question"
        )

    return render_template(
        "change_security_question.html"
    )

@app.route("/toggle_2step")
@login_required
def toggle_2step():

    user = User.query.get(
        session["user_id"]
    )

    user.two_step_enabled = (
        not user.two_step_enabled
    )

    db.session.commit()

    if user.two_step_enabled:

        flash(
            "Two Step Verification Enabled Successfully ✅",
            "success"
        )

    else:

        flash(
            "Two Step Verification Disabled ❌",
            "danger"
        )

    return redirect(
        "/settings_storage"
    )

@app.route(
    "/change_currency",
    methods=["GET", "POST"]
)
@login_required
def change_currency():

    user = User.query.get(
        session["user_id"]
    )

    if request.method == "POST":

        currency = request.form.get(
            "currency"
        )

        if currency not in CURRENCY_SYMBOLS:
            flash(
                "Unsupported currency selected ❌",
                "danger"
            )
            return redirect("/change_currency")

        user.currency = currency

        db.session.commit()

        flash(
            "Currency changed successfully 💱",
            "success"
        )

        return redirect(
            "/change_currency"
        )

    return render_template(
        "change_currency.html",
        rates_meta=get_rates_meta(),
        currencies=CURRENCY_SYMBOLS,
        currency_names=CURRENCY_NAMES,
        active_currency=user.currency or "INR"
    )


@app.route(
    "/change_language",
    methods=["GET", "POST"]
)
@login_required
def change_language():

    user = User.query.get(
        session["user_id"]
    )

    if request.method == "POST":

        language = request.form.get(
            "language"
        )

        if language not in SUPPORTED_LANGUAGES:
            flash(
                "Unsupported language selected ❌",
                "danger"
            )
            return redirect("/change_language")

        user.language = language

        db.session.commit()

        flash(
            "Language changed successfully 🌐",
            "success"
        )

        return redirect(
            "/change_language"
        )

    return render_template(
        "change_language.html",
        languages=SUPPORTED_LANGUAGES,
        active_language=user.language or "en"
    )


# =========================================================
# ADMIN CURRENCY & LANGUAGE
# =========================================================
# Same idea as the regular user's /change_currency and /change_language,
# but for the admin's own session — stored on the single AdminProfile
# row instead of a User row, since the admin isn't a User.

@app.route("/admin_settings")
@admin_required
def admin_settings():

    profile = get_admin_profile()

    return render_template(
        "admin_settings.html",
        rates_meta=get_rates_meta(),
        currencies=CURRENCY_SYMBOLS,
        currency_names=CURRENCY_NAMES,
        active_currency=profile.currency or "INR",
        languages=SUPPORTED_LANGUAGES,
        active_language=profile.language or "en"
    )


@app.route("/admin_change_currency", methods=["POST"])
@admin_required
def admin_change_currency():

    currency = request.form.get("currency")

    if currency not in CURRENCY_SYMBOLS:
        flash("Unsupported currency selected ❌", "danger")
        return redirect("/admin_settings")

    profile = get_admin_profile()
    profile.currency = currency
    db.session.commit()

    flash("Currency changed successfully 💱", "success")
    return redirect("/admin_settings")


@app.route("/admin_change_language", methods=["POST"])
@admin_required
def admin_change_language():

    language = request.form.get("language")

    if language not in SUPPORTED_LANGUAGES:
        flash("Unsupported language selected ❌", "danger")
        return redirect("/admin_settings")

    profile = get_admin_profile()
    profile.language = language
    db.session.commit()

    flash("Language changed successfully 🌐", "success")
    return redirect("/admin_settings")


# =========================================================
# REGION / AUTO-DETECT (country -> currency + language)
# =========================================================

@app.route("/region_settings", methods=["GET", "POST"])
@login_required
def region_settings():

    user = User.query.get(session["user_id"])

    if request.method == "POST":

        country = request.form.get("country")
        auto_detect = request.form.get("auto_detect") == "on"

        if country and country not in COUNTRIES:
            flash("Unsupported country selected ❌", "danger")
            return redirect("/region_settings")

        if auto_detect and not country:
            flash("Please select a country to use auto-detect ❌", "danger")
            return redirect("/region_settings")

        user.country = country

        if auto_detect and country:
            detected_currency, detected_language = COUNTRIES[country]
            user.currency = detected_currency
            user.language = detected_language
            flash(
                f"Auto-detected from {country}: currency and language updated 🌍",
                "success"
            )
        else:
            currency = request.form.get("currency")
            language = request.form.get("language")

            if currency and currency in CURRENCY_SYMBOLS:
                user.currency = currency
            if language and language in SUPPORTED_LANGUAGES:
                user.language = language

            flash("Region settings updated ✅", "success")

        db.session.commit()
        return redirect("/region_settings")

    return render_template(
        "region_settings.html",
        rates_meta=get_rates_meta(),
        countries=sorted(COUNTRIES.keys()),
        active_country=user.country or "",
        currencies=CURRENCY_SYMBOLS,
        currency_names=CURRENCY_NAMES,
        active_currency=user.currency or "INR",
        languages=SUPPORTED_LANGUAGES,
        active_language=user.language or "en"
    )


@app.route("/admin_region_settings", methods=["GET", "POST"])
@admin_required
def admin_region_settings():

    profile = get_admin_profile()

    if request.method == "POST":

        country = request.form.get("country")
        auto_detect = request.form.get("auto_detect") == "on"

        if country and country not in COUNTRIES:
            flash("Unsupported country selected ❌", "danger")
            return redirect("/admin_region_settings")

        if auto_detect and not country:
            flash("Please select a country to use auto-detect ❌", "danger")
            return redirect("/admin_region_settings")

        profile.country = country

        if auto_detect and country:
            detected_currency, detected_language = COUNTRIES[country]
            profile.currency = detected_currency
            profile.language = detected_language
            flash(
                f"Auto-detected from {country}: currency and language updated 🌍",
                "success"
            )
        else:
            currency = request.form.get("currency")
            language = request.form.get("language")

            if currency and currency in CURRENCY_SYMBOLS:
                profile.currency = currency
            if language and language in SUPPORTED_LANGUAGES:
                profile.language = language

            flash("Region settings updated ✅", "success")

        db.session.commit()
        return redirect("/admin_region_settings")

    return render_template(
        "admin_region_settings.html",
        rates_meta=get_rates_meta(),
        countries=sorted(COUNTRIES.keys()),
        active_country=profile.country or "",
        currencies=CURRENCY_SYMBOLS,
        currency_names=CURRENCY_NAMES,
        active_currency=profile.currency or "INR",
        languages=SUPPORTED_LANGUAGES,
        active_language=profile.language or "en"
    )


@app.route("/backup_account")
@login_required
def backup_account():

    user = User.query.get(
        session["user_id"]
    )

    expenses = Expense.query.filter_by(
        user_id=user.id
    ).all()

    data = []

    for expense in expenses:

        data.append({

            "category": expense.category,

            "amount": expense.amount,

            "date": str(expense.date)

        })

    fd, file_name = tempfile.mkstemp(
        prefix=f"backup_user_{user.id}_",
        suffix=".json"
    )

    with os.fdopen(fd, "w") as f:

        json.dump(data, f, indent=4)

    @after_this_request
    def _cleanup_backup_file(response):
        try:
            os.remove(file_name)
        except Exception:
            pass
        return response

    return send_file(
        file_name,
        as_attachment=True,
        download_name=f"backup_user_{user.id}.json"
    )

@app.route("/factory_reset")
@login_required
def factory_reset():

    user = User.query.get(
        session["user_id"]
    )

    user_id = session["user_id"]

    Expense.query.filter_by(
        user_id=user_id
    ).delete()

    SavingsGoal.query.filter_by(
        user_id=user_id
    ).delete()
    Commitment.query.filter_by(
        user_id=user_id
    ).delete()


    activity = UserActivityLog(

        username=user.username,

        email=user.email,

        action="ACCOUNT FACTORY RESET",

        extra_info="User performs factory reset operation"
    )

    db.session.add(activity)

    db.session.commit()

    flash(
        "Factory reset completed 🏭",
        "warning"
    )

    return redirect(
        "/settings_storage"
    )

@app.route("/factory_reset_confirm")
@login_required
def factory_reset_confirm():

    db.session.commit()

    return render_template(
        "factory_reset_confirm.html"
    )

@app.route("/delete_account")
@login_required
def delete_account():

    user = User.query.get(
        session["user_id"]
    )

    Expense.query.filter_by(
        user_id=user.id
    ).delete()

    SavingsGoal.query.filter_by(
        user_id=user.id
    ).delete()
    Commitment.query.filter_by(
        user_id=user.id
    ).delete()

    activity = UserActivityLog(

        username=user.username,

        email=user.email,

        action="ACCOUNT DELETED",

        extra_info="User deleted his/her account"
    )

    db.session.add(activity)

    db.session.commit()


    db.session.delete(user)

    db.session.commit()

    session.clear()

    return redirect("/")

@app.route("/admin_verify", methods=["GET", "POST"])
def admin_verify():

    if "admin_candidate" not in session:

        return redirect("/")

    if request.method == "POST":

        entered_password = request.form.get(
            "admin_panel_password"
        )

        if check_admin_password(entered_password):

            session["admin_panel_access"] = True

            return redirect(
                "/admin_dashboard"
            )

        else:

            return """

            <h2 style='
                color:red;
                text-align:center;
                margin-top:50px;
            '>

            Wrong Admin Panel Password ❌

            </h2>

            """

    return render_template(
        "admin_verify.html"
    )

# =========================
# ADMIN PROFILE PICTURE UPLOAD
# =========================

@app.route("/upload_admin_profile", methods=["POST"])
@admin_required
def upload_admin_profile():

    file = request.files.get("profile_pic")

    if file and file.filename != "" and allowed_file(file.filename):

        admin_profile = get_admin_profile()

        old_pic = admin_profile.profile_pic

        profile_url = upload_image_to_cloudinary(
            file, folder="spendwise/admin_profiles"
        )

        admin_profile.profile_pic = profile_url

        db.session.commit()

        if old_pic:
            delete_cloudinary_image(old_pic)

    return redirect("/admin_dashboard")


# =========================
# REMOVE ADMIN PROFILE PIC
# =========================

@app.route("/remove_admin_profile")
@admin_required
def remove_admin_profile():

    admin_profile = get_admin_profile()

    delete_cloudinary_image(admin_profile.profile_pic)

    admin_profile.profile_pic = None

    db.session.commit()

    return redirect("/admin_dashboard")


# =========================
# ADMIN DASHBOARD
# =========================

@app.route("/admin_dashboard")
@admin_required
def admin_dashboard():

    total_users = User.query.count()

    total_expenses = Expense.query.count()

    total_images = 0

    all_expenses = Expense.query.all()

    for exp in all_expenses:

        if exp.images:

            try:

                image_list = json.loads(exp.images)

                total_images += len(image_list)

            except:

                pass

    admin_profile_pic = get_admin_profile().profile_pic

    return render_template(

        "admin_dashboard.html",

        total_users=total_users,

        total_expenses=total_expenses,

        total_images=total_images,

        admin_profile_pic=admin_profile_pic
    )

@app.route("/admin_users")
@admin_required
def admin_users():

    users = User.query.all()

    return render_template(

        "admin_users.html",

        users=users
    )

@app.route("/open_admin_panel", methods=["GET", "POST"])
def open_admin_panel():

    if "admin_candidate" not in session:
        return redirect("/")

    if request.method == "POST":

        entered_password = request.form.get(
            "admin_password"
        )

        if check_admin_password(entered_password):

            session["admin_logged_in"] = True

            # ADMIN LOGIN HISTORY SAVE
            admin_login = LoginHistory(

                user_id = None,

                ip_address = request.remote_addr

            )

            db.session.add(admin_login)

            db.session.commit()

            return redirect("/admin_dashboard")

        else:

            return """
            <h2 style='color:red;text-align:center;margin-top:50px;'>
            Wrong Admin Password ❌
            </h2>
            """

    return render_template(
        "open_admin_panel.html"
    )

@app.route("/admin_logout")
def admin_logout():

    session.pop(
        "admin_access",
        None
    )

    session.pop(
        "admin_candidate",
        None
    )

    session.pop( "admin_logged_in", None )

    return redirect("/")

@app.route("/delete_account_confirm")
@login_required
def delete_account_confirm():

    return render_template(
        "delete_account_confirm.html"
    )

@app.route("/delete_any_user")
@admin_required
def delete_any_user():

    users = User.query.all()

    return render_template(
        "delete_any_user.html",
        users=users
    )


@app.route("/delete_user/<int:user_id>")
@admin_required
def delete_user(user_id):

    user = User.query.get(user_id)

    if user:

        Expense.query.filter_by(user_id=user.id).delete()
        SavingsGoal.query.filter_by(user_id=user.id).delete()
        Commitment.query.filter_by(user_id=user.id).delete()
        db.session.delete(user)

        db.session.commit()

    return redirect("/delete_any_user")

@app.route("/continue_as_user")
def continue_as_user():

    admin_username = os.getenv("ADMIN_USERNAME")

    user = User.query.filter_by(
        username=admin_username
    ).first()

    if not user:

        return redirect("/")

    session["user_id"] = user.id

    session["username"] = user.username

    return redirect("/dashboard")


# =========================
# STORAGE MANAGEMENT
# =========================

import os


def get_folder_size(folder_path):

    total_size = 0

    for dirpath, dirnames, filenames in os.walk(folder_path):

        for f in filenames:

            fp = os.path.join(dirpath, f)

            if os.path.exists(fp):

                total_size += os.path.getsize(fp)

    return total_size


def format_size(size):

    for unit in ["B", "KB", "MB", "GB"]:

        if size < 1024:

            return f"{size:.2f} {unit}"

        size /= 1024

    return f"{size:.2f} TB"


@app.route("/storage_management")
@admin_required
def storage_management():

    users = User.query.all()
    inv = get_cloudinary_inventory()
    head_budget = [30]  # only used if the Cloudinary Admin API is unreachable

    def size_of(image):
        if isinstance(image, str) and image.startswith("http"):
            if inv["ok"]:
                return inv["by_pid"].get(public_id_from_url(image), 0)
            if head_budget[0] > 0:
                head_budget[0] -= 1
                return get_image_size_bytes(image)
            return 0
        return get_image_size_bytes(image)  # legacy local filename

    user_storage_data = []
    for user in users:
        total_user_size = 0
        image_count = 0
        for expense in Expense.query.filter_by(user_id=user.id).all():
            if expense.images:
                try:
                    for image in json.loads(expense.images):
                        size = size_of(image)
                        if size:
                            total_user_size += size
                            image_count += 1
                except Exception:
                    pass
        user_storage_data.append({
            "username": user.username,
            "storage": total_user_size,
            "formatted_storage": format_size(total_user_size),
            "image_count": image_count
        })

    legacy_local = get_folder_size("static/uploads") + get_folder_size("static/profile_pics")
    dbs = get_database_storage_stats()
    cloud_bytes = inv["bytes"] if inv["ok"] else sum(u["storage"] for u in user_storage_data)
    upload_bytes = cloud_bytes + legacy_local
    total_bytes = upload_bytes + dbs["total"]

    cloud = {
        "ok": inv["ok"], "images": inv["images"], "storage": format_size(cloud_bytes),
        "profile_images": inv["profile_images"], "receipt_images": inv["receipt_images"],
        "limit": format_size(CLOUDINARY_STORAGE_LIMIT_MB * 1024 * 1024),
        "health": storage_health(cloud_bytes, CLOUDINARY_STORAGE_LIMIT_MB),
    }
    neon = {
        "ok": dbs["ok"], "engine": dbs["engine"], "total": format_size(dbs["total"]),
        "users": format_size(dbs["users"]), "expenses": format_size(dbs["expenses"]),
        "logs": format_size(dbs["logs"]), "other": format_size(dbs["other"]),
        "limit": format_size(NEON_STORAGE_LIMIT_MB * 1024 * 1024),
        "health": storage_health(dbs["total"], NEON_STORAGE_LIMIT_MB),
    }
    largest_user = max(user_storage_data, key=lambda x: x["storage"], default=None)

    return render_template(
        "storage_management.html",
        total_storage=format_size(total_bytes),
        upload_size=format_size(upload_bytes),
        cloud=cloud, neon=neon,
        combined_total=format_size(dbs["total"] + cloud_bytes),
        user_storage_data=user_storage_data,
        largest_user=largest_user
    )


@app.route("/view_all_users")
@login_required
def view_all_users():

    if not session.get("is_admin"):
        return redirect("/dashboard")

    users = User.query.all()

    return render_template(
        "view_all_users.html",
        users=users
    )

@app.route("/total_registered_users")
@admin_required
def total_registered_users():

    total_users = User.query.count()

    return render_template(
        "total_registered_users.html",
        total_users=total_users
    )

# =========================
# ADMIN PRIVACY & SECURITY
# =========================

@app.route("/admin_security")
@admin_required
def admin_security():

    users = User.query.all()

    locked_users = User.query.filter_by(
        account_locked=True
    ).all()

    return render_template(
        "admin_security.html",
        users=users,
        locked_users=locked_users
    )


# =========================
# CHANGE ADMIN PASSWORD
# =========================

@app.route(
    "/change_admin_password",
    methods=["POST"]
)
@admin_required
def change_admin_password():

    current_password = request.form.get(
        "current_password"
    )

    new_password = request.form.get(
        "new_password"
    )

    admin_username = session.get(
        "admin_username"
    )

    if not check_admin_password(current_password):

        return """
        <h2 style='color:red;text-align:center;margin-top:50px;'>
        Wrong Current Admin Password ❌
        </h2>
        """

    if not new_password:

        return """
        <h2 style='color:red;text-align:center;margin-top:50px;'>
        New Password Cannot Be Empty ❌
        </h2>
        """

    profile = get_admin_profile()
    profile.panel_password_hash = generate_password_hash(new_password)
    db.session.commit()

    return """
    <h2 style='color:lime;text-align:center;margin-top:50px;'>
    Admin Password Updated ✅
    </h2>
    <p style='text-align:center;max-width:520px;margin:20px auto;
              padding:15px;border:1px solid #f0ad4e;border-radius:8px;
              background:#fff8e6;color:#8a6d3b;'>
    ⚠️ Also update the <code>ADMIN_PANEL_PASSWORD</code> environment
    variable in your Render/Vercel dashboard to this same new password.
    The database is what actually checks your login now — the
    environment variable is only your own reference copy, and it will
    show the old password until you update it there too.
    </p>
    <p style='text-align:center;'>
    <a href="/admin_security">Back to Admin Security</a>
    </p>
    """


# =========================
# CHANGE ADMIN EMAIL
# =========================

@app.route(
    "/change_admin_email",
    methods=["POST"]
)
@admin_required
def change_admin_email():

    new_email = request.form.get(
        "new_email"
    )

    profile = get_admin_profile()
    profile.email = new_email
    db.session.commit()

    return redirect("/admin_security")


# =========================
# UNLOCK USER ACCOUNT
# =========================

@app.route("/unlock_user/<int:user_id>")
@admin_required
def unlock_user(user_id):

    user = User.query.get(user_id)

    activity = UserActivityLog(

        username=user.username,

        email=user.email,

        action="ACCOUNT UNBLOCKED",

        extra_info="Admin unlocked this account"
    )

    db.session.add(activity)

    db.session.commit()


    if user:

        user.account_locked = False

        user.failed_attempts = 0

        user.lock_time = None

        db.session.commit()

    return redirect("/admin_security")

@app.route("/forgot_admin_password", methods=["GET", "POST"])
def forgot_admin_password():

    if request.method == "POST":

        security_answer = request.form.get(
            "security_answer"
        ).strip().lower()

        real_answer = os.getenv(
            "ADMIN_SECURITY_ANSWER"
        ).strip().lower()

        if security_answer == real_answer:

            # The password is stored hashed, so it can't be shown back —
            # instead, let the admin set a brand-new one right here.
            session["admin_password_reset_allowed"] = True

            return """
            <h2 style='color:lime;text-align:center;margin-top:50px;'>
            Security Answer Correct ✅<br><br>
            Set a new admin password below:
            </h2>
            <form method="POST" action="/set_new_admin_password"
                  style="text-align:center;margin-top:20px;">
                <input type="password" name="new_password"
                       placeholder="New Admin Password" required
                       style="padding:10px;border-radius:6px;">
                <br><br>
                <button type="submit"
                        style="padding:10px 20px;border-radius:6px;">
                    Set New Password
                </button>
            </form>
            """

        else:

            return """
            <h2 style='
                color:red;
                text-align:center;
                margin-top:50px;
            '>

            Wrong Security Answer ❌

            </h2>
            """

    return render_template(
        "forgot_admin_password.html"
    )


@app.route("/set_new_admin_password", methods=["POST"])
def set_new_admin_password():
    """Completes the forgot-admin-password flow started above. Only
    reachable right after answering the security question correctly in
    this same session — never exposes or requires the old password."""

    if not session.pop("admin_password_reset_allowed", False):
        return redirect("/forgot_admin_password")

    new_password = request.form.get("new_password")

    if not new_password:
        return """
        <h2 style='color:red;text-align:center;margin-top:50px;'>
        New Password Cannot Be Empty ❌
        </h2>
        """

    profile = get_admin_profile()
    profile.panel_password_hash = generate_password_hash(new_password)
    db.session.commit()

    return """
    <h2 style='color:lime;text-align:center;margin-top:50px;'>
    Admin Password Updated ✅
    </h2>
    <p style='text-align:center;max-width:520px;margin:20px auto;
              padding:15px;border:1px solid #f0ad4e;border-radius:8px;
              background:#fff8e6;color:#8a6d3b;'>
    ⚠️ Also update the <code>ADMIN_PANEL_PASSWORD</code> environment
    variable in your Render/Vercel dashboard to this same new password.
    The database is what actually checks your login now — the
    environment variable is only your own reference copy, and it will
    show the old password until you update it there too.
    </p>
    <p style='text-align:center;'>
    <a href="/admin_security">Back to Admin Security</a>
    </p>
    """

@app.route("/admin_user_expenses")
@admin_required
def admin_user_expenses():

    users = User.query.all()

    expenses_count = {}

    for user in users:

        expenses_count[user.id] = Expense.query.filter_by(
            user_id=user.id
        ).count()

    return render_template(

        "admin_user_expenses.html",

        users=users,

        expenses_count=expenses_count
    )


@app.route("/view_user_expenses/<int:user_id>")
@admin_required
def view_user_expenses(user_id):

    user = User.query.get_or_404(user_id)

    expenses = Expense.query.filter_by(
        user_id=user.id
    ).all()

    return render_template(

        "view_user_expenses.html",

        user=user,

        expenses=expenses
    )

@app.route("/admin_user_management")
@login_required
def admin_user_management():

    if not session.get("is_admin"):
        return redirect("/dashboard")

    return render_template(
        "admin_user_management.html"
    )

@app.route("/admin_options")
def admin_options():

    admin_username = os.getenv("ADMIN_USERNAME")

    # agar admin login hi nahi hua
    if "admin_candidate" not in session:

        return redirect("/")

    # admin username verify
    if session["admin_candidate"] != admin_username:

        return redirect("/")

    return render_template(
        "admin_options.html",
        admin_username=admin_username
    )


# =========================
# BACKUP & RESET PANEL
# =========================

@app.route("/admin_backup")
@admin_required
def admin_backup():

    users = User.query.all()

    return render_template(
        "admin_backup.html",
        users=users
    )


# =========================
# FULL APP BACKUP
# =========================

@app.route("/full_app_backup")
@admin_required
def full_app_backup():

    # OS temp dir: writable on Render AND on Vercel's read-only
    # serverless filesystem, unlike a relative "backups" folder.
    backup_folder = tempfile.mkdtemp(prefix="spendwise_full_backup_")

    backup_zip = os.path.join(
        backup_folder,
        "full_app_backup.zip"
    )

    with zipfile.ZipFile(
        backup_zip,
        "w",
        zipfile.ZIP_DEFLATED
    ) as zipf:

        for folder_name in [

            "static/uploads",

            "static/profile_pics",

            "static/exports",

            "templates"

        ]:

            if os.path.exists(folder_name):

                for root, dirs, files in os.walk(folder_name):

                    for file in files:

                        file_path = os.path.join(
                            root,
                            file
                        )

                        zipf.write(file_path)

        # Cloudinary-hosted images (expenses + profile pictures) are
        # downloaded into the zip since they no longer live on disk.
        all_expenses_for_backup = Expense.query.all()

        for expense in all_expenses_for_backup:
            if expense.images:
                try:
                    image_list = json.loads(expense.images)
                except Exception:
                    image_list = []

                for img in image_list:
                    if isinstance(img, str) and img.startswith("http"):
                        tmp_img = download_image_to_tempfile(img)
                        if tmp_img:
                            arcname = os.path.join(
                                "cloudinary_uploads",
                                os.path.basename(img.split("?")[0])
                            )
                            zipf.write(tmp_img, arcname)
                            os.remove(tmp_img)

        for backup_user_obj in User.query.all():
            if backup_user_obj.profile_pic and backup_user_obj.profile_pic.startswith("http"):
                tmp_img = download_image_to_tempfile(backup_user_obj.profile_pic)
                if tmp_img:
                    arcname = os.path.join(
                        "cloudinary_profile_pics",
                        os.path.basename(backup_user_obj.profile_pic.split("?")[0])
                    )
                    zipf.write(tmp_img, arcname)
                    os.remove(tmp_img)

        if os.path.exists(
            "instance/expense_tracker.db"
        ):

            zipf.write(
                "instance/expense_tracker.db"
            )

    @after_this_request
    def _cleanup_full_backup(response):
        shutil.rmtree(backup_folder, ignore_errors=True)
        return response

    return send_file(

        backup_zip,

        as_attachment=True,
        download_name="full_app_backup.zip"
    )


# =========================
# PARTICULAR USER BACKUP
# =========================

@app.route("/backup_user/<int:user_id>")
@admin_required
def backup_user(user_id):

    user = User.query.get(user_id)

    if not user:

        return "User Not Found"

    # OS temp dir: writable on Render AND on Vercel's read-only
    # serverless filesystem, unlike a relative "backups" folder.
    backup_folder = tempfile.mkdtemp(prefix="spendwise_user_backup_")

    zip_name = (
        f"{user.username}_backup.zip"
    )

    zip_path = os.path.join(
        backup_folder,
        zip_name
    )

    with zipfile.ZipFile(
        zip_path,
        "w",
        zipfile.ZIP_DEFLATED
    ) as zipf:

        expenses = Expense.query.filter_by(
            user_id=user.id
        ).all()

        for expense in expenses:

            if expense.images:

                try:

                    image_list = json.loads(
                        expense.images
                    )

                    for image in image_list:

                        if isinstance(image, str) and image.startswith("http"):
                            tmp_img = download_image_to_tempfile(image)
                            if tmp_img:
                                arcname = os.path.join(
                                    "cloudinary_uploads",
                                    os.path.basename(image.split("?")[0])
                                )
                                zipf.write(tmp_img, arcname)
                                os.remove(tmp_img)
                        else:
                            img_path = os.path.join(
                                "static/uploads",
                                image
                            )

                            if os.path.exists(img_path):

                                zipf.write(img_path)

                except:

                    pass

    @after_this_request
    def _cleanup_user_backup(response):
        shutil.rmtree(backup_folder, ignore_errors=True)
        return response

    return send_file(

        zip_path,

        as_attachment=True,
        download_name=zip_name
    )


# =========================
# RESET ENTIRE APP
# =========================

@app.route(
    "/reset_entire_app",
    methods=["POST"]
)
@admin_required
def reset_entire_app():

    confirm = request.form.get(
        "confirm_text"
    )

    if confirm != "RESET EVERYTHING.....":

        return """
        <h2 style='
        color:red;
        text-align:center;
        margin-top:50px;
        '>

        Wrong Confirmation Text ❌

        </h2>
        """

    # DELETE ALL USERS

    # collect Cloudinary URLs before the rows are gone, so we can also
    # purge them from Cloudinary (local folders are cleared below as before)
    cloudinary_urls_to_delete = []

    for expense in Expense.query.all():
        if expense.images:
            try:
                for img in json.loads(expense.images):
                    if isinstance(img, str) and img.startswith("http"):
                        cloudinary_urls_to_delete.append(img)
            except Exception:
                pass

    for reset_user in User.query.all():
        if reset_user.profile_pic and reset_user.profile_pic.startswith("http"):
            cloudinary_urls_to_delete.append(reset_user.profile_pic)

    Expense.query.delete()
    SavingsGoal.query.delete()
    Commitment.query.delete()
    User.query.delete()

    db.session.commit()

    for url in cloudinary_urls_to_delete:
        delete_cloudinary_image(url)

    # CLEAR UPLOADS

    folders = [

        "static/uploads",

        "static/profile_pics",

        "static/exports"

    ]

    for folder in folders:

        if os.path.exists(folder):

            for file in os.listdir(folder):

                path = os.path.join(
                    folder,
                    file
                )

                try:

                    os.remove(path)

                except:

                    pass

    session.clear()

    return """
    <h1 style='
    color:red;
    text-align:center;
    margin-top:100px;
    font-size:60px;
    '>

    ENTIRE APP RESET SUCCESSFULLY ⚠️

    </h1>
    """

# =========================
# ACCOUNT & LOGIN RECORDS
# =========================

@app.route("/account_login_records")
@admin_required
def account_login_records():

    users = User.query.all()

    total_logins = LoginHistory.query.count()

    latest_login = (
        LoginHistory.query
        .order_by(LoginHistory.login_time.desc())
        .first()
    )

    admin_login_records = (
    LoginHistory.query
    .filter(LoginHistory.user_id.is_(None))
    .order_by(LoginHistory.login_time.desc())
    .all()
)

    return render_template(

        "account_login_records.html",

        users=users,

        total_logins=total_logins,

        latest_login=latest_login,

        admin_login_records=admin_login_records

    )

# =========================
# PARTICULAR USER RECORDS
# =========================

@app.route("/user_login_records/<int:user_id>")
@admin_required
def user_login_records(user_id):

    user = User.query.get_or_404(user_id)

    login_records = (
        LoginHistory.query
        .filter_by(user_id=user.id)
        .order_by(LoginHistory.login_time.desc())
        .all()
    )

    return render_template(

        "user_login_records.html",

        user=user,

        login_records=login_records

    )

@app.route("/delete_admin_login_record/<int:record_id>", methods=["POST"])
@admin_required
def delete_admin_login_record(record_id):

    record = (
    LoginHistory.query
    .filter(
        LoginHistory.id == record_id,
        LoginHistory.user_id.is_(None)
    )
    .first()
    )

    if record:

        db.session.delete(record)

        db.session.commit()

    return redirect("/account_login_records")


@app.route("/delete_user_login_record/<int:record_id>", methods=["POST"])
def delete_user_login_record(record_id):

    if "admin_logged_in" not in session:
        return redirect("/")

    record = LoginHistory.query.get_or_404(record_id)

    user_id = record.user_id

    db.session.delete(record)

    db.session.commit()

    return redirect(f"/user_login_records/{user_id}")

@app.route("/account_activity_center")
@admin_required
def account_activity_center():

    logs = (
        UserActivityLog.query
        .order_by(UserActivityLog.action_time.desc())
        .all()
    )

    total_created = (
        UserActivityLog.query
        .filter_by(action="ACCOUNT CREATED")
        .count()
    )

    total_deleted = (
        UserActivityLog.query
        .filter_by(action="ACCOUNT DELETED")
        .count()
    )

    total_blocked = (
        UserActivityLog.query
        .filter_by(action="ACCOUNT BLOCKED")
        .count()
    )

    total_unblocked = (
        UserActivityLog.query
        .filter_by(action="ACCOUNT UNBLOCKED")
        .count()
    )

    return render_template(

        "account_activity_center.html",

        logs=logs,

        total_created=total_created,

        total_deleted=total_deleted,

        total_blocked=total_blocked,

        total_unblocked=total_unblocked
    )

@app.route("/delete_activity_log/<int:log_id>", methods=["POST"])
@admin_required
def delete_activity_log(log_id):

    log = UserActivityLog.query.get_or_404(log_id)

    db.session.delete(log)

    db.session.commit()

    return redirect("/account_activity_center")

@app.route(
    "/delete_user_all_logs/<username>",
    methods=["POST"]
)
@admin_required
def delete_user_all_logs(username):

    UserActivityLog.query.filter_by(
        username=username
    ).delete()

    db.session.commit()

    return redirect("/account_activity_center")


@app.route(
    "/clear_all_activity_logs",
    methods=["POST"]
)
@admin_required
def clear_all_activity_logs():

    UserActivityLog.query.delete()

    db.session.commit()

    return redirect("/account_activity_center")


# ==============================
# DELETE ALL LOGIN RECORDS OF ONE USER
# ==============================

@app.route("/delete_all_user_records/<int:user_id>", methods=["POST"])
@admin_required
def delete_all_user_records(user_id):

    user = User.query.get_or_404(user_id)

    # delete login history
    LoginHistory.query.filter_by(user_id=user_id).delete()

    # delete activity logs using username
    UserActivityLog.query.filter_by(
        username=user.username
    ).delete()

    db.session.commit()

    flash(
        f"All login records of {user.username} deleted successfully!",
        "success"
    )

    return redirect(
        url_for(
            "user_login_records",
            user_id=user_id
        )
    )

# ==============================
# CLEAR ALL USER LOGIN RECORDS
# ==============================

@app.route("/clear_all_user_login_records", methods=["POST"])
@admin_required
def clear_all_user_login_records():

    UserActivityLog.query.delete()

    db.session.commit()

    return redirect("/account_login_records")


# ==============================
# CLEAR ALL ADMIN LOGIN RECORDS
# ==============================

@app.route("/clear_all_admin_login_records", methods=["POST"])
@admin_required
def clear_all_admin_login_records():

    LoginHistory.query.delete()

    db.session.commit()

    return redirect("/account_login_records")

if __name__ == "__main__":
    app.run(debug=True)