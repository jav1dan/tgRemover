import asyncio
import argparse
import csv
import json
import logging
import os
import base64
import getpass
from datetime import datetime, timezone, timedelta

import qrcode
from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError,
    UserAdminInvalidError,
    ChannelPrivateError,
    SessionPasswordNeededError,
)
from telethon.tl.functions.channels import EditBannedRequest, GetParticipantsRequest
from telethon.tl.functions.auth import ExportLoginTokenRequest
from telethon.tl.functions.account import GetPasswordRequest
from telethon.tl.types import (
    ChatBannedRights,
    ChannelParticipantsRecent,
    ChannelParticipantCreator,
    ChannelParticipantAdmin,
)
from telethon.password import compute_check
from tqdm import tqdm
from tqdm.contrib.logging import logging_redirect_tqdm

# ── Логирование ───────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)s  %(message)s",
    handlers=[
        logging.FileHandler("removed.log", encoding="utf-8"),
    ],
)
log = logging.getLogger(__name__)

# ── CLI ───────────────────────────────────────────────────────
def parse_args():
    p = argparse.ArgumentParser(description="Отписать участников канала за N часов")
    p.add_argument("--channel",  required=True, help="@username или числовой ID")
    p.add_argument("--hours",    type=float, default=6,    help="Период в часах (по умолч. 6)")
    p.add_argument("--delay",    type=float, default=1.5,  help="Пауза между киками (сек)")
    p.add_argument("--pause",    type=float, default=30.0, help="Пауза между раундами (сек)")
    p.add_argument("--dry-run",  action="store_true",      help="Показать список без удаления")
    p.add_argument("--version",  action="version", version="4.0.0")
    return p.parse_args()

# ── Валидация .env ────────────────────────────────────────────
def load_credentials() -> tuple[int, str]:
    load_dotenv()
    api_id   = os.getenv("TG_API_ID")
    api_hash = os.getenv("TG_API_HASH")
    if not api_id or not api_hash:
        raise SystemExit("❌ Задай TG_API_ID и TG_API_HASH в файле .env")
    try:
        return int(api_id), api_hash
    except ValueError:
        raise SystemExit("❌ TG_API_ID должен быть числом")

# ── Авторизация через QR + 2FA ────────────────────────────────
async def start_with_qr(client):
    print("\n📱 Авторизация через QR-код")
    print("Открой Telegram → Настройки → Устройства → Привязать устройство\n")

    while True:
        qr = await client(ExportLoginTokenRequest(
            api_id=client.api_id,
            api_hash=client.api_hash,
            except_ids=[],
        ))

        token_b64 = base64.urlsafe_b64encode(qr.token).decode()
        url = f"tg://login?token={token_b64}"

        qr_img = qrcode.QRCode(border=2)
        qr_img.add_data(url)
        qr_img.make(fit=True)
        qr_img.print_ascii(invert=True)

        print("⏳ Ожидаем сканирования (до 30 сек)…\n")

        for _ in range(30):
            await asyncio.sleep(1)

            if await client.is_user_authorized():
                me = await client.get_me()
                print(f"✅ Авторизован как {me.first_name} (@{me.username or '-'})\n")
                return

        print("🔄 QR истёк, генерируем новый…\n")

async def handle_2fa(client):
    print("\n🔐 Требуется пароль двухфакторной аутентификации")
    for attempt in range(1, 4):
        try:
            pwd      = getpass.getpass(f"Пароль 2FA (попытка {attempt}/3): ")
            pwd_info = await client(GetPasswordRequest())
            from telethon.tl.functions.auth import CheckPasswordRequest
            await client(CheckPasswordRequest(compute_check(pwd_info, pwd)))
            me = await client.get_me()
            print(f"✅ Авторизован как {me.first_name} (@{me.username or '-'})\n")
            return
        except Exception as e:
            if attempt == 3:
                raise SystemExit("❌ Неверный пароль 2FA. Попробуй снова.")
            print(f"❌ Неверный пароль, попробуй ещё раз.")

# ── Прогресс ──────────────────────────────────────────────────
def progress_file(channel: str) -> str:
    return f"progress_{channel.strip('@').strip('-')}.json"

def load_progress(channel: str) -> set:
    try:
        with open(progress_file(channel), encoding="utf-8") as f:
            return set(json.load(f))
    except FileNotFoundError:
        return set()

def save_progress(channel: str, processed: set):
    with open(progress_file(channel), "w", encoding="utf-8") as f:
        json.dump(list(processed), f)

# ── CSV лог ───────────────────────────────────────────────────
CSV_FILE = "removed.csv"

def init_csv():
    if not os.path.exists(CSV_FILE):
        with open(CSV_FILE, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(["timestamp", "user_id", "username", "joined"])

def log_csv(user, joined: datetime):
    with open(CSV_FILE, "a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow([
            datetime.now(timezone.utc).isoformat(),
            user.id,
            user.username or "",
            joined.isoformat(),
        ])

