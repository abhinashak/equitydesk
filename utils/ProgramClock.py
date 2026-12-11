import os
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import pandas as pd

IST = ZoneInfo("Asia/Kolkata")


def now(tz=IST) -> datetime:
    base = datetime.now(tz)
    offset_days = float(os.getenv("APP_DATE_OFFSET_DAYS", "0"))
    return base + timedelta(days=offset_days)


def today(tz=IST) -> date:
    return now(tz).date()

def localize(aDate, tz=IST) -> date:
    return pd.Timestamp(aDate).tz_localize(tz=IST)