import os
from dataclasses import dataclass
from pathlib import Path

DAY = 86400
HOUR = 3600


@dataclass(frozen=True)
class Config:
    token: str
    admin_ids: frozenset[int]
    trial_sec: int = 7 * DAY
    link_ttl_sec: int = 24 * HOUR
    remind_sec: int = 24 * HOUR
    db_path: str = "./data/bot.db"
    wheel_logo: str = ""  # picture for the hub of the prize wheel; none if the file is absent
    wheel_brand: str = ""  # a short word on the plaque under the wheel
    extra_chat_id: int | None = None  # optional 2nd chat (no kick; tagged after trial_sec)
    extra_chat_tag: str = ""  # optional member tag (max 16 chars, no emojis) set after trial_sec
    chat_label: str = "Основной чат"  # label for the primary chat in invite messages
    extra_chat_label: str = "Второй чат"  # label for the 2nd chat in invite messages
    expired_text: str = ""  # optional custom farewell message sent when trial expires
    followup_delay_sec: int = 1 * HOUR  # delay after expiration before sending wheel follow-up
    auto_approve: bool = False  # if True, /start approves automatically without admin buttons
    required_channel_id: str = ""  # optional channel id (-100...) or @username for sub check
    required_channel_url: str = ""  # optional invite/public URL for the "Subscribe" button
    sub_recheck_sec: int = 24 * HOUR  # delay after joining before re-checking channel subscription
    default_source_limit: int = 150  # default max unique users per sponsor link (0 = unlimited)

    @property
    def bot_id(self) -> int:
        # The part of the token before the colon is the bot's own user id.
        return int(self.token.split(":", 1)[0])


def from_env() -> Config:
    token = os.environ.get("BOT_TOKEN", "").strip()
    if ":" not in token:
        raise SystemExit("BOT_TOKEN is not set")
    admins = frozenset(
        int(part) for part in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if part
    )
    if not admins:
        raise SystemExit("ADMIN_IDS is not set")
    db_path = os.environ.get("DB_PATH", "./data/bot.db")
    raw_extra_id = os.environ.get("EXTRA_CHAT_ID", "").strip()
    return Config(
        token=token,
        admin_ids=admins,
        trial_sec=int(float(os.environ.get("TRIAL_DAYS", "7")) * DAY),
        link_ttl_sec=int(float(os.environ.get("LINK_TTL_HOURS", "24")) * HOUR),
        remind_sec=int(float(os.environ.get("REMIND_HOURS", "24")) * HOUR),
        db_path=db_path,
        # By default the logo lies next to the database, i.e. on the data volume.
        wheel_logo=os.environ.get("WHEEL_LOGO") or str(Path(db_path).parent / "wheel-logo.png"),
        wheel_brand=os.environ.get("WHEEL_BRAND", "").strip(),
        extra_chat_id=int(raw_extra_id) if raw_extra_id else None,
        extra_chat_tag=os.environ.get("EXTRA_CHAT_TAG", "").strip()[:16],
        chat_label=os.environ.get("CHAT_LABEL", "").strip() or "Основной чат",
        extra_chat_label=os.environ.get("EXTRA_CHAT_LABEL", "").strip() or "Второй чат",
        expired_text=os.environ.get("EXPIRED_TEXT", "").replace("\\n", "\n").strip(),
        followup_delay_sec=int(float(os.environ.get("FOLLOWUP_DELAY_MINUTES", "60")) * 60),
        auto_approve=(
            os.environ.get("AUTO_APPROVE", "").strip().lower() in ("1", "true", "yes", "on")
        ),
        required_channel_id=os.environ.get("REQUIRED_CHANNEL_ID", "").strip(),
        required_channel_url=os.environ.get("REQUIRED_CHANNEL_URL", "").strip(),
        sub_recheck_sec=int(float(os.environ.get("SUB_RECHECK_HOURS", "24")) * HOUR),
        default_source_limit=max(0, int(os.environ.get("SOURCE_LINK_LIMIT", "150"))),
    )
