"""All bot behaviour: requests, admin decisions, joining, reminders and removal.

`handle(update)` reacts to one Telegram update; `tick()` does the time-based work.
Both are safe to repeat: every state change is guarded by the row's current status.
"""

import json
import logging
import random
import re
import time
from datetime import UTC, datetime, timedelta, timezone
from html import escape

from bot import wheel
from bot.config import DAY, HOUR, Config
from bot.store import USED_UP, Store
from bot.tg import TgError

log = logging.getLogger("bot")
MSK = timezone(timedelta(hours=3))  # Moscow has no DST

ALLOWED_UPDATES = ["message", "callback_query", "chat_join_request", "chat_member"]

LINK_RETRY_SEC = 30  # pause after a failed link creation when Telegram names no delay
UNDELIVERED = "Не смог написать человеку: пусть отправит мне /start, пришлю ссылку."
REMIND_COOLDOWN_SEC = 600  # two admins pressing in a row must not write to everyone twice
REMIND_ALL = "remind_all"  # callback data of the button under /list
EXPORT_TXT = "export_txt"  # callback data of the export-to-txt button under /list
CHECK_SUB = "check_sub"  # callback data prefix for channel subscription re-check button
SRC_NEW = "src_new"  # callback data: start creating a new sponsor link
SRC_LIST = "src_list"  # callback data: show /sources list
SRC_INFO = "src_info"  # callback data prefix: show users for a source
SRC_REVOKE = "src_revoke"  # callback data prefix: revoke a sponsor link (blocks new joins)
SRC_RESTORE = "src_restore"  # callback data prefix: re-enable a revoked sponsor link
SRC_LIM = "sl"  # callback data prefix: open limit picker for a sponsor link
SRC_SETLIM = "slv"  # callback data prefix: set preset limit (slv:<slug>:<num>)
SRC_LIM_CUSTOM = "slc"  # callback data prefix: ask admin to type a custom numeric limit
SRC_DEL = "src_del"  # callback data prefix: delete a saved source from catalog
PANEL = "adm"  # callback data prefix for admin control panel actions
PANEL_BTN_MAIN = "🎛 Панель"
PANEL_BTN_SOURCES = "🔗 Ссылки"
PANEL_BTN_LIST = "👥 В чате"
ADMIN_REPLY_KB = {
    "keyboard": [[{"text": PANEL_BTN_MAIN}, {"text": PANEL_BTN_SOURCES}, {"text": PANEL_BTN_LIST}]],
    "resize_keyboard": True,
}
SOURCE_RE = re.compile(r"[A-Za-z0-9_-]{1,54}")
_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
    "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
    "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts",
    "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}
LINK_NOTES = {
    "sent": "",
    "undelivered": "\n" + UNDELIVERED,
    "queued": "\nСсылку пришлю человеку чуть позже: Telegram ограничил частоту создания ссылок.",
}

ADMIN_HELP = (
    "<b>Команды</b>\n"
    "/pending — заявки, которые ждут решения\n"
    "/list — кто сейчас в чате и до какого числа\n"
    "/sources — спонсорские ссылки: создание, статистика и кто откуда пришёл\n"
    "/newsource — создать новую спонсорскую ссылку\n"
    "/export — скачать список участников (активных и всех) в .txt\n"
    "/remind — ещё раз прислать ссылку всем, кого одобрили, но кто так и не вошёл "
    "(та же кнопка есть под /list)\n"
    "/extend <code>id</code> <code>дней</code> — продлить доступ\n"
    "/revoke <code>id</code> — убрать из чата досрочно или отменить одобрение\n"
    "/reset <code>id</code> — разрешить человеку подать заявку заново\n"
    "/link — разовая ссылка в чат без заявки и без срока\n"
    "/prizes — призы колеса и кто что выиграл\n"
    "/setprizes — задать призы колеса (без параметров покажу формат)\n\n"
    "Вместо id можно писать @username.\n"
    "Чат привязывается командой /bind, отправленной в самом чате.\n"
    "Второй чат (бессрочный, с тегом спустя неделю) — командой /bind2 в нём."
)


SPIN = "/hesoyam"  # what a person sends to spin the wheel; Telegram commands ignore case
MAX_PRIZES = 24
MAX_LABEL = 30  # the short text on the wheel itself
PRIZES_HELP = (
    "Каждая строка — один приз:\n"
    "<code>/setprizes\n"
    "30 | Стикерпак\n"
    "10 | Неделя в чате | +7\n"
    "1 | Мерч школы | x3</code>\n\n"
    "Первое число — вес: чем он больше, тем чаще приз выпадает.\n"
    "<code>+7</code> — я сам продлю победителю доступ в чат на 7 дней.\n"
    "<code>x3</code> — таких призов всего три, потом он перестанет выпадать.\n"
    "<code>=Коротко</code> — подпись на самом колесе, если название длинное.\n"
    "<code>-</code> — пустой сектор: человеку ничего не полагается.\n"
    "Остальные призы вручает администратор: я напишу, кто что выиграл.\n\n"
    "/setprizes off — выключить колесо."
)


def parse_prizes(text: str) -> tuple[list[dict], str | None]:
    """Prizes from the lines of /setprizes, or the reason the text cannot be read."""
    prizes = []
    for number, line in enumerate((part.strip() for part in text.splitlines()), 1):
        if not line:
            continue
        fields = [field.strip() for field in line.split("|")]
        if len(fields) < 2 or not fields[0].isdigit() or not 1 <= int(fields[0]) <= 100000:
            return [], f"Строка {number}: в начале нужен вес — целое число от 1, затем «|»."
        if not 1 <= len(fields[1]) <= 60:
            return [], f"Строка {number}: название приза — от 1 до 60 символов."
        prize = {"title": fields[1], "weight": int(fields[0]), "days": 0, "left": None}
        for extra in fields[2:]:
            if match := re.fullmatch(r"\+\s*(\d{1,3})", extra):
                prize["days"] = int(match[1])
            elif match := re.fullmatch(r"[xXхХ×]\s*(\d{1,6})", extra):
                prize["left"] = int(match[1])
            elif extra.startswith("=") and 1 <= len(extra[1:].strip()) <= MAX_LABEL:
                prize["label"] = extra[1:].strip()
            elif extra in ("-", "—", "–"):
                prize["empty"] = True
            elif extra:
                return [], (
                    f"Строка {number}: не понял «{escape(extra)}». Можно +дней, xКоличество, "
                    f"=подпись на колесе (до {MAX_LABEL} символов) или «-» для пустого сектора."
                )
        if prize["days"] > 365 or prize["left"] == 0:
            return [], f"Строка {number}: дней — не больше 365, количество — от 1."
        if prize["days"] and prize.get("empty"):
            return [], f"Строка {number}: пустой сектор не может продлевать доступ."
        prizes.append(prize)
    if not prizes:
        return [], "Не нашёл ни одного приза."
    if len(prizes) > MAX_PRIZES:
        return [], f"Слишком много призов: на колесо помещается не больше {MAX_PRIZES}."
    return prizes, None


def when(ts: int) -> str:
    return datetime.fromtimestamp(ts, UTC).astimezone(MSK).strftime("%d.%m в %H:%M МСК")


def days_word(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} день"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return f"{n} дня"
    return f"{n} дней"


def person(row) -> str:
    name = escape(row["display_name"])
    user = f" (@{escape(row['username'])})" if row["username"] else ""
    return f"{name}{user}, id <code>{row['tg_user_id']}</code>"


def clean_source(raw: str) -> str | None:
    token = (raw or "").strip().split(maxsplit=1)[0] if (raw or "").strip() else ""
    if not token:
        return None
    return token if SOURCE_RE.fullmatch(token) else None


def slugify_source(text: str) -> str:
    """Turn any Russian/Latin sponsor title into a valid Telegram deep-link payload."""
    out = []
    for ch in text.lower():
        if ch in _TRANSLIT:
            out.append(_TRANSLIT[ch])
        elif ch.isascii() and (ch.isalnum() or ch in ("_", "-")):
            out.append(ch)
        else:
            out.append("_")
    slug = re.sub(r"_+", "_", "".join(out)).strip("_-")[:40]
    return slug or "ref"


def source_tag(row) -> str:
    src = row["source"] if "source" in row.keys() else None
    return f" [источник: <code>{escape(src)}</code>]" if src else ""


