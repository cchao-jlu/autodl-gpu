"""Shared shutdown-time resolution for instance auto-shutdown choices.

Scheduled-resume Task 2: both the hunt-create flow (wait.py) and the resume
flow use shutdown_at_from_type to translate a shutdown choice into a concrete
datetime. TIME_PATTERN moved here from hunting_scheduler, which re-exports it
so existing imports (app.py, tests) keep working.
"""
import logging
import re
from datetime import timedelta

from gpuhunter.utils.helpers import end_of_day

logger = logging.getLogger(__name__)

TIME_PATTERN = r"^([01]\d|2[0-3]):([0-5]\d)$"

SHUTDOWN_CHOICES = ["今晚 23:59", "8 小时", "12 小时", "24 小时", "不关机", "自定义 HH:MM"]

CUSTOM_CHOICE = "自定义 HH:MM"


def shutdown_at_from_type(type_text, now, custom_text=""):
    """Resolve a shutdown choice into a datetime, or None for no shutdown.

    "今晚 23:59" -> end_of_day(now); "N 小时" -> now + N hours; "自定义 HH:MM"
    -> custom_text time today, rolling to tomorrow once that time has passed;
    invalid custom text falls back to end_of_day with a warning. Anything
    else (including "不关机") -> None.
    """
    if not isinstance(type_text, str):
        return None
    if type_text == "今晚 23:59":
        return end_of_day(now)
    if type_text.endswith("小时"):
        hours = int(re.findall(r"^\d+", type_text)[0])
        return now + timedelta(hours=hours)
    if type_text == CUSTOM_CHOICE:
        if not isinstance(custom_text, str) or not re.fullmatch(TIME_PATTERN, custom_text.strip()):
            logger.warning("自定义关机时刻 %r 非法，回退为今晚 23:59。"
                           " Custom shutdown time %r is invalid, falling back to 23:59 today.",
                           custom_text, custom_text)
            return end_of_day(now)
        hour, minute = (int(part) for part in custom_text.strip().split(":"))
        shutdown_at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if shutdown_at <= now:
            shutdown_at += timedelta(days=1)
        return shutdown_at
    return None