# ── Сбор участников ───────────────────────────────────────────
async def collect_targets(client, channel, cutoff: datetime) -> list:
    """
    Использует ChannelParticipantsRecent.
    Ограничение Telegram API: отдаёт ~200 участников за раз,
    поэтому скрипт работает в несколько раундов.
    """
    targets = []
    offset  = 0
    limit   = 200

    while True:
        result = await client(GetParticipantsRequest(
            channel=channel,
            filter=ChannelParticipantsRecent(),
            offset=offset,
            limit=limit,
            hash=0,
        ))
        if not result.participants:
            break

        users_map = {u.id: u for u in result.users}

        for p in result.participants:
            if isinstance(p, (ChannelParticipantCreator, ChannelParticipantAdmin)):
                continue
            if p.date and p.date >= cutoff:
                user = users_map.get(p.user_id)
                if user:
                    targets.append({"user": user, "joined": p.date})

        offset += len(result.participants)
        if len(result.participants) < limit:
            break

    return targets

# ── Удаление одного пользователя ─────────────────────────────
async def remove_user(client, channel, user, retries: int = 3) -> bool:
    for attempt in range(1, retries + 1):
        try:
            await client(EditBannedRequest(
                channel, user,
                ChatBannedRights(until_date=None, view_messages=True),
            ))
            await asyncio.sleep(0.3)
            await client(EditBannedRequest(
                channel, user,
                ChatBannedRights(until_date=None, view_messages=False),
            ))
            return True

        except FloodWaitError as e:
            wait = e.seconds + 5
            log.warning(f"FloodWait {wait}с (попытка {attempt}/{retries}), ждём…")
            await asyncio.sleep(wait)

        except UserAdminInvalidError:
            log.warning(f"uid={user.id} — администратор, пропускаем.")
            return False

        except Exception as e:
            log.error(f"uid={user.id} попытка {attempt}/{retries}: {e}")
            if attempt < retries:
                await asyncio.sleep(2 ** attempt)

    return False

# ── Main ──────────────────────────────────────────────────────
async def main():
    args             = parse_args()
    api_id, api_hash = load_credentials()

    client = TelegramClient("session", api_id, api_hash)

    try:
        await asyncio.wait_for(client.connect(), timeout=30)
    except asyncio.TimeoutError:
        raise SystemExit("❌ Timeout подключения к Telegram.")

    if not await client.is_user_authorized():
        try:
            await start_with_qr(client)
        except SessionPasswordNeededError:
            await handle_2fa(client)


    try:
        channel = await client.get_entity(args.channel)
    except ChannelPrivateError:
        raise SystemExit("❌ Нет доступа к каналу. Убедись что аккаунт — администратор.")
    except Exception as e:
        raise SystemExit(f"❌ Не удалось получить канал: {e}")

    cutoff        = datetime.now(timezone.utc) - timedelta(hours=args.hours)
    confirmed     = False
    total_removed = 0
    round_num     = 0

    init_csv()

    while True:
        round_num += 1
        print(f"\n{'═'*62}")
        print(f"  Раунд #{round_num}  |  Ищем участников после {cutoff.strftime('%H:%M')} UTC…")
        print(f"{'═'*62}")

        targets = await collect_targets(client, channel, cutoff)

        if not targets:
            print(f"\n✅ Участников для удаления не найдено. Завершаем.")
            print(f"   Всего удалено: {total_removed}")
            break

        if not confirmed:
            print(f"\n{'─'*62}")
            print(f"  Найдено: {len(targets)}")
            print(f"{'─'*62}")
            for t in targets:
                u    = t["user"]
                name = f"@{u.username}" if u.username else \
                       f"{u.first_name or ''} {u.last_name or ''}".strip() or "—"
                print(f"  {u.id:<14} {name:<28} {t['joined'].strftime('%H:%M:%S')}")
            print(f"{'─'*62}\n")

            if args.dry_run:
                print("⚠️  Dry-run — реальных удалений нет.")
                break

            answer = input(f"Удалить {len(targets)}+ пользователей в нескольких раундах? (да/нет): ").strip().lower()
            if answer not in ("да", "д", "y", "yes"):
                print("Отменено.")
                break

            confirmed = True

        processed = load_progress(args.channel)
        pending   = [t for t in targets if t["user"].id not in processed]

        if not pending:
            print("  Все в этой порции уже обработаны, ждём следующей…")
        else:
            print(f"  Обрабатываем {len(pending)} пользователей…\n")
            success = failed = 0

            with logging_redirect_tqdm():
                for i, t in enumerate(tqdm(pending, desc=f"Раунд {round_num}", unit="user")):
                    u  = t["user"]
                    ok = await remove_user(client, channel, u)

                    if ok:
                        success += 1
                        total_removed += 1
                        processed.add(u.id)
                        log_csv(u, t["joined"])
                        log.info(f"Removed uid={u.id} @{u.username or '-'} joined={t['joined'].isoformat()}")
                    else:
                        failed += 1

                    if i % 10 == 0:
                        save_progress(args.channel, processed)

                    await asyncio.sleep(args.delay)

            save_progress(args.channel, processed)
            print(f"\n  Раунд {round_num}: ✅ {success}  ❌ {failed}  |  Итого удалено: {total_removed}")

        print(f"\n⏳ Пауза {int(args.pause)} сек перед следующим раундом…")
        await asyncio.sleep(args.pause)

    pf = progress_file(args.channel)
    if os.path.exists(pf):
        os.remove(pf)

    print(f"\n📊 CSV: {CSV_FILE}  |  📄 Лог: removed.log")
    await client.disconnect()


try:
    asyncio.run(main())
except KeyboardInterrupt:
    print("\n⛔ Прервано пользователем. Прогресс сохранён.")