class Service:
    def __init__(self, api, store: Store, cfg: Config, clock=time.time, rng=None, sleep=time.sleep):
        self.api = api
        self.store = store
        self.cfg = cfg
        self._clock = clock
        self._sleep = sleep
        self.rng = rng or random.SystemRandom()  # draws the prize
        self.links_after = 0  # no link creation before this moment (rate limit)
        self.extra_tag_warned = False  # warn admins at most once about missing tag rights
        self.sub_check_warned = False  # warn admins at most once if channel sub check fails
        self.bot_username = ""  # populated on startup from getMe
        self._awaiting_source: set[int] = set()  # admins currently typing a new sponsor name
        self._awaiting_source_limit: dict[int, str] = {}  # admin_id -> slug awaiting custom limit
        self._awaiting_user_lookup: set[int] = set()  # admins typing @username/id for user actions

    def now(self) -> int:
        return int(self._clock())

    @property
    def chat_id(self) -> int | None:
        value = self.store.get_setting("chat_id")
        return int(value) if value else None

    @property
    def extra_chat_id(self) -> int | None:
        value = self.store.get_setting("extra_chat_id")
        return int(value) if value else self.cfg.extra_chat_id

    @property
    def required_channel(self) -> int | str | None:
        raw = self.cfg.required_channel_id.strip()
        if not raw:
            return None
        return int(raw) if raw.lstrip("-").isdigit() else raw

    @property
    def required_channel_url(self) -> str:
        if self.cfg.required_channel_url:
            return self.cfg.required_channel_url
        raw = self.cfg.required_channel_id.strip()
        if raw.startswith("@"):
            return f"https://t.me/{raw.lstrip('@')}"
        return ""

    # --- sending ------------------------------------------------------------------------

    def send(self, chat_id: int, text: str, **extra) -> bool:
        """False when the message could not be delivered (e.g. the person blocked the bot)."""
        for attempt in range(2):
            try:
                self.api.call(
                    "sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
                    disable_web_page_preview=True, **extra,
                )  # fmt: skip
                return True
            except TgError as exc:
                if exc.retry_after and attempt == 0:
                    log.warning(
                        "sendMessage to %s rate-limited, sleeping %ss", chat_id, exc.retry_after + 1
                    )
                    self._sleep(exc.retry_after + 1)
                    continue
                log.warning("sendMessage to %s failed: %s", chat_id, exc)
                return False
        return False

    def tell_admins(self, text: str, **extra) -> None:
        for admin_id in sorted(self.cfg.admin_ids):
            self.send(admin_id, text, **extra)

    # --- dispatch -----------------------------------------------------------------------

    def handle(self, update: dict) -> None:
        if message := update.get("message"):
            self.on_message(message)
        elif query := update.get("callback_query"):
            self.on_callback(query)
        elif request := update.get("chat_join_request"):
            self.on_join_request(request)
        elif change := update.get("chat_member"):
            self.on_chat_member(change)

    def on_message(self, message: dict) -> None:
        sender = message.get("from") or {}
        text = (message.get("text") or "").strip()
        if sender.get("is_bot") or "id" not in sender or not text:
            return
        chat = message["chat"]
        is_admin = sender["id"] in self.cfg.admin_ids

        if chat["type"] == "private" and is_admin:
            if text == PANEL_BTN_MAIN:
                self._clear_admin_prompts(sender["id"])
                self.cmd_panel(sender["id"])
                return
            if text == PANEL_BTN_SOURCES:
                self._clear_admin_prompts(sender["id"])
                self.cmd_sources(sender["id"], [])
                return
            if text == PANEL_BTN_LIST:
                self._clear_admin_prompts(sender["id"])
                self.cmd_list(sender["id"], [])
                return

        if chat["type"] == "private" and is_admin and sender["id"] in self._awaiting_source:
            self._awaiting_source.discard(sender["id"])
            if text.lower().split("@", 1)[0] == "/cancel":
                self.send(sender["id"], "Создание спонсорской ссылки отменено.")
                return
            if not text.startswith("/"):
                self._create_source_from_text(sender["id"], text)
                return

        if chat["type"] == "private" and is_admin and sender["id"] in self._awaiting_source_limit:
            slug = self._awaiting_source_limit.pop(sender["id"])
            if text.lower().split("@", 1)[0] == "/cancel":
                self.send(sender["id"], "Изменение лимита отменено.")
                return
            if not text.startswith("/"):
                self._apply_custom_limit(sender["id"], slug, text)
                return

        if chat["type"] == "private" and is_admin and sender["id"] in self._awaiting_user_lookup:
            self._awaiting_user_lookup.discard(sender["id"])
            if text.lower().split("@", 1)[0] == "/cancel":
                self.send(sender["id"], "Поиск участника отменён.")
                return
            if not text.startswith("/"):
                self._show_user_card(sender["id"], text.split()[0])
                return

        if not text.startswith("/"):
            return
        command, rest = (text.split(maxsplit=1) + [""])[:2]  # a newline ends a command too
        command = command.split("@", 1)[0].lower()
        args = rest.split()

        if chat["type"] != "private":
            if is_admin:
                if command == "/bind":
                    self.bind(chat)
                elif command == "/bind2":
                    self.bind_extra(chat)
            return
        if not is_admin:
            if command == "/start":
                self.on_start(sender, source=clean_source(rest))
            elif command == SPIN:
                self.on_spin(sender)
            return
        if command == SPIN:
            self.demo_spin(sender["id"])
            return
        if command == "/setprizes":
            self.cmd_setprizes(sender["id"], rest)
            return
        if command == "/newsource":
            self.cmd_newsource(sender["id"], rest)
            return
        if command in ("/start", "/menu", "/panel"):
            self.cmd_panel(sender["id"], show_reply_kb=True)
            return
        if command == "/help":
            self.send(sender["id"], ADMIN_HELP)
            return

        handlers = {
            "/pending": self.cmd_pending,
            "/list": self.cmd_list,
            "/sources": self.cmd_sources,
            "/export": self.cmd_export,
            "/remind": self.cmd_remind,
            "/extend": self.cmd_extend,
            "/revoke": self.cmd_revoke,
            "/reset": self.cmd_reset,
            "/link": self.cmd_link,
            "/prizes": self.cmd_prizes,
        }
        if command in handlers:
            handlers[command](sender["id"], args)
        else:
            self.send(sender["id"], ADMIN_HELP)

    # --- binding the chat ---------------------------------------------------------------

    def bind(self, chat: dict) -> None:
        chat_id = chat["id"]
        try:
            me = self.api.call("getChatMember", chat_id=chat_id, user_id=self.cfg.bot_id)
        except TgError as exc:
            self.send(chat_id, f"Не получилось проверить мои права: {escape(exc.description)}")
            return
        missing = []
        if me.get("status") != "administrator":
            missing.append("сделать меня администратором")
        else:
            if not me.get("can_invite_users"):
                missing.append("разрешить «Пригласительные ссылки»")
            if not me.get("can_restrict_members"):
                missing.append("разрешить «Блокировка пользователей»")
        if chat["type"] != "supergroup":
            missing.append("превратить группу в супергруппу (например, включить историю чата "
                           "для новых участников)")  # fmt: skip
        if missing:
            self.send(chat_id, "Привязать чат пока нельзя. Нужно: " + "; ".join(missing) + ".")
            return
        self.store.set_setting("chat_id", str(chat_id))
        self.store.set_setting("chat_title", chat.get("title") or "")
        self.send(chat_id, "Чат привязан. Заявки принимаю в личных сообщениях.")

    def bind_extra(self, chat: dict) -> None:
        chat_id = chat["id"]
        if chat_id == self.chat_id:
            self.send(chat_id, "Этот чат уже привязан как основной.")
            return
        try:
            me = self.api.call("getChatMember", chat_id=chat_id, user_id=self.cfg.bot_id)
        except TgError as exc:
            self.send(chat_id, f"Не получилось проверить мои права: {escape(exc.description)}")
            return
        missing = []
        if me.get("status") != "administrator":
            missing.append("сделать меня администратором")
        else:
            if not me.get("can_invite_users"):
                missing.append("разрешить «Пригласительные ссылки»")
            if not me.get("can_manage_tags"):
                missing.append("разрешить «Управление тегами»")
        if chat["type"] != "supergroup":
            missing.append("превратить группу в супергруппу (например, включить историю чата "
                           "для новых участников)")  # fmt: skip
        if missing:
            self.send(
                chat_id, "Привязать второй чат пока нельзя. Нужно: " + "; ".join(missing) + "."
            )
            return
        self.store.set_setting("extra_chat_id", str(chat_id))
        self.store.set_setting("extra_chat_title", chat.get("title") or "")
        self.extra_tag_warned = False
        tag_note = (
            f" Спустя {days_word(self.cfg.trial_sec // DAY)} буду ставить участникам тег "
            f"«{escape(self.cfg.extra_chat_tag)}»."
            if self.cfg.extra_chat_tag
            else ""
        )
        self.send(chat_id, f"Второй чат привязан. Из него никого не удаляю.{tag_note}")

    # --- a person asks for access -------------------------------------------------------

    # --- channel subscription check -----------------------------------------------------

    def check_subscribed(self, user_id: int) -> bool | None:
        """True if subscribed (or no channel required), False if not, None on API error."""
        channel = self.required_channel
        if channel is None:
            return True
        try:
            member = self.api.call("getChatMember", chat_id=channel, user_id=user_id)
        except TgError as exc:
            log.warning("getChatMember(%s, %s) failed: %s", channel, user_id, exc)
            if not self.sub_check_warned:
                self.sub_check_warned = True
                self.tell_admins(
                    f"Не удалось проверить подписку на канал ({escape(str(channel))}): "
                    f"{escape(exc.description)}\n"
                    "Проверьте, что бот добавлен администратором в этот канал."
                )
            return None
        self.sub_check_warned = False
        status = member.get("status")
        if status in ("member", "administrator", "creator"):
            return True
        if status == "restricted":
            return bool(member.get("is_member"))
        return False

    def send_sub_prompt(self, user_id: int, source: str | None = None) -> None:
        rows = []
        if url := self.required_channel_url:
            rows.append([{"text": "Подписаться на канал", "url": url}])
        rows.append(
            [{"text": "Я подписался — проверить", "callback_data": f"{CHECK_SUB}:{source or ''}"}]
        )
        self.send(
            user_id,
            "Чтобы получить пробный доступ в чат, подпишитесь на наш канал, "
            "а затем нажмите кнопку проверки ниже.",
            reply_markup={"inline_keyboard": rows},
        )

    def _auto_approve(self, user_id: int) -> None:
        now = self.now()
        if not self.store.move(
            user_id, "pending", status="approved", decided_at=now, decided_by=self.cfg.bot_id
        ):
            return
        row = self.store.get(user_id)
        note = LINK_NOTES[self.send_link(row)]
        self.tell_admins(f"Заявка одобрена автоматически: {person(row)}{source_tag(row)}{note}")

    def _check_source_allowed(self, source: str | None) -> str | None:
        """Return a rejection message if the sponsor link is revoked or exhausted, else None."""
        if not source:
            return None
        saved = self.store.get_source(source)
        if saved is None:
            return None
        if saved["revoked_at"] is not None:
            return "Эта пригласительная ссылка больше недействительна."
        max_uses = saved["max_uses"]
        if max_uses > 0 and self.store.count_source_uses(source) >= max_uses:
            return "Лимит переходов по этой ссылке исчерпан."
        return None

    def on_start(self, sender: dict, source: str | None = None) -> None:
        user_id = sender["id"]
        row = self.store.get(user_id)
        status = row["status"] if row else None

        if status == "pending":
            if self.cfg.auto_approve and self.chat_id is not None:
                sub = self.check_subscribed(user_id)
                if sub is False:
                    self.send_sub_prompt(user_id, source or row["source"])
                    return
                if sub is None:
                    self.send(user_id, "Не удалось проверить подписку на канал. Попробуйте позже.")
                    return
                self._auto_approve(user_id)
            else:
                self.send(user_id, "Заявка уже у администратора. Как только он решит — напишу.")
        elif status == "approved":
            self.send_link(self.store.get(user_id))
        elif status == "active":
            self.send(user_id, f"Доступ в чат открыт до {when(row['expires_at'])}.")
        elif status in USED_UP:
            self.send(user_id, "Пробный доступ уже был использован, выдать его повторно нельзя.")
        elif self.chat_id is None:
            self.send(user_id, "Бот ещё настраивается. Попробуйте позже.")
        else:
            if rejection := self._check_source_allowed(source):
                self.send(user_id, rejection)
                return
            sub = self.check_subscribed(user_id)
            if sub is False:
                self.send_sub_prompt(user_id, source)
                return
            if sub is None:
                self.send(user_id, "Не удалось проверить подписку на канал. Попробуйте позже.")
                return
            name = (
                " ".join(
                    part for part in (sender.get("first_name"), sender.get("last_name")) if part
                )
                or sender.get("username")
                or f"id {user_id}"
            )
            self.store.request(user_id, sender.get("username"), name[:128], self.now(), source)
            if self.cfg.auto_approve:
                self._auto_approve(user_id)
                return
            row = self.store.get(user_id)
            self.send(
                user_id,
                "Заявка отправлена администратору. Когда её одобрят, я пришлю ссылку в чат. "
                f"Доступ — на {days_word(self.cfg.trial_sec // DAY)} с момента входа.",
            )
            self.tell_admins(
                f"Заявка в чат: {person(row)}{source_tag(row)}",
                reply_markup={
                    "inline_keyboard": [
                        [
                            {"text": "Одобрить", "callback_data": f"ok:{user_id}"},
                            {"text": "Отклонить", "callback_data": f"no:{user_id}"},
                        ]
                    ]
                },
            )

    def _make_join_link(self, chat_id: int, name: str, expires: int, now: int) -> str | None:
        if now < self.links_after:
            return None
        try:
            created = self.api.call(
                "createChatInviteLink", chat_id=chat_id, name=name[:32],
                expire_date=expires, creates_join_request=True,
            )  # fmt: skip
            return created["invite_link"]
        except TgError as exc:
            self.links_after = now + (exc.retry_after or LINK_RETRY_SEC) + 1
            log.warning("createChatInviteLink for %s failed: %s", chat_id, exc)
            return None

    def send_link(self, row, retrying: bool = False, remind: bool = False) -> str:
        """Send personal join link(s), making new ones when missing or expired.

        Returns "sent", "undelivered" (the person cannot be written to) or "queued": Telegram
        limits how often links are created, so `tick` makes the link later and sends it then.
        `remind` words the message as a reminder to someone who already got a link once.
        """
        user_id = row["tg_user_id"]
        now = self.now()
        extra_chat_id = self.extra_chat_id
        link = row["invite_link"]
        extra_link = row["extra_invite_link"]
        expires = row["link_expires_at"] or 0
        stale = expires <= now + 60
        if stale:
            link = None
            extra_link = None
            expires = now + self.cfg.link_ttl_sec

        need_main = link is None
        need_extra = extra_chat_id is not None and extra_link is None
        if need_main:
            link = self._make_join_link(self.chat_id, f"trial {user_id}", expires, now)
        if need_extra and link is not None:
            extra_link = self._make_join_link(extra_chat_id, f"extra {user_id}", expires, now)

        if link is None or (extra_chat_id is not None and extra_link is None):
            # Save whatever link was created and leave the row for `tick` to finish.
            self.store.move(
                user_id, "approved", invite_link=link, extra_invite_link=extra_link,
                link_expires_at=expires if link else None,
                remind=1 if remind else row["remind"],
            )  # fmt: skip
            if not retrying:
                self.send(
                    user_id,
                    "Заявка одобрена. Ссылку в чат пришлю чуть позже — обычно в течение "
                    "нескольких минут, ничего нажимать не нужно.",
                )
            return "queued"

        if need_main or need_extra:
            self.store.move(
                user_id, "approved", invite_link=link, extra_invite_link=extra_link,
                link_expires_at=expires, remind=0,
            )  # fmt: skip

        days_text = days_word(self.cfg.trial_sec // DAY)
        if extra_link:
            intro = (
                "Напоминаем: заявка одобрена, а вы ещё не вошли в чат. "
                f"Персональные ссылки (только для вас, действуют до {when(expires)}):"
                if remind
                else "Заявка одобрена. Персональные ссылки (только для вас, действуют сутки):"
            )
            main_label = escape(self.cfg.chat_label)
            extra_label = escape(self.cfg.extra_chat_label)
            text = (
                f"{intro}\n\n"
                f"{main_label} (доступ на {days_text} с момента входа):\n{link}\n\n"
                f"{extra_label} (доступ бессрочный):\n{extra_link}\n\n"
                "Нажмите ссылки и подайте запросы на вступление — я подтвержу их сразу."
            )
        else:
            intro = (
                "Напоминаем: заявка одобрена, а вы ещё не вошли в чат. "
                f"Ссылка (только для вас, действует до {when(expires)}):\n"
                if remind
                else "Заявка одобрена. Ссылка в чат (только для вас, действует сутки):\n"
            )
            text = (
                f"{intro}{link}\n\n"
                "Нажмите её и подайте запрос на вступление — я подтвержу его сразу. "
                f"Доступ продлится {days_text} с момента входа."
            )
        delivered = self.send(user_id, text)
        return "sent" if delivered else "undelivered"

    # --- prize wheel --------------------------------------------------------------------

    def prizes(self) -> list[dict]:
        return json.loads(self.store.get_setting("prizes") or "[]")

    def draw(self, prizes: list[dict]) -> int | None:
        """Index of a prize picked by weight among those still in stock."""
        available = [index for index, prize in enumerate(prizes) if prize["left"] != 0]
        if not available:
            return None
        return self.rng.choices(available, weights=[prizes[i]["weight"] for i in available])[0]

    def show_wheel(
        self, chat_id: int, prizes: list[dict], index: int, intro: str, result: str
    ) -> bool:
        """The spinning wheel with the result under a spoiler, or plain text if the picture
        cannot be made or sent. False when the person could not be written to at all."""
        try:
            data = wheel.render(
                [prize.get("label") or prize["title"] for prize in prizes],
                index, self.rng.uniform(-0.35, 0.35),
                logo=self.cfg.wheel_logo, brand=self.cfg.wheel_brand,
            )  # fmt: skip
            self.api.upload(
                "sendAnimation", {"animation": ("wheel.gif", data, "image/gif")},
                chat_id=chat_id, parse_mode="HTML",
                caption=f"{intro}\n<tg-spoiler>{result}</tg-spoiler>",
            )  # fmt: skip
            return True
        except TgError as exc:
            log.warning("sendAnimation to %s failed: %s", chat_id, exc)
        except Exception:  # the prize is drawn already: a broken picture must not lose it
            log.exception("wheel picture failed")
        return self.send(chat_id, f"{intro}\n{result}")

    def on_spin(self, sender: dict) -> None:
        user_id = sender["id"]
        row = self.store.get(user_id)
        if row is None or not row["joined_at"]:
            self.send(user_id, "Этот код срабатывает только у тех, кто вошёл в чат по моей ссылке.")
            return
        if (spin := self.store.get_spin(user_id)) and spin["days"] >= 0:
            self.send(
                user_id, f"Чит-код уже использован. Ваш приз: <b>{escape(spin['prize'])}</b>."
            )
            return
        prizes = self.prizes()
        if not prizes:
            self.send(user_id, "Колесо пока не запущено.")
            return
        index = self.draw(prizes)
        if index is None:
            self.send(user_id, "Призы закончились.")
            return
        prize = prizes[index]
        empty = bool(prize.get("empty"))
        if empty:
            self.show_wheel(
                user_id,
                prizes,
                index,
                "Чит-код принят. Колесо крутится…",
                "В этот раз без приза — так выпало колесо. "
                "Но у тебя есть ещё попытка — отправляй /HESOYAM снова!",
            )
            return
        if not self.store.add_spin(user_id, prize["title"], prize["days"], self.now()):
            return
        if prize["left"] is not None:
            prize["left"] -= 1
            self.store.set_setting("prizes", json.dumps(prizes, ensure_ascii=False))

        title = escape(prize["title"])
        outcome = "Администратор напишет вам, чтобы вручить приз."
        admin_note = "Приз нужно вручить."
        if prize["days"] and row["status"] == "active":
            expires = row["expires_at"] + prize["days"] * DAY
            if self.store.move(
                user_id, "active", expires_at=expires, reminded_at=None, fail_notified=0
            ):
                self.store.mark_spin_applied(user_id)
                outcome = f"Доступ в чат продлён до {when(expires)}."
                admin_note = f"Доступ продлил сам — теперь до {when(expires)}."
        elif prize["days"]:
            admin_note = (
                f"Приз — {days_word(prize['days'])} в чате, но человек уже не в чате: "
                "продлить сам не могу, решите вручную."
            )
        result = f"Ваш приз: <b>{title}</b>\n{outcome}"
        delivered = self.show_wheel(
            user_id, prizes, index, "Чит-код принят. Колесо крутится…", result
        )  # fmt: skip
        if not delivered:
            admin_note += "\nНе смог написать человеку о выигрыше."
        self.tell_admins(f"Колесо: {person(row)}\nПриз: <b>{title}</b>\n{admin_note}")

    def demo_spin(self, admin_id: int) -> None:
        """An admin's own spin: shows the wheel, records nothing, takes no prize from stock."""
        prizes = self.prizes()
        index = self.draw(prizes)
        if index is None:
            self.send(admin_id, "Призов нет: задайте их командой /setprizes.")
            return
        self.show_wheel(
            admin_id, prizes, index, "Пробный прокрут: в розыгрыш не записан.",
            f"Выпало: <b>{escape(prizes[index]['title'])}</b>",
        )  # fmt: skip

    def cmd_prizes(self, admin_id: int, args: list[str]) -> None:
        prizes = self.prizes()
        if not prizes:
            self.send(admin_id, "Колесо выключено: призов нет.\n\n" + PRIZES_HELP)
            return
        in_stock = sum(prize["weight"] for prize in prizes if prize["left"] != 0)
        lines = []
        for number, prize in enumerate(prizes, 1):
            if prize["left"] == 0:
                note = "закончился"
            else:
                note = f"шанс {prize['weight'] * 100 / in_stock:.1f}%"
                if prize["left"] is not None:
                    note += f", осталось {prize['left']}"
            if prize["days"]:
                note += f", продлеваю сам на {days_word(prize['days'])}"
            if prize.get("empty"):
                note += ", пустой сектор"
            if prize.get("label"):
                note += f", на колесе «{escape(prize['label'])}»"
            lines.append(f"{number}. {escape(prize['title'])} — {note}")
        spins = self.store.spins()
        lines.append(f"\n<b>Крутили: {len(spins)}</b>")
        for spin in spins:
            done = "выдан" if spin["applied"] else "вручить"
            if spin["days"] < 0:
                done = "без приза"
            lines.append(f"• {person(spin)} — {escape(spin['prize'])} ({done})")
        self.send_long(
            admin_id, "<b>Призы колеса</b> — ученик крутит командой /HESOYAM, один раз", lines
        )

    def cmd_setprizes(self, admin_id: int, text: str) -> None:
        if not text.strip():
            self.send(admin_id, PRIZES_HELP)
            return
        if text.strip().lower() == "off":
            self.store.set_setting("prizes", "[]")
            self.send(admin_id, "Колесо выключено. Уже выигранные призы остались в /prizes.")
            return
        prizes, error = parse_prizes(text)
        if error:
            self.send(admin_id, f"{error}\n\n{PRIZES_HELP}")
            return
        self.store.set_setting("prizes", json.dumps(prizes, ensure_ascii=False))
        self.send(
            admin_id,
            f"Призов на колесе: {len(prizes)}. Проверьте список: /prizes, "
            "пробный прокрут — /HESOYAM.",
        )

    # --- an admin decides ---------------------------------------------------------------

    def on_callback(self, query: dict) -> None:
        sender = query["from"]
        admin_id = sender["id"]
        action, _, raw_id = (query.get("data") or "").partition(":")
        if action == CHECK_SUB:
            sub = self.check_subscribed(admin_id)
            if sub is False:
                self.answer(query, "Подписка пока не найдена. Подпишитесь и нажмите ещё раз.")
                return
            if sub is None:
                self.answer(query, "Не удалось проверить подписку, попробуйте позже.")
                return
            self.answer(query, "Подписка подтверждена!")
            message = query.get("message") or {}
            if "message_id" in message:
                self.safe(
                    "editMessageReplyMarkup", chat_id=message["chat"]["id"],
                    message_id=message["message_id"], reply_markup={"inline_keyboard": []},
                )  # fmt: skip
            self.on_start(sender, source=clean_source(raw_id))
            return
        if action == PANEL and admin_id in self.cfg.admin_ids:
            self._on_panel_callback(query, admin_id, raw_id)
            return
        if action == EXPORT_TXT and admin_id in self.cfg.admin_ids:
            self.answer(query, "Готовлю файл")
            self.cmd_export(admin_id, [])
            return
        if action == SRC_NEW and admin_id in self.cfg.admin_ids:
            self.answer(query, "Введите название")
            self._prompt_new_source(admin_id)
            return
        if action == SRC_LIST and admin_id in self.cfg.admin_ids:
            self.answer(query, "Обновляю")
            self.cmd_sources(admin_id, [])
            return
        if action == SRC_INFO and admin_id in self.cfg.admin_ids:
            self.answer(query, "Загружаю")
            self.cmd_sources(admin_id, [raw_id])
            return
        if action == SRC_REVOKE and admin_id in self.cfg.admin_ids:
            if self.store.revoke_source(raw_id, self.now()):
                self.answer(query, "Ссылка отозвана")
                self.cmd_sources(admin_id, [raw_id])
            else:
                self.answer(query, "Ссылка уже отозвана")
            return
        if action == SRC_RESTORE and admin_id in self.cfg.admin_ids:
            if self.store.restore_source(raw_id):
                self.answer(query, "Ссылка восстановлена")
                self.cmd_sources(admin_id, [raw_id])
            else:
                self.answer(query, "Ссылка уже активна")
            return
        if action == SRC_LIM and admin_id in self.cfg.admin_ids:
            self.answer(query, "Выберите лимит")
            self._show_limit_picker(admin_id, raw_id)
            return
        if action == SRC_SETLIM and admin_id in self.cfg.admin_ids:
            slug, _, raw_num = raw_id.rpartition(":")
            if slug and raw_num.isdigit() and self.store.set_source_limit(slug, int(raw_num)):
                lim = int(raw_num)
                self.answer(query, f"Лимит: {lim}" if lim > 0 else "Лимит снят")
                self.cmd_sources(admin_id, [slug])
            else:
                self.answer(query, "Не удалось обновить лимит")
            return
        if action == SRC_LIM_CUSTOM and admin_id in self.cfg.admin_ids:
            if self.store.get_source(raw_id) is None:
                self.answer(query, "Ссылка не найдена")
                return
            self._awaiting_source.discard(admin_id)
            self._awaiting_source_limit[admin_id] = raw_id
            self.answer(query, "Введите число")
            self.send(
                admin_id,
                f"Отправьте новый лимит для ссылки <code>{escape(raw_id)}</code> "
                "(целое число, например <code>75</code>, или <code>0</code> — без лимита).\n"
                "Для отмены — /cancel.",
            )
            return
        if action == SRC_DEL and admin_id in self.cfg.admin_ids:
            if self.store.delete_source(raw_id):
                self.answer(query, "Ссылка удалена из списка")
                self.send(
                    admin_id,
                    f"Ссылка <code>{escape(raw_id)}</code> удалена из списка "
                    "(история уже пришедших участников сохранена).",
                )
            else:
                self.answer(query, "Уже удалена")
            return
        if action == REMIND_ALL and admin_id in self.cfg.admin_ids:
            self.answer(query, "Рассылаю")
            # The count on the button is stale after this press: take the button away.
            message = query.get("message") or {}
            if "message_id" in message:
                self.safe(
                    "editMessageReplyMarkup", chat_id=message["chat"]["id"],
                    message_id=message["message_id"], reply_markup={"inline_keyboard": []},
                )  # fmt: skip
            self.cmd_remind(admin_id, [])
            return
        if admin_id not in self.cfg.admin_ids or action not in ("ok", "no") or not raw_id.isdigit():
            self.answer(query, "Недоступно")
            return
        user_id = int(raw_id)
        now = self.now()
        new_status = "approved" if action == "ok" else "rejected"
        moved = self.store.move(
            user_id, "pending", status=new_status, decided_at=now, decided_by=admin_id
        )
        row = self.store.get(user_id)
        if row is None:
            self.answer(query, "Заявка не найдена")
            return
        if not moved:
            self.answer(query, "Заявка уже обработана")
            self.mark_decided(query, row)
            return

        note = ""
        if action == "ok":
            note = LINK_NOTES[self.send_link(row)]
        else:
            self.send(user_id, "К сожалению, заявку отклонили.")
        self.answer(query, "Одобрено" if action == "ok" else "Отклонено")
        self.mark_decided(query, self.store.get(user_id), note)

    def answer(self, query: dict, text: str) -> None:
        try:
            self.api.call("answerCallbackQuery", callback_query_id=query["id"], text=text)
        except TgError:
            pass

    def mark_decided(self, query: dict, row, note: str = "") -> None:
        """Replace the buttons under the request with its outcome."""
        message = query.get("message") or {}
        if "message_id" not in message:
            return
        outcome = {"approved": "одобрена", "rejected": "отклонена"}.get(row["status"])
        outcome = f"Заявка {outcome}" if outcome else f"Статус: {row['status']}"
        try:
            self.api.call(
                "editMessageText", chat_id=message["chat"]["id"],
                message_id=message["message_id"], parse_mode="HTML",
                text=f"{outcome}: {person(row)}{note}",
            )  # fmt: skip
        except TgError:
            pass

    # --- joining and leaving ------------------------------------------------------------

    def on_join_request(self, request: dict) -> None:
        chat_id = request["chat"]["id"]
        link = request.get("invite_link") or {}
        # Only requests that came through this bot's own links are ours to decide; the chat
        # may have other join-request links handled by people.
        if (link.get("creator") or {}).get("id") != self.cfg.bot_id:
            return
        user_id = request["from"]["id"]
        row = self.store.get(user_id)
        if chat_id == self.extra_chat_id:
            if (
                row is None
                or row["status"] not in ("approved", "active")
                or row["extra_joined_at"] is not None
            ):
                self.safe("declineChatJoinRequest", chat_id=chat_id, user_id=user_id)
                return
            try:
                self.api.call("approveChatJoinRequest", chat_id=chat_id, user_id=user_id)
            except TgError as exc:
                log.error("approveChatJoinRequest (extra) for %s failed: %s", user_id, exc)
                return
            self.store.set_extra_joined(user_id, self.now())
            if row["extra_invite_link"]:
                self.safe(
                    "revokeChatInviteLink", chat_id=chat_id, invite_link=row["extra_invite_link"]
                )
            return
        if chat_id != self.chat_id:
            return
        if row is None or row["status"] != "approved":
            # Someone else used a forwarded link, or the approval was revoked.
            self.safe("declineChatJoinRequest", chat_id=chat_id, user_id=user_id)
            return
        try:
            self.api.call("approveChatJoinRequest", chat_id=chat_id, user_id=user_id)
        except TgError as exc:
            log.error("approveChatJoinRequest for %s failed: %s", user_id, exc)
            return
        now = self.now()
        expires = now + self.cfg.trial_sec
        self.store.move(user_id, "approved", status="active", joined_at=now, expires_at=expires)
        if row["invite_link"]:
            self.safe("revokeChatInviteLink", chat_id=chat_id, invite_link=row["invite_link"])
        self.send(user_id, f"Добро пожаловать! Доступ в чат открыт до {when(expires)}.")

    def on_chat_member(self, change: dict) -> None:
        chat_id = change["chat"]["id"]
        member = change.get("new_chat_member") or {}
        user_id = (member.get("user") or {}).get("id")
        if user_id is None:
            return
        if chat_id == self.extra_chat_id:
            if member.get("status") == "member":
                self.store.set_extra_joined(user_id, self.now())
            return
        if chat_id != self.chat_id or member.get("status") not in ("left", "kicked"):
            return
        # Our own removals change the status first, so only a real early exit matches here.
        if self.store.move(user_id, "active", status="left", removed_at=self.now()):
            row = self.store.get(user_id)
            self.tell_admins(f"Вышел из чата до конца срока: {person(row)}")

    def safe(self, method: str, **params) -> bool:
        try:
            self.api.call(method, **params)
            return True
        except TgError as exc:
            log.warning("%s failed: %s", method, exc)
            return False

    # --- time-based work ----------------------------------------------------------------

    def tick(self) -> None:
        now = self.now()
        chat_id = self.chat_id
        if chat_id is None:
            return
        for row in self.store.awaiting_link(extra_chat=self.extra_chat_id is not None):
            if now < self.links_after:
                break
            if self.send_link(row, retrying=True, remind=bool(row["remind"])) == "undelivered":
                self.tell_admins(f"{UNDELIVERED}\n{person(row)}")
        for row in self.store.to_remind(now, self.cfg.remind_sec):
            if self.store.move(row["tg_user_id"], "active", reminded_at=now):
                self.send(
                    row["tg_user_id"],
                    f"Напоминание: пробный доступ в чат закончится {when(row['expires_at'])}.",
                )
        for row in self.store.due(now):
            self.remove(row, "expired", now)
        if self.required_channel is not None:
            for row in self.store.due_sub_recheck(now, self.cfg.sub_recheck_sec):
                sub = self.check_subscribed(row["tg_user_id"])
                if sub is True:
                    self.store.set_sub_checked(row["tg_user_id"], now)
                elif sub is False:
                    if self.remove(row, "unsubscribed", now):
                        self.send(
                            row["tg_user_id"],
                            "Вы отписались от обязательного канала, поэтому пробный доступ "
                            "в чат закрыт без возможности восстановления.",
                        )
                        hours = max(1, self.cfg.sub_recheck_sec // HOUR)
                        self.tell_admins(
                            f"Отписался от канала (проверка через {hours} ч), убран из чата: "
                            f"{person(row)}{source_tag(row)}"
                        )
        for row in self.store.due_followup(now, self.cfg.followup_delay_sec):
            self.send_expired_followup(row, now)
        batch_at = int(self.store.get_setting("batch_followup_at") or 0)
        if batch_at and now >= batch_at:
            self.store.set_setting("batch_followup_at", "0")
            batch_rows = self.store.due_scheduled_followup()
            sent = 0
            for idx, row in enumerate(batch_rows):
                if idx > 0:
                    self._sleep(0.06)  # stay well under Telegram's 30 msg/s broadcast limit
                if self.send_expired_followup(row, now):
                    sent += 1
            log.info("scheduled followup finished: sent=%d/%d", sent, len(batch_rows))
            self.tell_admins(
                f"Отложенная рассылка по колесу завершена: доставлено {sent} из {len(batch_rows)}."
            )
        if self.extra_chat_id is not None and self.cfg.extra_chat_tag:
            for row in self.store.due_extra_tag(now, self.cfg.trial_sec):
                self.tag_extra_member(row, now)

    def send_expired_followup(self, row, now: int) -> bool:
        """Send a post-expiration wheel offer (or prize reminder) after followup_delay_sec."""
        user_id = row["tg_user_id"]
        spin = self.store.get_spin(user_id)
        won_prize = spin is not None and spin["days"] >= 0
        if won_prize:
            delivered = self.send(
                user_id,
                "Хочу напомнить про твою персональную скидку, которую ты получил "
                "на колесе фортуны. Она будет действовать ещё 24 часа — не упусти "
                "возможность ей воспользоваться!",
            )
            self.store.set_followup_sent(user_id, now)
            return delivered
        if self.prizes():
            delivered = self.send(
                user_id,
                "Чтобы помочь тебе принять решение, предлагаем персональную скидку "
                "при оплате в ближайшие 24 часа.\n\n"
                "Какую скидку? Чтобы узнать, крути колесо фортуны — отправь /HESOYAM",
            )
            self.store.set_followup_sent(user_id, now)
            return delivered
        # Wheel is disabled and the user has no won prize: skip without sending.
        self.store.set_followup_sent(user_id, 0)
        return False

    def tag_extra_member(self, row, now: int) -> bool:
        """Set the post-trial member tag in the 2nd chat without removing the person."""
        user_id = row["tg_user_id"]
        try:
            self.api.call(
                "setChatMemberTag", chat_id=self.extra_chat_id,
                user_id=user_id, tag=self.cfg.extra_chat_tag,
            )  # fmt: skip
        except TgError as exc:
            desc = exc.description.lower()
            if any(
                s in desc
                for s in ("user_not_participant", "user not found", "participant_id_invalid")
            ):
                # Not in the 2nd chat: mark skipped (0) so tick does not retry every 20s;
                # if they join later, on_chat_member resets it.
                self.store.set_extra_tagged(user_id, 0)
            else:
                log.warning("setChatMemberTag for %s failed: %s", user_id, exc)
                if not self.extra_tag_warned and any(
                    s in desc for s in ("right", "admin", "can_manage_tags", "forbidden")
                ):
                    self.extra_tag_warned = True
                    self.tell_admins(
                        "Не могу поставить тег во втором чате: "
                        f"{escape(exc.description)}\n"
                        "Проверьте, что у бота есть право «Управление тегами»."
                    )
            return False
        self.store.set_extra_tagged(user_id, now)
        return True

    def remove(self, row, new_status: str, now: int) -> bool:
        """Ban the person in the chat (the ban stays: the trial is one-time)."""
        user_id = row["tg_user_id"]
        try:
            self.api.call("banChatMember", chat_id=self.chat_id, user_id=user_id)
        except TgError as exc:
            log.error("banChatMember for %s failed: %s", user_id, exc)
            if not row["fail_notified"]:
                self.store.move(user_id, "active", fail_notified=1)
                self.tell_admins(
                    f"Не могу убрать из чата: {person(row)}\n"
                    f"Причина: {escape(exc.description)}\n"
                    "Буду пробовать дальше; проверьте мои права в чате."
                )
            return False
        self.store.move(user_id, "active", status=new_status, removed_at=now)
        if new_status == "expired":
            self.send(
                user_id,
                self.cfg.expired_text
                or "Пробный доступ в чат закончился. Спасибо, что были с нами!",
            )
            self.tell_admins(f"Срок вышел, убран из чата: {person(row)}")
        return True

    # --- admin commands -----------------------------------------------------------------

    def target(self, admin_id: int, args: list[str], usage: str):
        if not args:
            self.send(admin_id, f"Формат: {usage}")
            return None
        row = self.store.find(args[0])
        if row is None:
            self.send(admin_id, "Такого человека в заявках нет.")
        return row

    def send_long(self, chat_id: int, title: str, lines: list[str], **extra) -> None:
        """`extra` (e.g. buttons) goes with the last message."""
        chunk = title
        for line in lines:
            if len(chunk) + len(line) > 3500:
                self.send(chat_id, chunk)
                chunk = ""
            chunk += ("\n" if chunk else "") + line
        self.send(chat_id, chunk, **extra)

    def cmd_pending(self, admin_id: int, args: list[str]) -> None:
        rows = self.store.by_status("pending")
        if not rows:
            self.send(admin_id, "Заявок, ждущих решения, нет.")
            return
        for row in rows:
            self.send(
                admin_id,
                f"Заявка в чат: {person(row)}",
                reply_markup={
                    "inline_keyboard": [
                        [
                            {"text": "Одобрить", "callback_data": f"ok:{row['tg_user_id']}"},
                            {"text": "Отклонить", "callback_data": f"no:{row['tg_user_id']}"},
                        ]
                    ]
                },
            )

    def cmd_list(self, admin_id: int, args: list[str]) -> None:
        active = self.store.by_status("active")
        waiting = self.store.by_status("approved")
        export_btn = {"text": "Скачать список (.txt)", "callback_data": EXPORT_TXT}
        if not active and not waiting:
            self.send(
                admin_id,
                "Сейчас в чате никого с пробным доступом нет.",
                reply_markup={"inline_keyboard": [[export_btn]]},
            )
            return
        lines = [f"• {person(row)} — до {when(row['expires_at'])}" for row in active]
        keyboard = []
        if waiting:
            lines.append("\n<b>Одобрены, но ещё не вошли</b>")
            lines += [f"• {person(row)}" for row in waiting]
            keyboard.append(
                [
                    {
                        "text": f"Напомнить не вошедшим ({len(waiting)})",
                        "callback_data": REMIND_ALL,
                    }
                ]
            )
        keyboard.append([export_btn])
        self.send_long(
            admin_id,
            f"<b>В чате: {len(active)}</b>",
            lines,
            reply_markup={"inline_keyboard": keyboard},
        )

    def _bot_link(self, slug: str) -> str:
        if not self.bot_username:
            try:
                me = self.api.call("getMe")
                if isinstance(me, dict) and me.get("username"):
                    self.bot_username = str(me["username"])
            except TgError:
                pass
        uname = self.bot_username or "bot"
        return f"https://t.me/{uname}?start={slug}"

    def _clear_admin_prompts(self, admin_id: int) -> None:
        self._awaiting_source.discard(admin_id)
        self._awaiting_source_limit.pop(admin_id, None)
        self._awaiting_user_lookup.discard(admin_id)

    def cmd_panel(self, admin_id: int, show_reply_kb: bool = False) -> None:
        """Render the main admin control panel with live counters and inline buttons."""
        active_cnt = len(self.store.by_status("active"))
        waiting_cnt = len(self.store.by_status("approved"))
        pending_cnt = len(self.store.by_status("pending"))
        sources_cnt = len(self.store.list_sources())
        chat_title = self.store.get_setting("chat_title") or (
            str(self.chat_id) if self.chat_id else "не привязан"
        )
        auto_str = "вкл" if self.cfg.auto_approve else "выкл"
        sub_str = str(self.required_channel) if self.required_channel else "выкл"

        if show_reply_kb:
            self.send(
                admin_id,
                "Быстрые кнопки панели закреплены внизу.",
                reply_markup=ADMIN_REPLY_KB,
            )

        text = (
            "<b>🎛 Панель управления</b>\n\n"
            f"Чат: <b>{escape(chat_title)}</b>\n"
            f"В чате сейчас: <b>{active_cnt}</b> | Одобрены, не вошли: <b>{waiting_cnt}</b>\n"
            f"Ждут решения: <b>{pending_cnt}</b> | Спонсорских ссылок: <b>{sources_cnt}</b>\n"
            f"Автоодобрение: <code>{auto_str}</code> | Канал: <code>{escape(sub_str)}</code>"
        )
        keyboard = [
            [
                {"text": f"👥 В чате ({active_cnt})", "callback_data": f"{PANEL}:list"},
                {"text": f"⏳ Заявки ({pending_cnt})", "callback_data": f"{PANEL}:pending"},
            ],
            [
                {"text": f"🔗 Ссылки ({sources_cnt})", "callback_data": SRC_LIST},
                {"text": "➕ Новая ссылка", "callback_data": SRC_NEW},
            ],
            [
                {"text": "👤 Участник", "callback_data": f"{PANEL}:user"},
                {"text": "🎟 Разовая ссылка", "callback_data": f"{PANEL}:link"},
            ],
            [
                {"text": "🎡 Колесо призов", "callback_data": f"{PANEL}:prizes"},
                {"text": "📥 Выгрузка .txt", "callback_data": EXPORT_TXT},
            ],
            [
                {"text": f"📢 Напомнить ({waiting_cnt})", "callback_data": f"{PANEL}:remind"},
                {"text": "❓ Команды", "callback_data": f"{PANEL}:help"},
            ],
        ]
        self.send(admin_id, text, reply_markup={"inline_keyboard": keyboard})

    def _show_user_card(self, admin_id: int, ref: str) -> None:
        row = self.store.find(ref)
        if row is None:
            self.send(
                admin_id,
                f"Участник <code>{escape(ref)}</code> не найден.",
                reply_markup={
                    "inline_keyboard": [
                        [
                            {"text": "🔍 Искать другого", "callback_data": f"{PANEL}:user"},
                            {"text": "🏠 Панель", "callback_data": f"{PANEL}:home"},
                        ]
                    ]
                },
            )
            return
        uid = row["tg_user_id"]
        lines = [
            "<b>👤 Карточка участника</b>",
            person(row) + source_tag(row),
            f"Статус: <code>{row['status']}</code>",
        ]
        if row["joined_at"]:
            lines.append(f"Вошёл: {when(row['joined_at'])}")
        if row["expires_at"]:
            lines.append(f"Доступ до: {when(row['expires_at'])}")
        if spin := self.store.get_spin(uid):
            prize_str = "без приза" if spin["days"] < 0 else escape(spin["prize"])
            lines.append(f"Колесо: {prize_str}")

        buttons = []
        if row["status"] == "active":
            buttons.append(
                [
                    {"text": "➕ +7 дней", "callback_data": f"{PANEL}:ext:{uid}:7"},
                    {"text": "➕ +30 дней", "callback_data": f"{PANEL}:ext:{uid}:30"},
                ]
            )
            buttons.append(
                [{"text": "🚫 Убрать из чата", "callback_data": f"{PANEL}:rev:{uid}"}]
            )
        elif row["status"] in ("pending", "approved"):
            buttons.append(
                [{"text": "🚫 Отменить доступ", "callback_data": f"{PANEL}:rev:{uid}"}]
            )
        elif row["status"] in USED_UP:
            buttons.append(
                [{"text": "♻️ Разрешить заново", "callback_data": f"{PANEL}:rst:{uid}"}]
            )
        buttons.append(
            [
                {"text": "🔍 Другой участник", "callback_data": f"{PANEL}:user"},
                {"text": "🏠 Панель", "callback_data": f"{PANEL}:home"},
            ]
        )
        self.send(admin_id, "\n".join(lines), reply_markup={"inline_keyboard": buttons})

    def _on_panel_callback(self, query: dict, admin_id: int, payload: str) -> None:
        parts = payload.split(":")
        sub = parts[0]
        if sub == "home":
            self.answer(query, "Панель")
            self.cmd_panel(admin_id)
        elif sub == "list":
            self.answer(query, "Список")
            self.cmd_list(admin_id, [])
        elif sub == "pending":
            self.answer(query, "Заявки")
            self.cmd_pending(admin_id, [])
        elif sub == "link":
            self.answer(query, "Создаю ссылку")
            self.cmd_link(admin_id, [])
        elif sub == "prizes":
            self.answer(query, "Призы")
            self.cmd_prizes(admin_id, [])
        elif sub == "remind":
            self.answer(query, "Напоминание")
            self.cmd_remind(admin_id, [])
        elif sub == "help":
            self.answer(query, "Справка")
            self.send(admin_id, ADMIN_HELP)
        elif sub == "user":
            self._clear_admin_prompts(admin_id)
            self._awaiting_user_lookup.add(admin_id)
            self.answer(query, "Введите @username или id")
            self.send(
                admin_id,
                "Отправьте <code>@username</code> или числовой <code>id</code> участника.\n"
                "Для отмены — /cancel.",
            )
        elif sub == "ext" and len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            self.answer(query, f"+{parts[2]} дн.")
            self.cmd_extend(admin_id, [parts[1], parts[2]])
            self._show_user_card(admin_id, parts[1])
        elif sub == "rev" and len(parts) == 2 and parts[1].isdigit():
            self.answer(query, "Отменяю доступ")
            self.cmd_revoke(admin_id, [parts[1]])
            self._show_user_card(admin_id, parts[1])
        elif sub == "rst" and len(parts) == 2 and parts[1].isdigit():
            self.answer(query, "Сброшено")
            self.cmd_reset(admin_id, [parts[1]])
            self._show_user_card(admin_id, parts[1])
        else:
            self.answer(query, "Недоступно")

    def _show_limit_picker(self, admin_id: int, slug: str) -> None:
        saved = self.store.get_source(slug)
        if saved is None:
            self.send(admin_id, "Ссылка не найдена.")
            return
        cur = saved["max_uses"]
        used = self.store.count_source_uses(slug)
        cur_text = f"{cur} чел." if cur > 0 else "без лимита"
        self.send(
            admin_id,
            f"<b>Лимит для «{escape(saved['title'])}»</b>\n"
            f"Сейчас: {cur_text} (использовано: {used}).\n"
            "Выберите новый лимит кнопкой или введите своё число:",
            reply_markup={
                "inline_keyboard": [
                    [
                        {"text": "50", "callback_data": f"{SRC_SETLIM}:{slug}:50"},
                        {"text": "100", "callback_data": f"{SRC_SETLIM}:{slug}:100"},
                        {"text": "150", "callback_data": f"{SRC_SETLIM}:{slug}:150"},
                    ],
                    [
                        {"text": "300", "callback_data": f"{SRC_SETLIM}:{slug}:300"},
                        {"text": "500", "callback_data": f"{SRC_SETLIM}:{slug}:500"},
                        {"text": "∞ Без лимита", "callback_data": f"{SRC_SETLIM}:{slug}:0"},
                    ],
                    [{"text": "✏️ Ввести своё число", "callback_data": f"{SRC_LIM_CUSTOM}:{slug}"}],
                    [{"text": "⬅️ Назад к ссылке", "callback_data": f"{SRC_INFO}:{slug}"}],
                ]
            },
        )

    def _apply_custom_limit(self, admin_id: int, slug: str, raw: str) -> None:
        val = raw.strip()
        if not val.isdigit() or int(val) > 1_000_000:
            self._awaiting_source_limit[admin_id] = slug
            self.send(
                admin_id,
                "Нужно целое число от 0 до 1 000 000 (0 — без лимита). "
                "Попробуйте ещё раз или /cancel.",
            )
            return
        if not self.store.set_source_limit(slug, int(val)):
            self.send(admin_id, "Ссылка не найдена.")
            return
        self.cmd_sources(admin_id, [slug])

    def _prompt_new_source(self, admin_id: int) -> None:
        self._awaiting_source_limit.pop(admin_id, None)
        self._awaiting_source.add(admin_id)
        lim = self.cfg.default_source_limit
        lim_note = (
            f"по умолчанию лимит — <b>{lim}</b> человек"
            if lim > 0
            else "по умолчанию без лимита"
        )
        self.send(
            admin_id,
            "Отправьте название спонсора или площадки (например: "
            "<code>Канал Ивана — пост 5 дек</code>).\n"
            f"Лимит: {lim_note}. Чтобы задать другой лимит, допишите через «|»: "
            "<code>Канал Ивана | 50</code> (или <code>0</code> — без лимита).\n"
            "Своя латинская метка: <code>ivan_dec | Канал Ивана | 150</code>.\n\n"
            "Для отмены отправьте /cancel.",
        )

    def _create_source_from_text(self, admin_id: int, raw: str) -> None:
        text = raw.strip()
        if not text:
            self._prompt_new_source(admin_id)
            return
        max_uses = self.cfg.default_source_limit
        parts = [p.strip() for p in text.split("|")]
        # Trailing numeric field overrides max_uses (e.g. "Title | 50" or "slug | Title | 50").
        if len(parts) >= 2 and parts[-1].isdigit():
            max_uses = int(parts.pop())

        if len(parts) >= 2:
            raw_slug, title = parts[0], parts[1]
            slug = clean_source(raw_slug)
            if not slug:
                self.send(
                    admin_id,
                    "Метка до «|» должна содержать только латиницу, цифры, «_» или «-» "
                    "(до 54 символов). Попробуйте ещё раз.",
                )
                return
            title = (title or slug)[:80]
        else:
            title = parts[0][:80]
            if not title:
                self._prompt_new_source(admin_id)
                return
            base = slugify_source(title)
            slug = base
            suffix = 2
            while self.store.get_source(slug) is not None:
                slug = f"{base[:36]}_{suffix}"
                suffix += 1
        if not self.store.add_source(slug, title, admin_id, self.now(), max_uses=max_uses):
            self.send(
                admin_id,
                f"Ссылка с меткой <code>{escape(slug)}</code> уже существует.\n"
                f"Готовая ссылка: <code>{escape(self._bot_link(slug))}</code>",
            )
            return
        link = self._bot_link(slug)
        lim_text = f"{max_uses} чел." if max_uses > 0 else "без лимита"
        self.send(
            admin_id,
            f"<b>Спонсорская ссылка создана</b>\n"
            f"Название: {escape(title)}\n"
            f"Метка: <code>{escape(slug)}</code>\n"
            f"Лимит: {lim_text}\n\n"
            f"Ссылка (нажмите, чтобы скопировать):\n<code>{escape(link)}</code>",
            reply_markup={
                "inline_keyboard": [
                    [
                        {"text": "⚙️ Изменить лимит", "callback_data": f"{SRC_LIM}:{slug}"},
                        {"text": "🚫 Отозвать ссылку", "callback_data": f"{SRC_REVOKE}:{slug}"},
                    ],
                    [
                        {"text": "➕ Создать ещё", "callback_data": SRC_NEW},
                        {"text": "📋 Все ссылки", "callback_data": SRC_LIST},
                    ],
                ]
            },
        )

    def cmd_newsource(self, admin_id: int, text: str) -> None:
        if not text.strip():
            self._prompt_new_source(admin_id)
            return
        self._create_source_from_text(admin_id, text)

    def cmd_sources(self, admin_id: int, args: list[str]) -> None:
        """Show sponsor links & conversion stats, or list users for a specific source."""
        if args:
            raw = args[0].strip()
            src = None if raw == "-" else raw
            rows = self.store.by_source(src)
            saved = self.store.get_source(src) if src else None
            if src is None:
                header = "<b>Переходы без метки</b>"
            elif saved is not None:
                max_uses = saved["max_uses"]
                lim = f"{len(rows)} / {max_uses}" if max_uses > 0 else f"{len(rows)} (без лимита)"
                if saved["revoked_at"] is not None:
                    state_line = f"Статус: 🚫 <b>отозвана</b> ({when(saved['revoked_at'])})"
                elif max_uses > 0 and len(rows) >= max_uses:
                    state_line = f"Статус: 🔒 <b>лимит исчерпан</b> ({lim})"
                else:
                    state_line = f"Статус: активна (использовано {lim})"
                header = (
                    f"<b>{escape(saved['title'])}</b> (<code>{escape(src)}</code>)\n"
                    f"{state_line}\n"
                    f"Ссылка: <code>{escape(self._bot_link(src))}</code>"
                )
            else:
                header = (
                    f"<b>Источник <code>{escape(src)}</code></b>\n"
                    f"Ссылка: <code>{escape(self._bot_link(src))}</code>"
                )
            lines = []
            for row in rows:
                if row["joined_at"]:
                    timing = f"вошёл {when(row['joined_at'])}"
                else:
                    timing = f"старт {when(row['requested_at'])}"
                lines.append(f"• {person(row)} — {row['status']} ({timing})")
            if not lines:
                lines.append("По этой ссылке пока никто не переходил.")
            buttons = []
            if saved is not None:
                buttons.append(
                    [{"text": "⚙️ Изменить лимит", "callback_data": f"{SRC_LIM}:{src}"}]
                )
                if saved["revoked_at"] is None:
                    buttons.append(
                        [{"text": "🚫 Отозвать ссылку", "callback_data": f"{SRC_REVOKE}:{src}"}]
                    )
                else:
                    buttons.append(
                        [
                            {
                                "text": "♻️ Восстановить ссылку",
                                "callback_data": f"{SRC_RESTORE}:{src}",
                            }
                        ]
                    )
                buttons.append(
                    [{"text": "🗑 Удалить из списка", "callback_data": f"{SRC_DEL}:{src}"}]
                )
            buttons.append([{"text": "📋 Все ссылки", "callback_data": SRC_LIST}])
            self.send_long(
                admin_id,
                f"{header}\n<b>Всего: {len(rows)}</b>",
                lines,
                reply_markup={"inline_keyboard": buttons},
            )
            return

        saved_list = self.store.list_sources()
        saved_by_slug = {r["slug"]: r for r in saved_list}
        stats_by_slug = {r["source"]: r for r in self.store.source_stats()}

        lines = []
        keyboard = [[{"text": "➕ Создать спонсорскую ссылку", "callback_data": SRC_NEW}]]

        for s in saved_list:
            slug = s["slug"]
            st = stats_by_slug.pop(slug, None)
            total = st["total"] if st else 0
            joined = st["joined"] if st else 0
            active = st["active"] if st else 0
            unsub = st["unsubscribed"] if st else 0
            unsub_part = f", отписались: {unsub}" if unsub else ""
            max_uses = s["max_uses"]
            lim_part = f"/{max_uses}" if max_uses > 0 else ""
            badge = ""
            if s["revoked_at"] is not None:
                badge = "🚫 "
            elif max_uses > 0 and total >= max_uses:
                badge = "🔒 "
            lines.append(
                f"• {badge}<b>{escape(s['title'])}</b> — "
                f"старт: {total}{lim_part}, вошли: {joined}, "
                f"активны: {active}{unsub_part}\n"
                f"  <code>{escape(self._bot_link(slug))}</code>"
            )
            if len(keyboard) <= 10:
                short_title = s["title"][:22]
                keyboard.append(
                    [
                        {
                            "text": f"{badge or '📊 '}{short_title} ({total}{lim_part})",
                            "callback_data": f"{SRC_INFO}:{slug}",
                        }
                    ]
                )

        for slug, st in stats_by_slug.items():
            if slug in saved_by_slug:
                continue
            label = "<i>без метки</i>" if not slug else f"<code>{escape(slug)}</code>"
            unsub_part = f", отписались: {st['unsubscribed']}" if st["unsubscribed"] else ""
            lines.append(
                f"• {label} — старт: {st['total']}, вошли: {st['joined']}, "
                f"активны: {st['active']}{unsub_part}"
            )
            if len(keyboard) <= 10:
                btn_label = "без метки" if not slug else slug[:24]
                cb_arg = "-" if not slug else slug
                keyboard.append(
                    [
                        {
                            "text": f"📊 {btn_label} (вошли: {st['joined']})",
                            "callback_data": f"{SRC_INFO}:{cb_arg}",
                        }
                    ]
                )

        if not lines:
            lines.append("Спонсорских ссылок пока нет — нажмите кнопку ниже, чтобы создать первую.")
        self.send_long(
            admin_id,
            "<b>Спонсорские ссылки и источники</b>",
            lines,
            reply_markup={"inline_keyboard": keyboard},
        )

    def cmd_export(self, admin_id: int, args: list[str]) -> None:
        """Send a UTF-8 .txt report of active chat members and everyone who interacted."""
        rows = self.store.all_trials()
        now = self.now()
        stamp = datetime.fromtimestamp(now, UTC).astimezone(MSK)
        active = [r for r in rows if r["status"] == "active"]
        in_extra = [r for r in rows if r["extra_joined_at"] is not None]
        approved = [r for r in rows if r["status"] == "approved"]
        pending = [r for r in rows if r["status"] == "pending"]
        other = [r for r in rows if r["status"] not in ("active", "approved", "pending")]

        def fmt_row(row, detail: str = "") -> str:
            uname = f"@{row['username']}" if row["username"] else "-"
            src = f" | src={row['source']}" if row["source"] else ""
            tail = f" | {detail}" if detail else ""
            return (
                f"{row['tg_user_id']} | {uname} | {row['display_name']} | "
                f"{row['status']}{src}{tail}"
            )

        lines = [
            f"Выгрузка участников бота ({stamp.strftime('%d.%m.%Y %H:%M МСК')})",
            f"Всего взаимодействовало: {len(rows)}",
            f"Активных в основном чате: {len(active)}",
            f"Во втором чате: {len(in_extra)}",
            f"Одобрены, не вошли: {len(approved)}",
            f"Ожидают решения: {len(pending)}",
            "",
            f"=== Активные в основном чате ({len(active)}) ===",
        ]
        for r in active:
            lines.append(fmt_row(r, f"вошёл {when(r['joined_at'])}, до {when(r['expires_at'])}"))
        lines += ["", f"=== Во втором чате ({len(in_extra)}) ==="]
        for r in in_extra:
            tag_state = (
                f"тег поставлен {when(r['extra_tagged_at'])}"
                if r["extra_tagged_at"] and r["extra_tagged_at"] > 0
                else "без тега"
            )
            lines.append(fmt_row(r, f"вошёл {when(r['extra_joined_at'])}, {tag_state}"))
        lines += ["", f"=== Одобрены, но ещё не вошли ({len(approved)}) ==="]
        for r in approved:
            lines.append(fmt_row(r, f"одобрен {when(r['decided_at'])}" if r["decided_at"] else ""))
        lines += ["", f"=== Ожидают решения ({len(pending)}) ==="]
        for r in pending:
            lines.append(fmt_row(r, f"заявка {when(r['requested_at'])}"))
        lines += ["", f"=== Остальные, взаимодействовавшие с ботом ({len(other)}) ==="]
        for r in other:
            ts = r["removed_at"] or r["decided_at"] or r["requested_at"]
            lines.append(fmt_row(r, when(ts)))

        payload = ("\n".join(lines) + "\n").encode("utf-8")
        filename = f"participants-{stamp.strftime('%Y%m%d-%H%M')}.txt"
        caption = (
            f"Участники: активных {len(active)}, во 2-м чате {len(in_extra)}, всего {len(rows)}."
        )
        try:
            self.api.upload(
                "sendDocument",
                {"document": (filename, payload, "text/plain; charset=utf-8")},
                chat_id=admin_id,
                caption=caption,
            )
        except TgError as exc:
            log.warning("sendDocument to %s failed: %s", admin_id, exc)
            self.send(admin_id, f"Не получилось отправить файл: {escape(exc.description)}")

    def cmd_remind(self, admin_id: int, args: list[str]) -> None:
        """Send the join link again to everyone who was approved but has not joined."""
        if self.chat_id is None:
            self.send(admin_id, "Чат ещё не привязан: отправьте /bind в самом чате.")
            return
        rows = self.store.by_status("approved")
        if not rows:
            self.send(admin_id, "Одобренных, но не вошедших в чат, сейчас нет.")
            return
        now = self.now()
        last = int(self.store.get_setting("reminded_all_at") or 0)
        wait = last + REMIND_COOLDOWN_SEC - now
        if wait > 0:
            self.send(
                admin_id,
                f"Напоминание уже рассылали {when(last)}. "
                f"Повторить можно через {-(-wait // 60)} мин.",
            )
            return
        self.store.set_setting("reminded_all_at", str(now))

        sent, queued, undelivered = 0, 0, []
        for row in rows:
            # A link that has run out is made anew; when Telegram limits link creation the
            # row is left to `tick`, which sends the link as soon as it can make one.
            result = self.send_link(row, retrying=True, remind=True)
            if result == "sent":
                sent += 1
            elif result == "queued":
                queued += 1
            else:
                undelivered.append(row)

        lines = []
        if queued:
            lines.append(
                f"Ещё {queued} получат ссылку чуть позже: Telegram ограничил частоту "
                "создания ссылок, дошлю сам."
            )
        if undelivered:
            lines.append(
                f"\n<b>Не смог написать: {len(undelivered)}</b> — пусть отправят мне /start"
            )
            lines += [f"• {person(row)}" for row in undelivered]
        self.send_long(admin_id, f"Напоминание отправлено: {sent} из {len(rows)}.", lines)

    def cmd_extend(self, admin_id: int, args: list[str]) -> None:
        usage = "/extend <code>id</code> <code>дней</code>"
        row = self.target(admin_id, args, usage)
        if row is None:
            return
        if len(args) < 2 or not args[1].isdigit() or not 1 <= int(args[1]) <= 365:
            self.send(admin_id, f"Формат: {usage} — дней от 1 до 365.")
            return
        if row["status"] != "active":
            self.send(admin_id, "Продлить можно только тому, кто сейчас в чате.")
            return
        expires = row["expires_at"] + int(args[1]) * DAY
        # A new reminder is due before the new end date.
        self.store.move(
            row["tg_user_id"], "active", expires_at=expires, reminded_at=None, fail_notified=0
        )
        self.send(admin_id, f"Продлил: {person(row)} — теперь до {when(expires)}.")
        self.send(row["tg_user_id"], f"Доступ в чат продлён до {when(expires)}.")

    def cmd_revoke(self, admin_id: int, args: list[str]) -> None:
        row = self.target(admin_id, args, "/revoke <code>id</code>")
        if row is None:
            return
        user_id, now = row["tg_user_id"], self.now()
        if row["status"] == "active":
            if self.remove(row, "revoked", now):
                self.send(user_id, "Администратор закрыл доступ в чат.")
                self.send(admin_id, f"Убрал из чата: {person(row)}")
            else:
                self.send(admin_id, "Не получилось убрать из чата — проверьте мои права.")
        elif row["status"] in ("pending", "approved"):
            self.store.move(user_id, ("pending", "approved"), status="revoked", removed_at=now)
            if row["invite_link"]:
                self.safe(
                    "revokeChatInviteLink", chat_id=self.chat_id, invite_link=row["invite_link"]
                )
            if row["extra_invite_link"] and self.extra_chat_id is not None:
                self.safe(
                    "revokeChatInviteLink",
                    chat_id=self.extra_chat_id,
                    invite_link=row["extra_invite_link"],
                )
            self.send(admin_id, f"Отменил: {person(row)} — в чат он не попадёт.")
        else:
            self.send(admin_id, "Этот человек сейчас не в чате и заявки у него нет.")

    def cmd_link(self, admin_id: int, args: list[str]) -> None:
        """A link for one plain join: no request, no trial row, so no removal later."""
        if self.chat_id is None:
            self.send(admin_id, "Чат ещё не привязан: отправьте /bind в самом чате.")
            return
        expires = self.now() + self.cfg.link_ttl_sec
        try:
            created = self.api.call(
                "createChatInviteLink", chat_id=self.chat_id, name=f"admin {admin_id}"[:32],
                expire_date=expires, member_limit=1,
            )  # fmt: skip
        except TgError as exc:
            log.warning("createChatInviteLink failed: %s", exc)
            if exc.retry_after:
                self.links_after = self.now() + exc.retry_after + 1
                self.send(
                    admin_id,
                    "Telegram ограничил частоту создания ссылок. "
                    f"Повторите /link через {exc.retry_after} с.",
                )
            else:
                self.send(admin_id, f"Не получилось создать ссылку: {escape(exc.description)}")
            return
        self.send(
            admin_id,
            f"Разовая ссылка в чат:\n{created['invite_link']}\n\n"
            f"Сработает один раз, до {when(expires)}. Кто войдёт по ней — остаётся в чате "
            "без срока, заявка не нужна.",
        )

    def cmd_reset(self, admin_id: int, args: list[str]) -> None:
        row = self.target(admin_id, args, "/reset <code>id</code>")
        if row is None:
            return
        if not self.store.move(row["tg_user_id"], USED_UP, status="reset"):
            self.send(admin_id, "Сбросить можно только использованный или отклонённый доступ.")
            return
        if self.chat_id is not None:
            # Lift the ban left by the removal, otherwise a new link would not let them in.
            self.safe(
                "unbanChatMember", chat_id=self.chat_id, user_id=row["tg_user_id"],
                only_if_banned=True,
            )  # fmt: skip
        self.send(admin_id, f"Готово: {person(row)} может снова отправить /start.")
