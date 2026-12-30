import os
import re
import json
import httpx
import asyncio
import logging
import socket
import ipaddress
import random
import pickle
import html
import time
import math
import hashlib
import secrets
import tempfile
from hcloud_features import CostHistory, valid_number, search_resources, rescale_issue, image_issue
import check_host
import copy
import io
from zoneinfo import ZoneInfo
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton, BotCommand, error
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, filters, ContextTypes, PicklePersistence
)
from helpers import (
    load_translations,
    send_notification
)
HTTP_CLIENT = httpx.AsyncClient(timeout=20.0)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(SCRIPT_DIR, "monitoring_log.json")

def atomic_json_save(path, value, *, encoded=False):
    directory = os.path.dirname(os.path.abspath(path))
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=directory, delete=False) as stream:
        try:
            if encoded:
                stream.write(value)
            else:
                json.dump(value, stream, indent=2, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(stream.name, path)
        except Exception:
            stream.close()
            os.unlink(stream.name)
            raise

def load_monitoring_log():
    """Loads the monitoring log from its dedicated JSON file, handling corrupted files."""
    if not os.path.exists(LOG_FILE):
        try:
            with open(LOG_FILE, 'w', encoding='utf-8') as f:
                f.write("[]")
            logger.info(f"Created a new empty log file at: {LOG_FILE}")
        except IOError as e:
            logger.error(f"Could not create a new log file: {e}")
        return []

    try:
        with open(LOG_FILE, 'r', encoding='utf-8') as f:
            content = f.read()
            if not content:
                logger.warning(f"{LOG_FILE} is empty. Returning empty list.")
                return []
            return json.loads(content)
    except IOError:
        logger.exception("Could not read monitoring log; refusing to replace it")
        raise
    except json.JSONDecodeError as e:
        logger.error(f"Could not read or decode {LOG_FILE}: {e}. The file seems corrupted.")

        try:
            corrupted_backup_path = f"{LOG_FILE}.corrupted.{datetime.now().strftime('%Y%m%d-%H%M%S')}"
            os.rename(LOG_FILE, corrupted_backup_path)
            logger.warning(f"Corrupted log file has been backed up to: {corrupted_backup_path}")
        except Exception as backup_e:
            logger.error(f"Could not back up or remove corrupted log file: {backup_e}")
            raise
        return []

_monitoring_log_lock = asyncio.Lock()

def _monitoring_log_transaction(config, *, health=None, timestamp=None, event=None,
                                purge=None, clear=False, cleanup=False, rank_ips=None):
    """Run the entire read/modify/write in one worker. Never load or migrate config here."""
    started = time.monotonic()
    entries = load_monitoring_log()
    read_end = time.monotonic()
    if not isinstance(entries, list):
        raise ValueError("Invalid monitoring log format; refusing to replace it")
    before = len(entries)
    if health is not None:
        append_ip_status_logs(entries, health, timestamp, config)
    elif event is not None:
        entries.append(event)
    elif purge is not None:
        entries = [e for e in entries if not (e.get('event_type') == 'IP_STATUS' and e.get('ip') in purge)]
    elif clear:
        entries = []
    changed = len(entries) != before
    if changed or cleanup:
        entries, data = _prepare_monitoring_log(entries, config)
    write = changed or len(entries) != before
    prepared = time.monotonic()
    if write:
        atomic_json_save(LOG_FILE, data, encoded=True)
    logger.info("[LOG TIMER] read=%.3fs prepare=%.3fs write=%.3fs saved=%s entries=%d",
                read_end - started, prepared - read_end, time.monotonic() - prepared, write, len(entries))
    if rank_ips:
        return backup_history(entries, rank_ips, datetime.fromisoformat(timestamp))
    return entries if cleanup else changed

async def monitoring_log_transaction(config, **options):
    async with _monitoring_log_lock:
        worker = asyncio.create_task(asyncio.to_thread(_monitoring_log_transaction, config, **options))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            await worker
            raise

async def read_monitoring_log():
    async with _monitoring_log_lock:
        return await asyncio.to_thread(load_monitoring_log)

def _parse_bool_env(name, default=True):
    value = os.getenv(name)
    if value is None:
        return default
    return value.lower() not in {"0", "false", "no", "off"}

def _safe_parse_timestamp(value):
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone().replace(tzinfo=None) if stamp.tzinfo else stamp
    except Exception:
        return None

def monitoring_log_status_changes_only(config):
    default_value = bool(config.get("monitoring_log_status_changes_only", True))
    return _parse_bool_env("MONITORING_LOG_STATUS_CHANGES_ONLY", default_value)

def monitoring_log_max_size_bytes(config):
    try:
        max_mb = float(os.getenv("MONITORING_LOG_MAX_SIZE_MB", config.get("monitoring_log_max_size_mb", 25)))
    except Exception:
        max_mb = 25
    if max_mb <= 0:
        return 0
    return int(max_mb * 1024 * 1024)

def _prepare_monitoring_log(log_data, config=None):
    if not isinstance(log_data, list):
        raise ValueError("Invalid monitoring log")
    if config is None:
        config = load_config() or {}
    retention_days = int(config.get("log_retention_days", 30) or 0)
    compacted = list(log_data)
    if retention_days > 0:
        cutoff_date = datetime.now() - timedelta(days=retention_days)
        compacted = [entry for entry in compacted if (_safe_parse_timestamp(entry.get("timestamp")) or datetime.now()) >= cutoff_date]
    max_bytes = monitoring_log_max_size_bytes(config)
    while True:
        encoded = json.dumps(compacted, ensure_ascii=False, separators=(",", ":"))
        if not compacted or max_bytes <= 0 or len(encoded.encode("utf-8")) <= max_bytes:
            return compacted, encoded
        compacted = compacted[max(1, len(compacted) // 10):]

def compact_monitoring_log(log_data, config=None):
    return _prepare_monitoring_log(log_data, config)[0]

def append_ip_status_logs(monitoring_log, health_results, timestamp, config):
    def label(value):
        return 'UP' if value is True else 'DOWN' if value is False else 'UNKNOWN'
    if not monitoring_log_status_changes_only(config):
        for ip, is_online in health_results.items():
            monitoring_log.append({"timestamp": timestamp, "event_type": "IP_STATUS", "ip": ip, "status": label(is_online)})
        return
    last_status = {}
    for entry in reversed(monitoring_log):
        if entry.get("event_type") == "IP_STATUS":
            ip = entry.get("ip")
            if ip and ip not in last_status:
                last_status[ip] = entry.get("status")
    for ip, is_online in health_results.items():
        status = label(is_online)
        if last_status.get(ip) != status:
            monitoring_log.append({"timestamp": timestamp, "event_type": "IP_STATUS", "ip": ip, "status": status})

load_dotenv()

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


class RoutineSchedulerLogFilter(logging.Filter):
    """Hide routine execution messages for frequently scheduled jobs."""

    def filter(self, record):
        if record.levelno >= logging.WARNING:
            return True
        message = record.getMessage()
        for job_name in ("hcloud_action_tracking_job", "cidr_monitor_job"):
            if message.startswith((f'Running job "{job_name} ', f'Job "{job_name} ')):
                return False
        return True


logging.getLogger("apscheduler.executors.default").addFilter(RoutineSchedulerLogFilter())
logger = logging.getLogger(__name__)

DEFAULT_HEALTH_CHECK_INTERVAL_SECONDS = 310
MIN_HEALTH_CHECK_INTERVAL_SECONDS = 30
MAX_HEALTH_CHECK_INTERVAL_SECONDS = 86400

def get_health_check_interval_seconds(config=None) -> int:
    """Returns the configured health-check interval in seconds."""
    try:
        if config is None:
            config = load_config() or {}
        raw_value = (
            config.get("settings", {}).get("health_check_interval_seconds")
            if isinstance(config.get("settings", {}), dict) else None
        )
        if raw_value is None:
            raw_value = config.get("health_check_interval_seconds", DEFAULT_HEALTH_CHECK_INTERVAL_SECONDS)
        interval = int(raw_value)
    except Exception:
        interval = DEFAULT_HEALTH_CHECK_INTERVAL_SECONDS
    return max(MIN_HEALTH_CHECK_INTERVAL_SECONDS, min(MAX_HEALTH_CHECK_INTERVAL_SECONDS, interval))

def format_health_interval(seconds: int, lang: str = "fa") -> str:
    seconds = int(seconds)
    if seconds % 3600 == 0:
        hours = seconds // 3600
        return f"{hours} ساعت" if lang == "fa" else f"{hours} hour(s)"
    if seconds % 60 == 0:
        minutes = seconds // 60
        return f"{minutes} دقیقه" if lang == "fa" else f"{minutes} minute(s)"
    return f"{seconds} ثانیه" if lang == "fa" else f"{seconds} second(s)"

def parse_health_interval_input(text: str) -> int | None:
    """Parses values like 60, 60s, 5m, 2h, 5 دقیقه, 30 ثانیه."""
    value = (text or "").strip().lower()
    value = value.replace("دقیقه", "m").replace("دقيقه", "m").replace("مین", "m").replace("min", "m")
    value = value.replace("ثانیه", "s").replace("ثانيه", "s").replace("sec", "s")
    value = value.replace("ساعت", "h").replace("hour", "h")
    value = value.replace(" ", "")
    match = re.fullmatch(r"(\d+)([smh]?)", value)
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2) or "s"
    if unit == "m":
        amount *= 60
    elif unit == "h":
        amount *= 3600
    if amount < MIN_HEALTH_CHECK_INTERVAL_SECONDS or amount > MAX_HEALTH_CHECK_INTERVAL_SECONDS:
        return None
    return amount

async def reschedule_health_check_job(application: Application, interval_seconds: int, first_seconds: int = 15):
    """Reschedules the recurring health check job safely after interval changes."""
    job_queue = application.job_queue
    for job in job_queue.get_jobs_by_name("health_check_job"):
        job.schedule_removal()
    job_queue.run_repeating(
        health_check_job,
        interval=interval_seconds,
        first=first_seconds,
        name="health_check_job"
    )
    if HETZNER_CLOUD_ACCOUNTS:
        for job in job_queue.get_jobs_by_name('hcloud_traffic_alerts'):
            job.schedule_removal()
        job_queue.run_repeating(hcloud_traffic_job, interval=interval_seconds,
                                first=first_seconds+10, name='hcloud_traffic_alerts')
    for job in job_queue.get_jobs_by_name('cidr_monitor_job'):
        job.schedule_removal()
    job_queue.run_repeating(cidr_monitor_job, interval=interval_seconds,
                            first=first_seconds+15, name='cidr_monitor_job')
    logger.info(f"Health check job scheduled every {interval_seconds} seconds.")

def colored_online_status(is_online: bool) -> str:
    """Keep the text readable even when the log viewer strips terminal colors."""
    if is_online is True:
        return "\033[92mONLINE\033[0m"
    if is_online is False:
        return "\033[91mOFFLINE\033[0m"
    return "\033[93mUNKNOWN\033[0m"

try:
    tz_str = os.getenv("TIMEZONE", "UTC")
    USER_TIMEZONE = ZoneInfo(tz_str)
except Exception:
    USER_TIMEZONE = timezone.utc

health_check_lock = asyncio.Lock()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")

raw_super_admin_ids = os.getenv("TELEGRAM_ADMIN_IDS", "").split(',')
SUPER_ADMIN_IDS = {int(admin_id.strip()) for admin_id in raw_super_admin_ids if admin_id.strip().isdigit()}

raw_accounts = os.getenv("CF_ACCOUNTS", "").split(',')
CF_ACCOUNTS = {}
for acc in raw_accounts:
    if ':' in acc:
        nickname, token = acc.split(':', 1)
        CF_ACCOUNTS[nickname.strip()] = token.strip()

raw_arvan_accounts = os.getenv("ARVAN_ACCOUNTS", "").split(',')
ARVAN_ACCOUNTS = {}
for acc in raw_arvan_accounts:
    if ':' in acc:
        nickname, token = acc.split(':', 1)
        ARVAN_ACCOUNTS[nickname.strip()] = token.strip()

raw_hetzner_accounts = os.getenv("HETZNER_CLOUD_ACCOUNTS", "").split(',')
HETZNER_CLOUD_ACCOUNTS = {}
for acc in raw_hetzner_accounts:
    if ':' in acc:
        nickname, token = acc.split(':', 1)
        HETZNER_CLOUD_ACCOUNTS[nickname.strip()] = token.strip()

def get_provider_label(provider: str) -> str:
    return "ArvanCloud" if provider == "arvan" else "Cloudflare"

def get_dns_accounts_for_buttons(prefix: str):
    buttons = []
    for nickname in CF_ACCOUNTS.keys():
        buttons.append([InlineKeyboardButton(f"☁️ Cloudflare - {nickname}", callback_data=f"{prefix}|cloudflare|{nickname}")])
    for nickname in ARVAN_ACCOUNTS.keys():
        buttons.append([InlineKeyboardButton(f"🇮🇷 ArvanCloud - {nickname}", callback_data=f"{prefix}|arvan|{nickname}")])
    return buttons

def parse_provider_account_callback(data: str):
    parts = data.split('|')
    if len(parts) >= 3:
        return parts[1], '|'.join(parts[2:])

    return "cloudflare", parts[1] if len(parts) > 1 else ""

BACKUP_DIR = "backups"
DNS_RECORD_TYPES = [
    "A", "AAAA", "CNAME", "TXT", "MX", "NS", "SRV", "LOC", "SPF", "CERT", "DNSKEY",
    "DS", "NAPTR", "SMIMEA", "SSHFP", "SVCB", "TLSA", "URI"
]
RECORDS_PER_PAGE = 5
ZONES_PER_PAGE = 10

translations = {}
def load_translations():
    global translations
    for lang in ['en', 'fa']:
        try:
            with open(f'{lang}.json', 'r', encoding='utf-8') as f:
                translations[lang] = json.load(f)
        except FileNotFoundError:
            logger.fatal(f"Translation file {lang}.json not found! Please create it.")
            exit(1)
        except json.JSONDecodeError:
            logger.fatal(f"Could not decode {lang}.json. Please check its syntax.")
            exit(1)

def get_text(key: str, lang: str, **kwargs):
    try:
        keys = key.split('.')
        text_template = translations.get(lang, translations.get('en', {}))
        for k in keys:
            text_template = text_template[k]
        return text_template.format(**kwargs)
    except (KeyError, AttributeError):
        return f"Untranslated key: {key}"

def get_user_lang(context: ContextTypes.DEFAULT_TYPE):
    return context.user_data.get('language', 'fa')

def get_flag_emoji(country_code: str) -> str:
    if not country_code or len(country_code) != 2:
        return "🏳️"
    offset = 127397
    return chr(ord(country_code[0].upper()) + offset) + chr(ord(country_code[1].upper()) + offset)

CONFIG_FILE = "config.json"

def _clear_add_policy_state(context: ContextTypes.DEFAULT_TYPE):
    """Clears all temporary data related to the add policy flow."""
    for key in [
        'add_policy_step', 'new_policy_data', 'add_policy_type', 'last_callback_query',
        'is_selecting_for_pool', 'policy_all_records', 'policy_selected_records',
        'current_selection_zone', 'lb_add_from_list_flow'
    ]:
        context.user_data.pop(key, None)

async def resolve_dns_to_ips(hostname: str, recursion_depth=0) -> list[str]:
    """
    Recursively resolves a hostname to a list of its A and AAAA records,
    following CNAME records.
    """
    if recursion_depth > 10:
        logger.warning(f"DNS resolution for '{hostname}' exceeded max recursion depth.")
        return []

    if is_valid_ip(hostname):
        return [str(ipaddress.ip_address(hostname))]

    try:
        loop = asyncio.get_running_loop()

        try:
            addr_info = await loop.getaddrinfo(hostname, None, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM)
            ips = sorted({info[4][0] for info in addr_info}, key=lambda ip: (':' in ip, ip))
            if ips:
                logger.info(f"Resolved '{hostname}' to IPs: {ips}")
                return ips
        except socket.gaierror:
            pass

        try:
            canonical_name, aliases, ip_list = await loop.run_in_executor(
                None, socket.gethostbyname_ex, hostname
            )

            if ip_list:
                logger.info(f"Resolved '{hostname}' via alias to IPs: {ip_list}")
                return sorted(ip_list)

            target_hostname = canonical_name
            if target_hostname and target_hostname != hostname:
                logger.info(f"'{hostname}' is a CNAME to '{target_hostname}'. Following redirect...")
                return await resolve_dns_to_ips(target_hostname, recursion_depth + 1)

        except socket.gaierror:
            logger.warning(f"Could not resolve DNS for hostname: {hostname}")
            return []

        logger.warning(f"DNS resolution for '{hostname}' returned no IPs.")
        return []

    except Exception as e:
        logger.error(f"An unexpected error occurred during DNS resolution for {hostname}: {e}")
        return []

async def send_or_edit(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, reply_markup=None, parse_mode="HTML", force_new_message: bool = False):
    """
    Unified helper to send or edit messages, correctly handling real, dummy, and text-based updates.
    """
    chat_id = update.effective_chat.id
    query = update.callback_query

    if getattr(query, 'is_dummy', False):
        try:
            await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup, parse_mode=parse_mode)
        except Exception as e:
            logger.error(f"Failed to send message for a dummy update: {e}", exc_info=True)
        return

    if force_new_message:
        try:
            await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup, parse_mode=parse_mode)
        except Exception as e:
            logger.error(f"Failed to send new message (forced): {e}", exc_info=True)
        return

    if query and query.message:
        try:
            await query.edit_message_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
        except error.BadRequest as e:
            if "Message is not modified" in str(e):
                try: await query.answer()
                except Exception: pass
            else:
                logger.warning(f"Failed to edit message: {e}. Falling back to sending a new message.")
                await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup, parse_mode=parse_mode)
        except Exception as e:
            logger.error(f"An unexpected error occurred while trying to edit a message: {e}", exc_info=True)
            await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup, parse_mode=parse_mode)
        return

    try:
        await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup, parse_mode=parse_mode)
    except Exception as e:
        logger.error(f"Failed to send message as a fallback: {e}", exc_info=True)

def escape_html(text: str) -> str:
    if not isinstance(text, str):
        text = str(text)
    return html.escape(text)

def normalize_ip_list(ip_list: list) -> list:
    normalized = []
    if not ip_list:
        return []
    for item in ip_list:
        if isinstance(item, str):
            normalized.append({"ip": item, "weight": 1})
        elif isinstance(item, dict) and "ip" in item:
            normalized.append({
                "ip": item["ip"],
                "weight": item.get("weight", 1),
                "enabled": item.get("enabled", True)
            })
    return normalized

def is_valid_ip(ip: str) -> bool:
    try:
        ipaddress.ip_address(ip)
        return True
    except ValueError:
        return False

def load_config():
    try:
        if not os.path.exists(CONFIG_FILE):
            logger.info(f"{CONFIG_FILE} not found. Creating a new one.")
            default_config = {
                "notifications": {"enabled": True, "recipients": {"__default__": []}},
                "failover_policies": [],
                "load_balancer_policies": [],
                "admins": [],
                "zone_aliases": {},
                "record_aliases": {},
                "log_retention_days": 30,
                "monitoring_log_max_size_mb": 25,
                "monitoring_log_status_changes_only": True,
                "monitoring_groups": {},
                "standalone_monitors": [],
                "hcloud_traffic_alerts": {"enabled": True, "quota_tb": 20, "threshold_percent": 85, "notified": {}}
            }
            save_config(default_config)
            return default_config

        with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
            config = json.load(f)

        migrated = False

        notifications = config.setdefault("notifications", {"enabled": True})
        if "chat_ids" in notifications or "notification_groups" in config:
            logger.warning("Old notification config structure detected. Starting automatic migration...")
            migrated = True

            recipients_map = notifications.setdefault("recipients", {})

            if "chat_ids" in notifications:
                default_list = set(recipients_map.get("__default__", []))
                default_list.update(notifications["chat_ids"])
                recipients_map["__default__"] = sorted(list(default_list))
                del notifications["chat_ids"]

            if "notification_groups" in config:
                notification_groups = config.get("notification_groups", {})
                all_items = config.get("failover_policies", []) + config.get("load_balancer_policies", []) + config.get("standalone_monitors", [])
                for item in all_items:
                    group_name = item.pop("notification_group", None)
                    if group_name and group_name in notification_groups:
                        item_name = item.get("policy_name") or item.get("monitor_name")
                        if item_name:
                            prefix = "__policy__" if "policy_name" in item else "__monitor__"
                            recipient_key = f"{prefix}{item_name}"
                            item_list = set(recipients_map.get(recipient_key, []))
                            item_list.update(notification_groups[group_name])
                            recipients_map[recipient_key] = sorted(list(item_list))
                del config["notification_groups"]

            logger.info("Notification config migration completed successfully.")

        config.setdefault("monitoring_groups", {})
        def find_or_create_group(nodes, threshold):
            if not nodes: return None
            for name, data in config["monitoring_groups"].items():
                if set(data.get("nodes", [])) == set(nodes) and data.get("threshold") == threshold:
                    return name
            new_group_name = f"migrated_group_{secrets.token_hex(4)}"
            config["monitoring_groups"][new_group_name] = {"nodes": nodes, "threshold": threshold}
            logger.info(f"Migration: Created new monitoring group '{new_group_name}'.")
            return new_group_name

        for policy in config.get("failover_policies", []):
            if "primary_monitoring_nodes" in policy and "primary_monitoring_group" not in policy:
                migrated = True
                group_name = find_or_create_group(policy.get("primary_monitoring_nodes"), policy.get("primary_threshold"))
                if group_name: policy["primary_monitoring_group"] = group_name
                policy.pop("primary_monitoring_nodes", None)
                policy.pop("primary_threshold", None)
            if "backup_monitoring_nodes" in policy and "backup_monitoring_group" not in policy:
                migrated = True
                group_name = find_or_create_group(policy.get("backup_monitoring_nodes"), policy.get("backup_threshold"))
                if group_name: policy["backup_monitoring_group"] = group_name
                policy.pop("backup_monitoring_nodes", None)
                policy.pop("backup_threshold", None)

        for policy in config.get("load_balancer_policies", []):
            if "monitoring_nodes" in policy and "monitoring_group" not in policy:
                migrated = True
                group_name = find_or_create_group(policy.get("monitoring_nodes"), policy.get("threshold"))
                if group_name: policy["monitoring_group"] = group_name
                policy.pop("monitoring_nodes", None)
                policy.pop("threshold", None)

        if "admins" not in config: config["admins"] = []; migrated = True
        if "zone_aliases" not in config: config["zone_aliases"] = {}; migrated = True
        if "record_aliases" not in config: config["record_aliases"] = {}; migrated = True
        if "log_retention_days" not in config: config["log_retention_days"] = 30; migrated = True
        if "monitoring_log_max_size_mb" not in config: config["monitoring_log_max_size_mb"] = 25; migrated = True
        if "monitoring_log_status_changes_only" not in config: config["monitoring_log_status_changes_only"] = True; migrated = True
        config.setdefault("standalone_monitors", [])
        config.setdefault("hcloud_traffic_alerts", {"enabled": True, "quota_tb": 20, "threshold_percent": 85, "notified": {}})

        for policy in config.get("load_balancer_policies", []):
            if "ips" in policy and isinstance(policy["ips"], list):
                new_ip_list = []
                needs_migration = False
                for item in policy["ips"]:
                    if isinstance(item, dict) and "type" not in item:
                        needs_migration = True
                        new_ip_list.append({
                            "type": "ip",
                            "value": item.get("value") or item.get("ip"),
                            "weight": item.get("weight", 1),
                            "enabled": item.get("enabled", True)
                        })
                    else:
                        new_ip_list.append(item)

                if needs_migration:
                    policy["ips"] = new_ip_list
                    migrated = True
                    logger.info(f"Migrated IP structure for policy '{policy.get('policy_name')}' to support hostnames.")

        if ensure_policy_ids(config):
            migrated = True
        if migrated:
            logger.info("Migration process finished. Saving updated configuration file.")
            save_config(config)

        return config

    except (json.JSONDecodeError, FileNotFoundError) as e:
        logger.error(f"FATAL: Could not read or decode {CONFIG_FILE}. Error: {e}")
        return None
    except Exception as e:
        logger.error(f"An unexpected error occurred while loading config: {e}", exc_info=True)
        return None

def ensure_policy_ids(config):
    seen = set()
    changed = False
    for key in ('failover_policies', 'load_balancer_policies'):
        for policy in config.get(key, []):
            identity = policy.get('policy_id')
            if not isinstance(identity, str) or not re.fullmatch(r'[0-9a-f]{16}', identity) or identity in seen:
                identity = policy['policy_id'] = secrets.token_hex(8)
                changed = True
            seen.add(identity)
            pending = policy.get('pending_primary_change')
            if pending and not pending.get('revision'):
                pending['revision'] = secrets.token_hex(8)
                changed = True
    return changed

def save_config(config_data):
    ensure_policy_ids(config_data)
    atomic_json_save(CONFIG_FILE, config_data)

def get_short_name(full_name: str, zone_name: str) -> str:
    return "@" if full_name == zone_name else full_name.removesuffix(f".{zone_name}")

def is_admin(update: Update) -> bool:
    user_id = update.effective_user.id
    if user_id in SUPER_ADMIN_IDS:
        return True
    config = load_config()
    if not config:
        return False
    admin_list = config.get("admins", [])
    return user_id in admin_list

def is_super_admin(update: Update) -> bool:
    return update.effective_user.id in SUPER_ADMIN_IDS

def chunk_list(lst, n): return [lst[i:i + n] for i in range(0, len(lst), n)]

def get_current_provider(context: ContextTypes.DEFAULT_TYPE) -> str:
    return context.user_data.get('selected_provider', 'cloudflare')

def get_current_token(context: ContextTypes.DEFAULT_TYPE):
    provider = get_current_provider(context)
    nickname = context.user_data.get('selected_account_nickname')
    return get_account_token(provider, nickname)

def reset_policy_health_status(context: ContextTypes.DEFAULT_TYPE, policy_name: str):
    if 'health_status' in context.bot_data and policy_name in context.bot_data['health_status']:
        logger.info(f"Resetting health status for policy '{policy_name}' due to config change.")
        del context.bot_data['health_status'][policy_name]

async def set_bot_commands(application: Application):
    commands = [
        BotCommand("start", "▶️ Start Bot / شروع مجدد ربات"),
        BotCommand("wizard", "🚀 Setup Wizard / راه‌اندازی سریع"),
        BotCommand("language", "🌐 Change Language / تغییر زبان"),
        BotCommand("list", "🗂️ List Domains & Records / لیست دامنه‌ها و رکوردها"),
        BotCommand("search", "🔎 Search for a Record / جستجوی رکورد"),
        BotCommand("status", "📊 Get System Status / دریافت وضعیت سیستم"),
        BotCommand("bulk", "👥 Bulk Actions on Records / عملیات گروهی روی رکوردها"),
        BotCommand("add", "➕ Add a New Record / افزودن رکورد جدید"),
        BotCommand("backup", "💾 Backup Records / تهیه بکاپ از رکوردها"),
        BotCommand("restore", "🔁 Restore Records / بازیابی رکوردها از بکاپ"),
        BotCommand("settings", "⚙️ Monitoring & Failover Settings / تنظیمات مانیتورینگ"),
        BotCommand("hetzner", "🟧 Hetzner Cloud Manager / مدیریت هتزنر کلاد")
    ]
    try:
        await application.bot.set_my_commands(commands)
        logger.info("Bot commands have been set successfully.")
    except Exception as e:
        logger.error(f"Failed to set bot commands: {e}")

async def policy_force_update_nodes_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    context.bot_data.pop('all_nodes', None)
    context.bot_data.pop('countries', None)
    context.bot_data.pop('nodes_last_updated', None)

    logger.info(f"User {update.effective_user.id} forced a manual refresh of the node list.")
    await query.answer("Node list cache cleared. Refreshing...", show_alert=True)

    await display_countries_for_selection(update, context, page=0)

async def update_check_host_nodes_job(context: ContextTypes.DEFAULT_TYPE):
    logger.info("--- [JOB] Starting scheduled Check-Host.net node list update ---")

    nodes_data = await check_host.get_nodes()
    if not nodes_data:
        logger.error("[JOB] Failed to fetch updated node list from Check-Host.net.")
        return

    countries = {}
    for node_id, info in nodes_data.items():
        country_code = info.get('location', 'UN').lower()
        country_name = info.get('country', 'Unknown')
        if country_code not in countries:
            countries[country_code] = {'name': country_name, 'nodes': []}
        countries[country_code]['nodes'].append(node_id)

    context.bot_data['all_nodes'] = nodes_data
    context.bot_data['countries'] = dict(sorted(countries.items(), key=lambda item: item[1]['name']))
    context.bot_data['nodes_last_updated'] = datetime.now()

    logger.info(f"--- [JOB] Successfully updated and cached {len(nodes_data)} Check-Host.net nodes. ---")

async def clear_zone_cache_for_all_users(persistence: PicklePersistence, zone_id: str):
    logger.info(f"CACHE CLEAR: Clearing cache for zone_id {zone_id} for all users.")
    user_data_copy = (await persistence.get_user_data()).copy()

    for chat_id, data in user_data_copy.items():
        if data.get('selected_zone_id') == zone_id:
            user_dirty = False
            if 'all_records' in data:
                del data['all_records']
                user_dirty = True
            if 'records_in_view' in data:
                del data['records_in_view']
                user_dirty = True

            if user_dirty:
                await persistence.update_user_data(chat_id, data)
                logger.info(f"CACHE CLEAR: Cleared cache for user {chat_id}.")

    logger.info(f"CACHE CLEAR: Finished clearing cache for zone_id {zone_id}.")

async def clear_commands_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A temporary command to forcefully delete all bot commands."""
    if not is_super_admin(update): return
    try:
        await context.bot.delete_my_commands()
        await update.message.reply_text("All bot commands have been forcefully deleted from all scopes.")
        logger.info(f"User {update.effective_user.id} cleared all bot commands.")
    except Exception as e:
        await update.message.reply_text(f"Failed to delete commands: {e}")
        logger.error(f"Failed to delete commands: {e}")

async def api_request(token: str, method: str, url: str, **kwargs):
    if not token:
        return {"success": False, "errors": [{"message": "No API token selected."}]}
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    try:
        r = await HTTP_CLIENT.request(method, url, headers=headers, **kwargs)
        r.raise_for_status()
        return r.json()
    except httpx.HTTPStatusError as e:
        try: return e.response.json()
        except json.JSONDecodeError: return {"success": False, "errors": [{"message": e.response.text or f"HTTP Error: {e.response.status_code}"}]}
    except (httpx.RequestError, json.JSONDecodeError) as e: return {"success": False, "errors": [{"message": str(e)}]}

async def get_all_zones(token: str):
    url = "https://api.cloudflare.com/client/v4/zones"
    all_zones, page = [], 1
    while True:
        res = await api_request(token, "get", url, params={'per_page': 50, 'page': page})
        if not res.get("success"): return []
        data = res.get("result", [])
        all_zones.extend(data)
        if res.get('result_info', {}).get('page', 1) >= res.get('result_info', {}).get('total_pages', 1): break
        page += 1
    return all_zones

async def get_dns_records(token: str, zone_id: str):
    url = f"https://api.cloudflare.com/client/v4/zones/{zone_id}/dns_records"
    all_records, page = [], 1
    while True:
        res = await api_request(token, "get", url, params={'per_page': 100, 'page': page})
        if not res.get("success"):
            logger.error(f"API request failed for get_dns_records on zone {zone_id}, page {page}.")
            return None
        data = res.get("result")
        if not isinstance(data, list) or (not data and page < res.get('result_info', {}).get('total_pages', 1)):
            return None
        all_records.extend(data)
        result_info = res.get('result_info', {})
        if result_info.get('page', 1) >= result_info.get('total_pages', 1):
            break
        page += 1
        if page > 100:
            logger.warning("get_dns_records exceeded 100 pages, breaking loop.")
            return None
    return all_records

async def update_record(token: str, zone_id, rid, rtype, name, content, proxied, ttl=1):
    url = f"https://api.cloudflare.com/client/v4/zones/{zone_id}/dns_records/{rid}"
    payload = {"type": rtype, "name": name, "content": content, "ttl": ttl, "proxied": proxied}
    return await api_request(token, "put", url, json=payload)

async def delete_record(token: str, zone_id, rid):
    url = f"https://api.cloudflare.com/client/v4/zones/{zone_id}/dns_records/{rid}"
    return await api_request(token, "delete", url)

async def create_record(token: str, zone_id, rtype, name, content, proxied):
    url = f"https://api.cloudflare.com/client/v4/zones/{zone_id}/dns_records"
    payload = {"type": rtype, "name": name, "content": content, "ttl": 1, "proxied": proxied}
    return await api_request(token, "post", url, json=payload)

async def arvan_api_request(token: str, method: str, url: str, **kwargs):
    if not token:
        return {"success": False, "errors": [{"message": "No ArvanCloud API key selected."}]}
    headers = {"Authorization": f"APIKEY {token}", "Content-Type": "application/json", "Accept": "application/json"}
    try:
        r = await HTTP_CLIENT.request(method, url, headers=headers, **kwargs)
        r.raise_for_status()
        data = r.json() if r.content else {}

        success = data.get("status") is not False
        if success:
            data.setdefault("success", True)
        else:
            data["success"] = False
        return data
    except httpx.HTTPStatusError as e:
        try:
            data = e.response.json()
        except json.JSONDecodeError:
            data = {"message": e.response.text or f"HTTP Error: {e.response.status_code}"}
        message = data.get("message") or data.get("error") or f"HTTP Error: {e.response.status_code}"
        return {"success": False, "status_code": e.response.status_code, "errors": [{"message": message}], "raw": data}
    except (httpx.RequestError, json.JSONDecodeError) as e:
        return {"success": False, "errors": [{"message": str(e)}]}

async def arvan_get_all_domains(token: str):
    url = "https://napi.arvancloud.ir/cdn/4.0/domains"
    all_domains, page = [], 1
    while True:
        res = await arvan_api_request(token, "get", url, params={"per_page": 50, "page": page})
        if res.get("success") is False:
            logger.error(f"Arvan API request failed for domains list: {res.get('errors', [{}])[0].get('message', 'Unknown error')}")
            return []
        data = res.get("data", []) or []
        all_domains.extend(data)
        meta = res.get("meta", {}) or {}
        if page >= int(meta.get("last_page", page) or page):
            break
        page += 1
    return all_domains

def _arvan_domain_name(item):
    if isinstance(item, str):
        return item
    return item.get("domain") or item.get("name") or item.get("domain_name") or item.get("id")

def normalize_arvan_record(record: dict, domain: str) -> dict:
    raw_name = record.get("name", "@") or "@"
    raw_name = str(raw_name)
    full_name = domain if raw_name == "@" else (raw_name if raw_name.endswith(f".{domain}") else f"{raw_name}.{domain}")

    def _extract_content(value):
        if isinstance(value, list) and value:
            first_value = value[0]
            if isinstance(first_value, dict):
                return first_value.get("ip") or first_value.get("host") or first_value.get("text") or first_value.get("value") or first_value.get("content") or ""
            return str(first_value)
        if isinstance(value, dict):
            return value.get("ip") or value.get("host") or value.get("text") or value.get("value") or value.get("content") or ""
        if value is not None:
            return str(value)
        return ""

    content = (
        _extract_content(record.get("value"))
        or _extract_content(record.get("values"))
        or _extract_content(record.get("content"))
        or _extract_content(record.get("data"))
    )

    return {
        "id": str(record.get("id") or record.get("uuid") or record.get("record_id") or ""),
        "type": str(record.get("type", "A")).upper(),
        "name": full_name,
        "content": content,
        "proxied": bool(record.get("cloud", False)),
        "ttl": record.get("ttl", 120),
        "provider": "arvan",
        "raw": record
    }

async def arvan_get_dns_records(token: str, domain: str):
    url = f"https://napi.arvancloud.ir/cdn/4.0/domains/{domain}/dns-records"
    all_records, page = [], 1
    while True:
        res = await arvan_api_request(token, "get", url, params={"per_page": 100, "page": page})
        if res.get("success") is False:
            logger.error("Arvan DNS listing failed for %s", domain)
            return None
        data = res.get("data", []) or []
        if isinstance(data, dict):

            data = data.get("records") or data.get("dns_records") or data.get("items") or data.get("data") or []
        if not isinstance(data, list):
            logger.warning(f"Unexpected Arvan DNS records payload for {domain}: {type(data).__name__}")
            return None
        all_records.extend([normalize_arvan_record(r, domain) for r in data if isinstance(r, dict)])
        meta = res.get("meta", {}) or {}
        if page >= int(meta.get("last_page", page) or page):
            break
        if not data or page >= 100:
            return None
        page += 1
    return all_records

def get_policy_provider(policy: dict) -> str:
    return policy.get("provider") or "cloudflare"

def get_account_token(provider: str, nickname: str):
    return ARVAN_ACCOUNTS.get(nickname) if provider == "arvan" else CF_ACCOUNTS.get(nickname)

async def get_provider_zones(provider: str, token: str):
    if provider == "arvan":
        domains = await arvan_get_all_domains(token)
        return [{"id": _arvan_domain_name(d), "name": _arvan_domain_name(d)} for d in domains if _arvan_domain_name(d)]
    return await get_all_zones(token)

async def get_provider_dns_records(provider: str, token: str, zone_identifier: str):
    if provider == "arvan":
        return await arvan_get_dns_records(token, zone_identifier) or []
    return await get_dns_records(token, zone_identifier) or []

def _arvan_short_record_name(name: str, domain: str) -> str:
    if not name:
        return "@"
    return get_short_name(str(name), domain)

def _arvan_extract_content(value):
    """Extract a user-facing content value from Arvan's mixed DNS value shapes."""
    if isinstance(value, list) and value:
        first_value = value[0]
        if isinstance(first_value, dict):
            return (
                first_value.get("ip")
                or first_value.get("host")
                or first_value.get("text")
                or first_value.get("value")
                or first_value.get("content")
                or ""
            )
        return str(first_value)
    if isinstance(value, dict):
        return (
            value.get("ip")
            or value.get("host")
            or value.get("text")
            or value.get("value")
            or value.get("content")
            or ""
        )
    if value is not None:
        return str(value)
    return ""

def _arvan_value_for_type(rtype: str, content: str, existing_first: dict | None = None):
    """Build Arvan value payload using the shapes accepted by Arvan CDN DNS API.

    Public examples from Arvan users/SDK show lowercase record types and a value
    array, e.g. type='a', value=[{'ip': '1.2.3.4'}], cloud=false.
    """
    rtype = str(rtype or "A").upper()
    first = copy.deepcopy(existing_first) if isinstance(existing_first, dict) else {}

    for k in ("id", "created_at", "updated_at", "status", "name", "type", "ttl", "cloud"):
        first.pop(k, None)

    if rtype in ("A", "AAAA"):
        first.pop("host", None)
        first.pop("text", None)
        first.pop("value", None)
        first.pop("content", None)
        first["ip"] = content
        return [first]
    if rtype in ("CNAME", "NS"):
        first.pop("ip", None)
        first.pop("text", None)
        first.pop("value", None)
        first.pop("content", None)
        first["host"] = content
        return [first]
    if rtype == "MX":
        first.pop("ip", None)
        first.pop("text", None)
        first.pop("value", None)
        first.pop("content", None)
        first["host"] = content
        first["priority"] = int(first.get("priority") or 10)
        return [first]
    if rtype == "TXT":
        first.pop("ip", None)
        first.pop("host", None)
        first.pop("value", None)
        first.pop("content", None)
        first["text"] = content
        return [first]
    if rtype == "SRV":
        first.pop("ip", None)
        first.pop("text", None)
        first["host"] = content
        first["priority"] = int(first.get("priority") or 10)
        first["weight"] = int(first.get("weight") or 0)
        first["port"] = int(first.get("port") or 0)
        return [first]

    first["value"] = content
    return [first]

def build_arvan_record_payload(rtype: str, name: str, content: str, proxied: bool, domain: str, ttl: int | None = None, record_id: str | None = None) -> dict:
    """Build a minimal ArvanCloud DNS record payload.

    Important: Arvan DNS API is stricter than Cloudflare. Use lowercase type and
    the provider-native value array. Avoid sending ttl unless we already have one
    from an existing record, because some panels reject arbitrary ttl values.
    """
    rtype_u = str(rtype or "A").upper()
    short_name = _arvan_short_record_name(name, domain)
    payload = {
        "type": rtype_u.lower(),
        "name": short_name,
        "value": _arvan_value_for_type(rtype_u, content),
        "cloud": bool(proxied) if rtype_u in ("A", "AAAA", "CNAME") else False,
    }
    if record_id:
        payload["id"] = record_id
    if ttl not in (None, "", 0):
        try:
            payload["ttl"] = int(ttl)
        except Exception:
            pass
    return payload

def _arvan_payload_variants(payload: dict, include_ttl_fallback: bool = True):
    """Generate conservative Arvan payload variants.

    Do not send Cloudflare-style {'content': ...} or plain string value as a first
    choice; those shapes caused 'The provided data is invalid' on Arvan.
    """
    variants = []
    def add(p):
        if p not in variants:
            variants.append(p)

    add(copy.deepcopy(payload))

    if include_ttl_fallback and "ttl" in payload:
        p = copy.deepcopy(payload)
        p.pop("ttl", None)
        add(p)

    if "cloud" in payload:
        p = copy.deepcopy(payload)
        p["cloud"] = 1 if payload.get("cloud") else 0
        add(p)
        if include_ttl_fallback and "ttl" in p:
            p2 = copy.deepcopy(p)
            p2.pop("ttl", None)
            add(p2)

    return variants

def build_arvan_update_payload(record: dict, domain: str, new_content: str, new_type: str = None, proxied: bool = None) -> dict:
    raw = copy.deepcopy(record.get("raw", {}))
    record_type = str(new_type or record.get("type") or raw.get("type") or "A").upper()
    full_name = record.get("name", "") or raw.get("name", "@")
    record_id = record.get("id") or raw.get("id") or raw.get("uuid") or raw.get("record_id")
    ttl = raw.get("ttl", record.get("ttl", None))
    cloud_value = bool(record.get("proxied", raw.get("cloud", False)) if proxied is None else proxied)

    value = copy.deepcopy(raw.get("value") or raw.get("values"))
    existing_first = value[0] if isinstance(value, list) and value and isinstance(value[0], dict) else None
    payload = build_arvan_record_payload(record_type, full_name, new_content, cloud_value, domain, ttl=ttl, record_id=record_id)
    payload["value"] = _arvan_value_for_type(record_type, new_content, existing_first)

    for key in ("upstream_https", "ip_filter_mode"):
        if key in raw:
            payload[key] = raw[key]
    return payload

async def arvan_create_record(token: str, domain: str, rtype: str, name: str, content: str, proxied: bool):
    url = f"https://napi.arvancloud.ir/cdn/4.0/domains/{domain}/dns-records"
    payload = build_arvan_record_payload(rtype, name, content, proxied, domain, ttl=None)

    last_res = None
    for candidate in _arvan_payload_variants(payload, include_ttl_fallback=False):
        res = await arvan_api_request(token, "post", url, json=candidate)
        last_res = res
        if res.get("success") is not False:
            return res
    return last_res or {"success": False, "errors": [{"message": "Arvan record creation failed."}]}

async def arvan_delete_record(token: str, domain: str, rid: str):
    url = f"https://napi.arvancloud.ir/cdn/4.0/domains/{domain}/dns-records/{rid}"
    return await arvan_api_request(token, "delete", url)

async def arvan_update_record(token: str, domain: str, record: dict, content: str, policy=None):
    record_id = record.get("id")
    if not record_id:
        return {"success": False, "errors": [{"message": "Missing Arvan DNS record id."}]}

    url = f"https://napi.arvancloud.ir/cdn/4.0/domains/{domain}/dns-records/{record_id}"
    new_type = str(record.get("type") or "A").upper()
    old_type = str((record.get("raw") or {}).get("type") or record.get("type") or new_type).upper()
    old_type = old_type.upper()
    new_proxied = bool(record.get("proxied", False))
    payload = build_arvan_update_payload(record, domain, content, new_type, new_proxied)

    last_res = None
    for candidate in _arvan_payload_variants(payload, include_ttl_fallback=True):
        if policy is not None and not policy_is_current(policy):
            return {"success": False}
        res = await arvan_api_request(token, "put", url, json=candidate)
        last_res = res
        if res.get("success") is not False:
            return res
        if policy is not None and res.get('status_code') not in (400, 422):
            return res

    if policy is None and new_type != old_type:
        old_record = dict(record)
        old_record["type"] = old_type
        old_content = record.get("content", "")
        old_proxied = bool((record.get("raw") or {}).get("cloud", record.get("proxied", False)))

        delete_res = await arvan_delete_record(token, domain, record_id)
        if delete_res.get("success") is False:
            return delete_res

        create_res = await arvan_create_record(token, domain, new_type, record.get("name", "@"), content, new_proxied)
        if create_res.get("success") is not False:
            return create_res

        await arvan_create_record(token, domain, old_type, old_record.get("name", "@"), old_content, old_proxied)
        return create_res

    return last_res or {"success": False, "errors": [{"message": "Arvan record update failed."}]}

async def arvan_set_record_proxy(token: str, domain: str, record: dict, proxied: bool):
    """Toggle Arvan cloud/proxy status via PUT full record payload.

    Arvan currently rejects PATCH on dns-records/{id}; the route supports PUT.
    """
    updated = dict(record)
    updated["proxied"] = bool(proxied)
    return await arvan_update_record(token, domain, updated, updated.get("content", ""))

async def update_provider_record(provider: str, token: str, zone_identifier: str, record: dict, content: str, policy=None):
    if provider == "arvan":
        return await arvan_update_record(token, zone_identifier, record, content, policy=policy)
    return await update_record(
        token, zone_identifier, record["id"], record["type"], record["name"], content,
        record.get("proxied", False), record.get("ttl", 1)
    )

async def set_provider_record_proxy(provider: str, token: str, zone_identifier: str, record: dict, proxied: bool):
    if provider == "arvan":
        return await arvan_set_record_proxy(token, zone_identifier, record, proxied)
    updated_record = dict(record)
    updated_record["proxied"] = bool(proxied)
    return await update_record(
        token, zone_identifier, updated_record["id"], updated_record["type"], updated_record["name"], updated_record.get("content", ""), bool(proxied)
    )

async def create_provider_record(provider: str, token: str, zone_identifier: str, rtype: str, name: str, content: str, proxied: bool):
    if provider == "arvan":
        return await arvan_create_record(token, zone_identifier, rtype, name, content, proxied)
    return await create_record(token, zone_identifier, rtype, name, content, proxied)

async def delete_provider_record(provider: str, token: str, zone_identifier: str, rid: str):
    if provider == "arvan":
        return await arvan_delete_record(token, zone_identifier, rid)
    return await delete_record(token, zone_identifier, rid)

NODES_PER_PAGE = 12

NODES_PER_PAGE = 12

HCLOUD_API_BASE = "https://api.hetzner.cloud/v1"

HCLOUD_COST_LOCK = asyncio.Lock()
HCLOUD_ACTION_LOCK = asyncio.Lock()
HCLOUD_PENDING_ACTIONS = {}
HCLOUD_COST_FILE = os.path.join(SCRIPT_DIR, 'hcloud_cost_history.json')

async def hcloud_answer(update):
    if update.callback_query:
        try:
            await update.callback_query.answer()
        except error.TelegramError:
            pass

def hcloud_route_data(update, context):
    return context.user_data.pop('hcloud_list_route', None) or (update.callback_query.data if update.callback_query else '')

def hcloud_filter(context, scope, items):
    account = context.user_data.get('hcloud_account')
    filters_data = context.user_data.get('hcloud_search_filters') or {}
    return search_resources(items, filters_data.get(f'{account}:{scope}'))

def hcloud_list_toolbar(context, route, page, total, lang):
    rows = hcloud_pagination_buttons(route, page, total, lang)
    rows.append([InlineKeyboardButton(get_text('buttons.hcloud_search', lang), callback_data=f'hcloud_search|{route}'),
                 InlineKeyboardButton(get_text('buttons.hcloud_clear_search', lang), callback_data=f'hcloud_clear_search|{route}')])
    return rows

async def hcloud_list_error(update, context, exception, back='hcloud_servers'):
    lang = get_user_lang(context)
    await send_or_edit(update, context, get_text('messages.hcloud_usage_fetch_failed', lang, error=escape_html(str(exception))),
                       InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=back)]]))

async def hcloud_dispatch_list(update, context, route):
    callbacks = {'hcloud_servers': hcloud_servers_callback, 'hcloud_fips': hcloud_fips_callback,
                 'hcloud_primary_ips': hcloud_primary_ips_callback, 'hcloud_unused_ips': hcloud_unused_ips_callback,
                 'hcloud_server_primary_ips': hcloud_server_primary_ips_callback,
                 'hcloud_fip_assign_select': hcloud_fip_assign_select_callback,
                 'hcloud_primary_assign_select': hcloud_primary_assign_select_callback,
                 'hcloud_firewall_attach_select': hcloud_firewall_attach_select_callback,
                 'hcloud_server_firewall_attach_select': hcloud_server_firewall_attach_select_callback}
    callback = callbacks.get(route.split('|')[0])
    if callback:
        context.user_data['hcloud_list_route'] = route
        await callback(update, context)

async def hcloud_search_callback(update, context):
    await hcloud_answer(update)
    route = update.callback_query.data.split('|', 1)[1]
    if len(route) > 48:
        return
    context.user_data['state'] = 'awaiting_hcloud_search'
    context.user_data['hcloud_search_pending'] = {'account': context.user_data.get('hcloud_account'), 'route': route}
    lang = get_user_lang(context)
    await send_or_edit(update, context, get_text('prompts.hcloud_search', lang), InlineKeyboardMarkup([
        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=route)]]))

async def hcloud_clear_search_callback(update, context):
    await hcloud_answer(update)
    route = update.callback_query.data.split('|', 1)[1]
    context.user_data.pop('state', None)
    context.user_data.pop('hcloud_search_pending', None)
    context.user_data.setdefault('hcloud_search_filters', {}).pop(f"{context.user_data.get('hcloud_account')}:{route}", None)
    await hcloud_dispatch_list(update, context, route)

async def _handle_state_hcloud_search(update, context):
    pending = context.user_data.pop('hcloud_search_pending', {})
    context.user_data.pop('state', None)
    if pending.get('account') != context.user_data.get('hcloud_account'):
        return
    term = update.message.text.strip()[:80]
    route = pending.get('route', '')
    context.user_data.setdefault('hcloud_search_filters', {})[f"{pending.get('account')}:{route}"] = term
    await hcloud_dispatch_list(update, context, route)

async def hcloud_ip_list_page(update, context, kind):
    await hcloud_answer(update)
    lang = get_user_lang(context)
    token, account = hcloud_account_token(context)
    route = 'hcloud_primary_ips' if kind == 'primary' else 'hcloud_fips'
    parts = hcloud_route_data(update, context).split('|')
    page = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    try:
        getter = hcloud_get_primary_ips if kind == 'primary' else hcloud_get_floating_ips
        items = await getter(token, raise_on_error=True)
        servers = await hcloud_get_servers(token, raise_on_error=True)
    except RuntimeError as exc:
        await hcloud_list_error(update, context, exc)
        return
    items = sorted(hcloud_filter(context, route, items), key=lambda item: int(item.get('id') or 0))
    page_items, page, pages = hcloud_paginate(items, page)
    header = 'hcloud_primary_ips_header' if kind == 'primary' else 'hcloud_fips_header'
    lines = [get_text(f'messages.{header}', lang, account=escape_html(account)),
             get_text('messages.hcloud_list_count', lang, count=len(items), page=page+1, total=pages)]
    buttons = []
    for item in page_items:
        rid, ip = str(item['id']), item.get('ip', '-')
        if kind == 'primary':
            assigned = hcloud_primary_ip_assignee_label(item, servers)
            desc = item.get('name') or '-'
        else:
            assigned_id = item.get('server')
            assigned_id = assigned_id.get('id') if isinstance(assigned_id, dict) else assigned_id
            assigned_server = next((s for s in servers if str(s['id']) == str(assigned_id)), {})
            assigned = assigned_server.get('name') or assigned_id or '-'
            desc = item.get('description') or '-'
        lock = ' 🔒' if (item.get('protection') or {}).get('delete') else ''
        lines.append(f"• <code>{escape_html(ip)}</code> · {escape_html(desc)} → {escape_html(assigned)}{lock}")
        detail = 'hcloud_primary_ip' if kind == 'primary' else 'hcloud_fip'
        buttons.append([InlineKeyboardButton(f'{ip} → {assigned}{lock}'[:80], callback_data=f'{detail}|{rid}')])
    if not items:
        lines.append(get_text('messages.hcloud_no_search_results', lang))
    buttons += hcloud_list_toolbar(context, route, page, pages, lang)
    create = 'hcloud_create_primary_start' if kind == 'primary' else 'hcloud_create_fip_start'
    button = 'hcloud_create_primary_ip' if kind == 'primary' else 'hcloud_create_fip'
    buttons += [[InlineKeyboardButton(get_text(f'buttons.{button}', lang), callback_data=create)],
                [InlineKeyboardButton(get_text('buttons.hcloud_unused_ips', lang), callback_data='hcloud_unused_ips')],
                [InlineKeyboardButton(get_text('buttons.refresh', lang), callback_data=f'{route}|{page}')],
                [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data='hcloud_servers')]]
    await send_or_edit(update, context, '\n'.join(lines), InlineKeyboardMarkup(buttons))

async def hcloud_ip_target_page(update, context, kind):
    await hcloud_answer(update)
    lang = get_user_lang(context)
    parts = hcloud_route_data(update, context).split('|')
    rid = parts[1]
    page = int(parts[2]) if len(parts) > 2 else 0
    prefix = 'hcloud_primary_assign_select' if kind == 'primary' else 'hcloud_fip_assign_select'
    route = f'{prefix}|{rid}'
    token, _ = hcloud_account_token(context)
    try:
        item_result = await hcloud_api_request(token, 'get', f"/{'primary_ips' if kind == 'primary' else 'floating_ips'}/{rid}")
        if not item_result.get('success'):
            raise RuntimeError(item_result.get('error'))
        item = item_result.get('primary_ip' if kind == 'primary' else 'floating_ip')
        issue = hcloud_primary_assignment_issue if kind == 'primary' else hcloud_floating_assignment_issue
        servers = [s for s in await hcloud_get_servers(token, raise_on_error=True) if not issue(item, s)]
    except RuntimeError as exc:
        await hcloud_list_error(update, context, exc)
        return
    servers = hcloud_filter(context, route, servers)
    items, page, pages = hcloud_paginate(servers, page)
    confirm = 'hcloud_primary_assign_confirm' if kind == 'primary' else 'hcloud_fip_assign_confirm'
    buttons = [[InlineKeyboardButton(f"{s.get('name', s['id'])} · {((s.get('public_net') or {}).get('ipv4') or {}).get('ip', '-')}"[:80],
                 callback_data=f"{confirm}|{rid}|{s['id']}")] for s in items]
    buttons += hcloud_list_toolbar(context, route, page, pages, lang)
    back = 'hcloud_primary_ip' if kind == 'primary' else 'hcloud_fip'
    buttons.append([InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f'{back}|{rid}')])
    await send_or_edit(update, context, get_text('messages.hcloud_select_ip_target', lang) + '\n' +
                       get_text('messages.hcloud_list_count', lang, count=len(servers), page=page+1, total=pages), InlineKeyboardMarkup(buttons))

async def hcloud_unused_ips_callback(update, context):
    await hcloud_answer(update)
    lang = get_user_lang(context)
    token, _ = hcloud_account_token(context)
    parts = hcloud_route_data(update, context).split('|')
    page = int(parts[1]) if len(parts) > 1 else 0
    try:
        primary, floating, result = await asyncio.gather(hcloud_get_primary_ips(token, True), hcloud_get_floating_ips(token, True), hcloud_get_pricing(token))
        pricing = result.get('pricing') or {}
        if not pricing:
            raise RuntimeError('Pricing unavailable')
    except RuntimeError as exc:
        await hcloud_list_error(update, context, exc)
        return
    items = [dict(ip, _kind='primary') for ip in primary if ip.get('assignee_id') is None]
    items += [dict(ip, _kind='floating') for ip in floating if not ip.get('server')]
    all_items = items
    items = hcloud_filter(context, 'hcloud_unused_ips', items)
    page_items, page, pages = hcloud_paginate(items, page)
    currency = pricing.get('currency') or 'EUR'
    monthly_total = 0
    missing = 0
    for item in all_items:
        value = hcloud_numeric_price(hcloud_ip_price_entry(item, item['_kind'], pricing) or {}, 'price_monthly')
        if value is None and item['_kind'] == 'primary' and item.get('type') == 'ipv6':
            value = 0
        if value is None:
            missing += 1
        else:
            monthly_total += value
    lines = [get_text('messages.hcloud_unused_header', lang, count=len(all_items), cost=hcloud_money(monthly_total, currency))]
    if missing:
        lines.append(get_text('messages.hcloud_usage_missing_prices', lang, count=missing))
    buttons = []
    for item in page_items:
        entry = hcloud_ip_price_entry(item, item['_kind'], pricing) or {}
        price = hcloud_numeric_price(entry, 'price_monthly')
        if price is None and item['_kind'] == 'primary' and item.get('type') == 'ipv6':
            price = 0
        lock = ' 🔒' if (item.get('protection') or {}).get('delete') else ''
        kind_label = get_text('messages.hcloud_kind_' + item['_kind'], lang)
        lines.append(f"• {kind_label} · <code>{escape_html(item.get('ip', '-'))}</code>{lock} · {hcloud_money(price, currency)}/mo")
        prefix = 'hcloud_primary_ip' if item['_kind'] == 'primary' else 'hcloud_fip'
        buttons.append([InlineKeyboardButton(f"{item.get('ip', '-')} {lock}", callback_data=f"{prefix}|{item['id']}")])
    lines.append(get_text('messages.hcloud_list_count', lang, count=len(items), page=page+1, total=pages))
    buttons += hcloud_list_toolbar(context, 'hcloud_unused_ips', page, pages, lang)
    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data='hcloud_servers')])
    await send_or_edit(update, context, '\n'.join(lines), InlineKeyboardMarkup(buttons))

async def hcloud_get_collection(token, endpoint, key, params=None):
    items, page = [], 1
    while True:
        result = await hcloud_api_request(token, 'get', endpoint, params=dict(params or {}, per_page=50, page=page))
        if not result.get('success'):
            raise RuntimeError(result.get('error') or 'Hetzner API request failed')
        items.extend(result.get(key) or [])
        pagination = (result.get('meta') or {}).get('pagination') or {}
        if page >= int(pagination.get('last_page') or page):
            break
        page += 1
    return items

def hcloud_rate(entry):
    return {'hourly': hcloud_numeric_price(entry or {}, 'price_hourly'), 'monthly': hcloud_numeric_price(entry or {}, 'price_monthly')}

def hcloud_actual_traffic(server, pricing=None):
    entry = hcloud_server_price_entry(server, pricing) or {}
    incoming = valid_number(server.get('ingoing_traffic'))
    outgoing = valid_number(server.get('outgoing_traffic'))
    included = valid_number(server.get('included_traffic'))
    if included is None:
        included = valid_number(entry.get('included_traffic'))
    return {'in': incoming, 'out': outgoing, 'included': included,
            'total': incoming + outgoing if incoming is not None and outgoing is not None else None,
            'price': hcloud_numeric_price(entry, 'price_per_tb_traffic')}

async def hcloud_sync_costs(token, account, bundle=None):
    async with HCLOUD_COST_LOCK:
        if bundle is None:
            servers, primary, floating, snapshots, volumes, lbs, result = await asyncio.gather(
                hcloud_get_servers(token, True), hcloud_get_primary_ips(token, True), hcloud_get_floating_ips(token, True),
                hcloud_get_collection(token, '/images', 'images', {'type': 'snapshot'}),
                hcloud_get_collection(token, '/volumes', 'volumes'),
                hcloud_get_collection(token, '/load_balancers', 'load_balancers'), hcloud_get_pricing(token))
            pricing = result.get('pricing') or {}
            if not pricing:
                raise RuntimeError('Pricing data could not be loaded')
        else:
            servers, primary, floating, snapshots, volumes, lbs, pricing = bundle
        now = datetime.now(timezone.utc)
        resources = []
        def add(item, category, entry, extra=None):
            resource = {'key': f"{category}:{item['id']}", 'category': category, 'created': item.get('created'),
                        'name': item.get('name') or item.get('description') or item.get('ip') or str(item['id']), 'rate': hcloud_rate(entry)}
            if extra:
                resource.update(extra)
            resources.append(resource)
        for server in servers:
            entry = hcloud_server_price_entry(server, pricing)
            traffic = hcloud_actual_traffic(server, pricing)
            add(server, 'servers', entry, {'traffic': traffic})
            if server.get('backup_window') is not None:
                percentage = valid_number((pricing.get('server_backup') or {}).get('percentage'))
                if percentage is None:
                    percentage = 20
                rate = hcloud_rate(entry)
                rate = {key: (value * percentage / 100 if value is not None else None) for key, value in rate.items()}
                resources.append({'key': f"backups:{server['id']}", 'category': 'backups', 'name': server.get('name'),
                                  'created': server.get('created'), 'start_at_observation': True, 'rate': rate})
        for kind, items in [('primary', primary), ('floating', floating)]:
            for ip in items:
                entry = hcloud_ip_price_entry(ip, kind, pricing)
                if entry is None and kind == 'primary' and ip.get('type') == 'ipv6':
                    entry = {'price_monthly': {'gross': 0}}
                add(ip, f'{kind}_ips', entry)
        for category, items, pricing_key, size_key in [('snapshots', snapshots, 'image', 'image_size'), ('volumes', volumes, 'volume', 'size')]:
            unit = hcloud_numeric_price(pricing.get(pricing_key) or {}, 'price_per_gb_month')
            for item in items:
                size = valid_number(item.get(size_key))
                entry = {'price_monthly': {'gross': unit * size}} if unit is not None and size is not None else None
                add(item, category, entry)
        for lb in lbs:
            lb_type = lb.get('load_balancer_type') or {}
            entry = hcloud_location_price(lb_type.get('prices') or [], hcloud_resource_location(lb))
            if entry is None:
                group = next((p for p in pricing.get('load_balancer_types') or [] if str(p.get('id')) == str(lb_type.get('id'))), {})
                entry = hcloud_location_price(group.get('prices') or [], hcloud_resource_location(lb))
            traffic = {'out': valid_number(lb.get('outgoing_traffic')), 'included': valid_number(lb.get('included_traffic')),
                       'price': hcloud_numeric_price(entry or {}, 'price_per_tb_traffic')}
            add(lb, 'load_balancers', entry, {'traffic': traffic})
        history = CostHistory(HCLOUD_COST_FILE)
        identity = hashlib.sha256(token.encode()).hexdigest()
        history.observe(account, identity, pricing.get('currency') or 'EUR', resources, now)
        totals = history.totals(account, now)
        return totals, servers, pricing

async def hcloud_capture_before_mutation(token, method, endpoint):
    affects_cost = (method.lower() == 'delete' and re.match(r'^/(servers|primary_ips|floating_ips|images|volumes|load_balancers)/\d+$', endpoint)) or endpoint.endswith(('/actions/change_type', '/actions/enable_backup', '/actions/disable_backup'))
    if not affects_cost:
        return
    account = next((name for name, value in HETZNER_CLOUD_ACCOUNTS.items() if value == token), None)
    if account:
        try:
            await hcloud_sync_costs(token, account)
        except (RuntimeError, OSError, ValueError) as exc:
            logger.warning('Hetzner cost capture before mutation failed: %s', exc)

async def hcloud_cost_history_job(context):
    for account, token in HETZNER_CLOUD_ACCOUNTS.items():
        try:
            await hcloud_sync_costs(token, account)
        except (RuntimeError, OSError, ValueError) as exc:
            logger.warning('Hetzner cost history refresh failed for %s: %s', account, exc)

def hcloud_actions_from_result(result):
    actions = [result.get('action')] + list(result.get('next_actions') or []) + list(result.get('actions') or [])
    return {str(action['id']): action for action in actions if isinstance(action, dict) and action.get('id') is not None}

async def hcloud_wait_action(token, result, timeout=25):
    actions = hcloud_actions_from_result(result)
    deadline = time.monotonic() + timeout
    while any(action.get('status') not in ('success', 'error') for action in actions.values()):
        if time.monotonic() >= deadline:
            return dict(result, success=False, error='Action is still running; refresh the resource before continuing.', action_pending=True)
        await asyncio.sleep(2)
        for aid, action in list(actions.items()):
            if action.get('status') in ('success', 'error'):
                continue
            response = await hcloud_api_request(token, 'get', f'/actions/{aid}')
            if not response.get('success'):
                return dict(result, success=False, error=response.get('error'))
            actions[aid] = response.get('action') or action
    failed = next((a for a in actions.values() if a.get('status') == 'error'), None)
    if failed:
        return dict(result, success=False, error=(failed.get('error') or {}).get('message') or 'Action failed')
    return dict(result, action=None, next_actions=[], actions=list(actions.values()))

def hcloud_token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()

def hcloud_ticket_markup(ticket, item, details=False):
    lang = item['lang']
    rows = []
    if item.get('actions'):
        label = 'refresh' if details else 'hcloud_action_status'
        rows.append([InlineKeyboardButton(get_text('buttons.' + label, lang),
                                          callback_data=f'hcloud_action_status|{ticket}')])
    rows.append([InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=item['back'])])
    return InlineKeyboardMarkup(rows)

def hcloud_ticket_text(ticket, item, details=False):
    lang = item['lang']
    state = item['state']
    body = get_text('messages.hcloud_ticket_' + state, lang, ticket=ticket)
    if details:
        for aid, status in item['statuses'].items():
            label = get_text('messages.hcloud_step_' + status, lang)
            body += f"\n<code>{escape_html(aid)}</code> · {label}"
    if state == 'error' and item.get('failure'):
        body += '\n' + escape_html(item['failure'])
    return body

async def hcloud_flush(context):
    """Persist only ticket metadata, never a password or a provider response."""
    try:
        await context.application.update_persistence()
        await context.application.persistence.flush()
    except Exception:
        logger.exception('Could not flush Hetzner ticket metadata')

async def hcloud_commit_confirmation(update, context):
    """Persist consumption before sending a mutation, including after a bot restart."""
    app = context.application
    if hasattr(app, 'mark_data_for_update_persistence'):
        app.mark_data_for_update_persistence(user_ids=[update.effective_user.id])
    await hcloud_flush(context)

async def hcloud_send_result(update, context, result, text, markup, back='hcloud_servers'):
    if not result.get('success') and not result.get('uncertain'):
        await send_or_edit(update, context, text, markup)
        return
    actions = hcloud_actions_from_result(result)
    lang = get_user_lang(context)
    token, account = hcloud_account_token(context)
    if not token:
        return
    token_hash = hcloud_token_hash(token)
    tickets = context.bot_data.setdefault('hcloud_action_tickets', {})
    for saved in tickets.values():
        if (actions and saved.get('account') == account and saved.get('token_hash') == token_hash
                and set(actions).intersection(saved.get('actions', []))):
            return
    ticket = secrets.token_hex(6)
    statuses = {aid: action.get('status') if action.get('status') in ('success', 'error') else 'running'
                for aid, action in actions.items()}
    failed = next((action for action in actions.values() if action.get('status') == 'error'), None)
    if result.get('uncertain'):
        state = 'unknown'
    elif any(value == 'running' for value in statuses.values()):
        state = 'running'
    elif failed or result.get('reset_warning'):
        state = 'error'
    else:
        state = 'success'
    now = time.time()
    query = update.callback_query
    buttons = markup.inline_keyboard if markup else []
    if buttons and buttons[-1] and getattr(buttons[-1][0], 'callback_data', None):
        back = buttons[-1][0].callback_data
    item = {'account': account, 'token_hash': token_hash, 'actions': list(actions),
            'statuses': statuses, 'state': state, 'created': now, 'next_poll': now + 15,
            'attempts': 0, 'user': update.effective_user.id, 'chat': update.effective_chat.id,
            'message_id': getattr(query.message, 'message_id', None), 'lang': lang, 'back': back,
            'tracking_done': state != 'running', 'failure': result.get('reset_warning') or
            ((failed or {}).get('error') or {}).get('message', '')}
    tickets[ticket] = item
    body = hcloud_ticket_text(ticket, item)
    if not result.get('uncertain') and state != 'error':
        if result.get('root_password') or (result.get('raw') or {}).get('root_password'):
            item['sensitive'] = True
            HCLOUD_PENDING_ACTIONS[ticket] = text
        else:
            item['summary'] = text
        body = text + '\n\n' + body
    try:
        await query.edit_message_text(body, parse_mode='HTML', reply_markup=hcloud_ticket_markup(ticket, item))
    except error.TelegramError as exc:
        logger.warning('Hetzner result edit failed: %s', exc)
        if isinstance(exc, error.BadRequest) and 'not modified' not in str(exc).lower():
            sent = await context.bot.send_message(chat_id=item['chat'], text=body, parse_mode='HTML',
                                                  reply_markup=hcloud_ticket_markup(ticket, item))
            item['message_id'] = sent.message_id
    finally:
        await hcloud_flush(context)

def hcloud_upgrade_ticket(item):
    if 'statuses' in item:
        return
    tracking = item.get('tracking') or {}
    for key in ('chat', 'lang', 'attempts', 'next_poll', 'token_hash'):
        if key in tracking:
            item.setdefault(key, tracking[key])
    item.setdefault('lang', 'fa')
    item.setdefault('attempts', 0)
    item.setdefault('next_poll', 0)
    item['statuses'] = {aid: 'running' for aid in item.get('actions', [])}
    item['state'] = 'unknown' if item.get('tracking_done') else 'running'

async def hcloud_poll_ticket(context, ticket, item, token, manual=False):
    if item.get('tracking_done') and item['state'] in ('success', 'error'):
        return
    if not manual and (item.get('tracking_done') or time.time() < item['next_poll']):
        return
    now = time.time()
    if manual and now - item.get('last_poll', 0) < 3:
        return
    item['last_poll'] = now
    statuses = item['statuses']
    unavailable = False
    for aid, status in list(statuses.items()):
        if status in ('success', 'error'):
            continue
        result = await hcloud_api_request(token, 'get', f'/actions/{aid}')
        action = result.get('action') or {}
        if not result.get('success') or action.get('status') not in ('running', 'success', 'error'):
            unavailable = True
            continue
        statuses[aid] = action['status']
        if action['status'] == 'error':
            item['failure'] = (action.get('error') or {}).get('message', 'Unknown error')
    done = bool(statuses) and all(status in ('success', 'error') for status in statuses.values())
    if done:
        item['state'] = 'error' if 'error' in statuses.values() or item.get('failure') else 'success'
        item['tracking_done'] = True
    elif now - item['created'] >= 3600:
        item.update(state='timeout', tracking_done=True)
    else:
        item['state'] = 'unknown' if unavailable else 'running'
        item['attempts'] += 1
        item['next_poll'] = now + min(15 * 2 ** min(item['attempts'] // 4, 4), 240)
    if item.get('tracking_done'):
        item.pop('tracking', None)
        await hcloud_flush(context)
    if done:
        try:
            await hcloud_sync_costs(token, item['account'])
        except (RuntimeError, ValueError, OSError):
            logger.exception('Hetzner cost refresh failed after action')

async def hcloud_action_status_callback(update, context):
    ticket = update.callback_query.data.split('|', 1)[1]
    async with HCLOUD_ACTION_LOCK:
        item = context.bot_data.get('hcloud_action_tickets', {}).get(ticket)
        token, account = hcloud_account_token(context)
        if (not item or not token or item.get('user') != update.effective_user.id
                or item.get('account') != account or item.get('token_hash') != hcloud_token_hash(token)):
            await update.callback_query.answer(get_text('messages.hcloud_confirmation_expired', get_user_lang(context)), show_alert=True)
            return
        hcloud_upgrade_ticket(item)
        if item.get('sensitive') and ticket not in HCLOUD_PENDING_ACTIONS:
            await hcloud_poll_ticket(context, ticket, item, token, manual=True)
            body = hcloud_ticket_text(ticket, item, details=True)
            await update.callback_query.answer(re.sub(r'<[^>]+>', '', body)[:200], show_alert=True)
            return
        await hcloud_answer(update)
        await hcloud_poll_ticket(context, ticket, item, token, manual=True)
        item['details'] = True
        item['message_id'] = update.callback_query.message.message_id
        body = hcloud_ticket_text(ticket, item, details=True)
        original = HCLOUD_PENDING_ACTIONS.get(ticket) or item.get('summary')
        if original:
            body = original + '\n\n' + body
        try:
            await update.callback_query.edit_message_text(body, parse_mode='HTML',
                reply_markup=hcloud_ticket_markup(ticket, item, details=True))
        except error.TelegramError as exc:
            logger.warning('Hetzner status edit failed: %s', exc)
        await hcloud_flush(context)

async def hcloud_action_tracking_job(context):
    async with HCLOUD_ACTION_LOCK:
        tickets = context.bot_data.get('hcloud_action_tickets') or {}
        for ticket, item in list(tickets.items()):
            if time.time() - item.get('created', 0) > 7 * 86400:
                tickets.pop(ticket, None)
                HCLOUD_PENDING_ACTIONS.pop(ticket, None)
                continue
            if item.get('tracking_done'):
                continue
            hcloud_upgrade_ticket(item)
            token = HETZNER_CLOUD_ACCOUNTS.get(item['account'])
            if not token or hcloud_token_hash(token) != item.get('token_hash'):
                item.update(state='unknown', tracking_done=True)
                HCLOUD_PENDING_ACTIONS.pop(ticket, None)
                continue
            try:
                await hcloud_poll_ticket(context, ticket, item, token)
                if not item.get('tracking_done'):
                    continue
                text = hcloud_ticket_text(ticket, item, item.get('details', False))
                original = HCLOUD_PENDING_ACTIONS.get(ticket) or item.get('summary')
                if item.get('sensitive') and not original:
                    continue
                if original:
                    text = original + '\n\n' + text
                if item.get('message_id'):
                    await context.bot.edit_message_text(chat_id=item['chat'], message_id=item['message_id'],
                        text=text, parse_mode='HTML', reply_markup=hcloud_ticket_markup(ticket, item))
            except Exception:
                logger.exception('Hetzner tracking failed for ticket %s', ticket)

async def hcloud_purchase_preview(update, context, kind, ip_type, location, server_id=None):
    await hcloud_answer(update)
    lang = get_user_lang(context)
    token, account = hcloud_account_token(context)
    back = f'hcloud_server_primary_ips|{server_id}' if server_id else ('hcloud_primary_ips' if kind == 'primary' else 'hcloud_fips')
    if kind not in ('primary', 'floating') or ip_type not in ('ipv4', 'ipv6'):
        return
    locations, pricing_result = await asyncio.gather(hcloud_get_locations(token), hcloud_get_pricing(token))
    loc = next((loc for loc in locations if loc.get('name') == location), None)
    pricing = pricing_result.get('pricing') or {}
    if not loc or not pricing:
        await hcloud_list_error(update, context, get_text('messages.hcloud_locations_unavailable', lang), back)
        return
    if server_id:
        server = await hcloud_get_server(token, server_id)
        issue = hcloud_primary_assignment_issue({'type': ip_type, 'location': loc}, server) if server else 'hcloud_plan_unavailable'
        if issue:
            await hcloud_list_error(update, context, get_text(f'messages.{issue}', lang), back)
            return
    entry = hcloud_ip_price_entry({'type': ip_type, 'location': loc}, kind, pricing)
    if entry is None and kind == 'primary' and ip_type == 'ipv6':
        entry = {'price_monthly': {'gross': '0'}, 'price_hourly': {'gross': '0'}}
    rate = hcloud_rate(entry)
    if all(value is None for value in rate.values()):
        await hcloud_list_error(update, context, get_text('messages.hcloud_price_unavailable', lang), back)
        return
    nonce = secrets.token_hex(8)
    context.user_data['hcloud_purchase'] = {'nonce': nonce, 'account': account, 'token_hash': hcloud_token_hash(token), 'kind': kind, 'type': ip_type,
                                           'location': location, 'server': server_id, 'rate': rate, 'created': time.time(), 'back': back}
    currency = pricing.get('currency') or 'EUR'
    text = get_text('messages.hcloud_purchase_review', lang, kind=get_text('messages.hcloud_kind_' + kind, lang),
                    ip_type=ip_type.upper(), location=escape_html(hcloud_location_text(loc)),
                    server=escape_html(server_id or '-'), hourly=hcloud_money(rate['hourly'], currency, 4), monthly=hcloud_money(rate['monthly'], currency))
    await send_or_edit(update, context, text, InlineKeyboardMarkup([
        [InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=f'hcloud_buy_ip|{nonce}')],
        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=back)]]))

async def hcloud_buy_ip_callback(update, context):
    await hcloud_answer(update)
    nonce = update.callback_query.data.split('|', 1)[1]
    lang = get_user_lang(context)
    token, account = hcloud_account_token(context)
    pending = context.user_data.get('hcloud_purchase') or {}
    if (not token or pending.get('token_hash') != hcloud_token_hash(token) or pending.get('nonce') != nonce
            or pending.get('account') != account or time.time() - pending.get('created', 0) > 600):
        return
    context.user_data.pop('hcloud_purchase', None)
    await hcloud_commit_confirmation(update, context)
    result = await hcloud_get_pricing(token)
    pricing = result.get('pricing') or {}
    entry = hcloud_ip_price_entry({'type': pending['type'], 'location': {'name': pending['location']}}, pending['kind'], pricing)
    if entry is None and pending['kind'] == 'primary' and pending['type'] == 'ipv6' and pricing:
        entry = {'price_monthly': {'gross': '0'}, 'price_hourly': {'gross': '0'}}
    if not pricing or hcloud_rate(entry) != pending['rate']:
        await hcloud_purchase_preview(update, context, pending['kind'], pending['type'], pending['location'], pending['server'])
        return
    if pending['server']:
        server = await hcloud_get_server(token, pending['server'])
        issue = hcloud_primary_assignment_issue({'type': pending['type'], 'location': {'name': pending['location']}}, server) if server else 'hcloud_plan_unavailable'
        if issue:
            await hcloud_list_error(update, context, get_text(f'messages.{issue}', lang), pending['back'])
            return
    if pending['kind'] == 'primary':
        res = await hcloud_create_primary_ip(token, pending['type'], pending['location'], name=f"bot-{nonce}", assignee_id=pending['server'])
        item = res.get('primary_ip') or {}
        key = 'messages.hcloud_create_primary_success'
    else:
        res = await hcloud_create_floating_ip(token, pending['type'], pending['location'], description=f"Telegram Bot ({pending['location']})")
        item = res.get('floating_ip') or {}
        key = 'messages.hcloud_create_fip_success'
    if res.get('success'):
        text = get_text(key, lang, ip=escape_html(item.get('ip', '-')), ip_type=pending['type'], location=escape_html(pending['location']))
        if not hcloud_actions_from_result(res):
            try:
                await hcloud_sync_costs(token, account)
            except (RuntimeError, OSError, ValueError) as exc:
                logger.warning('Cost capture after IP creation failed: %s', exc)
    else:
        text = get_text('messages.hcloud_create_failed', lang, error=escape_html(res.get('error', 'Unknown error')))
    await hcloud_send_result(update, context, res, text, InlineKeyboardMarkup([
        [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=pending['back'])]]), pending['back'])

async def hcloud_recovery_callback(update, context):
    await hcloud_answer(update)
    lang = get_user_lang(context)
    parts = update.callback_query.data.split('|')
    sid, page = parts[1], int(parts[2]) if len(parts) > 2 else 0
    token, _ = hcloud_account_token(context)
    server = await hcloud_get_server(token, sid)
    if not server:
        await hcloud_list_error(update, context, get_text('errors.hcloud_server_not_found', lang))
        return
    try:
        images = await hcloud_get_collection(token, '/images', 'images', {'type': 'backup,snapshot'})
    except RuntimeError as exc:
        await hcloud_list_error(update, context, exc, f'hcloud_server|{sid}')
        return
    images = [img for img in images if not image_issue(img, server.get('server_type') or {}, server.get('disk'))
              and (img.get('type') == 'snapshot' or str(img.get('bound_to')) == sid)]
    images.sort(key=lambda img: img.get('created', ''), reverse=True)
    items, page, pages = hcloud_paginate(images, page)
    buttons = [[InlineKeyboardButton(f"{img.get('type')} · {img.get('created', '')[:16]} · {img.get('description') or img['id']}"[:80],
                 callback_data=f"hcloud_saved_image|{img['id']}|{sid}")] for img in items]
    buttons += hcloud_pagination_buttons(f'hcloud_recovery|{sid}', page, pages, lang)
    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=f'hcloud_server|{sid}')])
    text = get_text('messages.hcloud_recovery_header', lang) + '\n' + get_text('messages.hcloud_list_count', lang, count=len(images), page=page+1, total=pages)
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def hcloud_saved_image_callback(update, context):
    await hcloud_answer(update)
    lang = get_user_lang(context)
    _, image_id, sid = update.callback_query.data.split('|')
    token, _ = hcloud_account_token(context)
    image = await hcloud_get_image(token, image_id)
    if not image or image.get('type') not in ('backup', 'snapshot'):
        await hcloud_list_error(update, context, get_text('errors.hcloud_snapshot_not_found', lang))
        return
    text = get_text('messages.hcloud_saved_image_details', lang, image_id=image_id, kind=image.get('type'),
                    description=escape_html(image.get('description') or '-'), created=escape_html(image.get('created') or '-'),
                    architecture=escape_html(image.get('architecture') or '-'), disk=image.get('disk_size', '-'))
    buttons = [[InlineKeyboardButton(get_text('buttons.hcloud_clone_image', lang), callback_data=f'hcloud_clone_image|{image_id}')]]
    if sid != '0':
        buttons.insert(0, [InlineKeyboardButton(get_text('buttons.hcloud_restore_image', lang), callback_data=f'hcloud_restore_preview|{sid}|{image_id}')])
    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=f'hcloud_recovery|{sid}' if sid != '0' else 'hcloud_snapshots')])
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def hcloud_restore_check(token, sid, image_id):
    server, image = await asyncio.gather(hcloud_get_server(token, sid), hcloud_get_image(token, image_id))
    if not server or not image or image.get('type') not in ('backup', 'snapshot'):
        return server, image, 'hcloud_image_unavailable'
    if server.get('status') != 'off':
        return server, image, 'hcloud_restore_requires_off'
    if hcloud_server_rebuild_protected(server):
        return server, image, 'hcloud_restore_protected'
    if image.get('type') == 'backup' and str(image.get('bound_to')) != str(sid):
        return server, image, 'hcloud_image_unavailable'
    return server, image, image_issue(image, server.get('server_type') or {}, server.get('disk'))

async def hcloud_restore_preview_callback(update, context):
    await hcloud_answer(update)
    lang = get_user_lang(context)
    _, sid, image_id = update.callback_query.data.split('|')
    token, account = hcloud_account_token(context)
    server, image, issue = await hcloud_restore_check(token, sid, image_id)
    if issue:
        await hcloud_list_error(update, context, get_text(f'messages.{issue}', lang), f'hcloud_recovery|{sid}')
        return
    nonce = secrets.token_hex(8)
    context.user_data['hcloud_restore_pending'] = {'nonce': nonce, 'account': account, 'token_hash': hcloud_token_hash(token),
                                                  'server': sid, 'image': image_id, 'created': time.time()}
    await send_or_edit(update, context, get_text('messages.hcloud_restore_confirm', lang, server=escape_html(server.get('name', sid)),
                       image=escape_html(image.get('description') or image_id)), InlineKeyboardMarkup([
        [InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=f'hcloud_restore_apply|{nonce}')],
        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f'hcloud_recovery|{sid}')]]))

async def hcloud_restore_apply_callback(update, context):
    await hcloud_answer(update)
    lang = get_user_lang(context)
    nonce = update.callback_query.data.split('|')[1]
    token, account = hcloud_account_token(context)
    pending = context.user_data.get('hcloud_restore_pending') or {}
    if (not token or pending.get('token_hash') != hcloud_token_hash(token) or pending.get('nonce') != nonce
            or pending.get('account') != account or time.time() - pending.get('created', 0) > 600):
        return
    context.user_data.pop('hcloud_restore_pending', None)
    await hcloud_commit_confirmation(update, context)
    sid, image_id = pending['server'], pending['image']
    _, _, issue = await hcloud_restore_check(token, sid, image_id)
    if issue:
        await hcloud_list_error(update, context, get_text(f'messages.{issue}', lang), f'hcloud_recovery|{sid}')
        return
    res = await hcloud_rebuild_server(token, sid, image_id)
    text = get_text('messages.hcloud_restore_started', lang) if res.get('success') else get_text('messages.hcloud_rebuild_failed', lang, error=escape_html(res.get('error', 'Unknown error')))
    await hcloud_send_result(update, context, res, text, InlineKeyboardMarkup([
        [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=f'hcloud_server|{sid}')]]), f'hcloud_server|{sid}')

async def hcloud_clone_image_callback(update, context):
    await hcloud_answer(update)
    token, account = hcloud_account_token(context)
    image_id = update.callback_query.data.split('|')[1]
    image = await hcloud_get_image(token, image_id)
    if not image or image.get('type') not in ('snapshot', 'backup') or image.get('status', 'available') != 'available':
        await hcloud_list_error(update, context, get_text('messages.hcloud_image_unavailable', get_user_lang(context)))
        return
    context.user_data['hcloud_create'] = {'fixed_image': str(image_id), 'image': str(image_id),
                                         'image_architecture': image.get('architecture'), 'image_disk': image.get('disk_size'), '_account': account}
    context.user_data['state'] = 'awaiting_hcloud_create_server_name'
    await send_or_edit(update, context, get_text('prompts.hcloud_create_server_name', get_user_lang(context)), InlineKeyboardMarkup([
        [InlineKeyboardButton(get_text('buttons.cancel_action', get_user_lang(context)), callback_data='hcloud_servers')]]))

async def hcloud_create_keys_page(update, context, page=0):
    lang = get_user_lang(context)
    token, account = hcloud_account_token(context)
    data = context.user_data.get('hcloud_create') or {}
    if data.get('_account') != account:
        await hcloud_list_error(update, context, get_text('messages.hcloud_confirmation_expired', lang))
        return
    try:
        keys = await hcloud_get_collection(token, '/ssh_keys', 'ssh_keys')
    except RuntimeError as exc:
        await hcloud_list_error(update, context, exc)
        return
    selected = data.setdefault('ssh_keys', [])
    data['ssh_keys'] = selected = [rid for rid in selected if any(str(key['id']) == str(rid) for key in keys)]
    items, page, pages = hcloud_paginate(keys, page)
    buttons = [[InlineKeyboardButton(f"{'✅' if str(key['id']) in selected else '⬜'} {key.get('name') or key['id']}"[:80],
                 callback_data=f"hcloud_key_toggle|{key['id']}|{page}")] for key in items]
    buttons += hcloud_pagination_buttons('hcloud_keys_page', page, pages, lang)
    buttons.append([InlineKeyboardButton(get_text('buttons.hcloud_keys_continue', lang), callback_data='hcloud_create_review')])
    buttons.append([InlineKeyboardButton(get_text('buttons.hcloud_keys_none', lang), callback_data='hcloud_keys_none')])
    buttons.append([InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data='hcloud_servers')])
    await send_or_edit(update, context, get_text('messages.hcloud_select_keys', lang, count=len(selected)), InlineKeyboardMarkup(buttons))

async def hcloud_keys_page_callback(update, context):
    await hcloud_answer(update)
    parts = update.callback_query.data.split('|')
    await hcloud_create_keys_page(update, context, int(parts[1]) if len(parts) > 1 else 0)

async def hcloud_key_toggle_callback(update, context):
    await hcloud_answer(update)
    _, key_id, page = update.callback_query.data.split('|')
    data = context.user_data.get('hcloud_create') or {}
    data.pop('_review', None)
    selected = data.setdefault('ssh_keys', [])
    if key_id in selected:
        selected.remove(key_id)
    else:
        selected.append(key_id)
    await hcloud_create_keys_page(update, context, int(page))

async def hcloud_keys_none_callback(update, context):
    await hcloud_answer(update)
    data = context.user_data.get('hcloud_create') or {}
    data['ssh_keys'] = []
    await hcloud_create_review_callback(update, context)

async def hcloud_create_review_callback(update, context):
    await hcloud_answer(update)
    lang = get_user_lang(context)
    token, account = hcloud_account_token(context)
    data = context.user_data.get('hcloud_create') or {}
    if data.get('_account') != account or not all(data.get(k) for k in ('name', 'server_type', 'image', 'location')):
        await hcloud_list_error(update, context, get_text('messages.hcloud_confirmation_expired', lang))
        return
    types, result = await asyncio.gather(hcloud_get_server_types(token), hcloud_get_pricing(token))
    target = next((st for st in types if st.get('name') == data['server_type']), None)
    pricing = result.get('pricing') or {}
    if not target or not pricing:
        await hcloud_list_error(update, context, get_text('messages.hcloud_price_unavailable', lang))
        return
    entry = hcloud_server_price_entry({'server_type': target, 'location': {'name': data['location']}}, pricing)
    if all(value is None for value in hcloud_rate(entry).values()):
        await hcloud_list_error(update, context, get_text('messages.hcloud_price_unavailable', lang))
        return
    data['_review'] = {'nonce': secrets.token_hex(8), 'created': time.time(), 'rate': hcloud_rate(entry),
                       'token_hash': hcloud_token_hash(token)}
    text = get_text('messages.hcloud_create_review', lang, name=escape_html(data['name']), server_type=escape_html(data['server_type']),
                    image=escape_html(data['image']), location=escape_html(data['location']))
    text += '\n' + get_text('messages.hcloud_create_keys_review', lang, keys=escape_html(', '.join(data.get('ssh_keys') or []) or '-'),
                             hourly=hcloud_money(data['_review']['rate']['hourly'], pricing.get('currency') or 'EUR', 4),
                             monthly=hcloud_money(data['_review']['rate']['monthly'], pricing.get('currency') or 'EUR'))
    await send_or_edit(update, context, text, InlineKeyboardMarkup([
        [InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=f"hcloud_create_confirm|{data['_review']['nonce']}")],
        [InlineKeyboardButton(get_text('buttons.hcloud_ssh_keys', lang), callback_data='hcloud_keys_page|0')],
        [InlineKeyboardButton(get_text('buttons.hcloud_change_location', lang), callback_data='hcloud_create_location_retry')],
        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data='hcloud_servers')]]))


async def hcloud_api_request(token: str, method: str, endpoint: str, **kwargs):
    if not token:
        return {"success": False, "error": "No Hetzner Cloud API token selected."}
    url = endpoint if endpoint.startswith("http") else f"{HCLOUD_API_BASE}{endpoint}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json"
    }
    await hcloud_capture_before_mutation(token, method, endpoint)
    try:
        r = await HTTP_CLIENT.request(method, url, headers=headers, **kwargs)
        r.raise_for_status()
        data = r.json() if r.content else {}
        data["success"] = True
        if method.lower() == 'delete' and not hcloud_actions_from_result(data):
            account = next((name for name, value in HETZNER_CLOUD_ACCOUNTS.items() if value == token), None)
            if account:
                try:
                    await hcloud_sync_costs(token, account)
                except (RuntimeError, OSError, ValueError) as exc:
                    logger.warning('Cost capture after deletion failed: %s', exc)
        return data
    except httpx.HTTPStatusError as e:
        try:
            data = e.response.json()
        except Exception:
            data = {"error": {"message": e.response.text or f"HTTP Error: {e.response.status_code}"}}
        err = data.get("error") or {}
        message = err.get("message") or data.get("message") or f"HTTP Error: {e.response.status_code}"
        return {"success": False, "status_code": e.response.status_code, "error": message, "raw": data,
                "uncertain": method.lower() != 'get' and e.response.status_code >= 500}
    except (httpx.RequestError, json.JSONDecodeError) as e:
        return {"success": False, "error": str(e), "uncertain": method.lower() != 'get'}

async def hcloud_get_servers(token: str, raise_on_error: bool = False):
    servers, page = [], 1
    while True:
        res = await hcloud_api_request(token, "get", "/servers", params={"per_page": 50, "page": page})
        if not res.get("success"):
            logger.error(f"Hetzner Cloud servers request failed: {res.get('error')}")
            if raise_on_error:
                raise RuntimeError(res.get('error') or 'Hetzner API request failed')
            return []
        servers.extend(res.get("servers", []) or [])
        pagination = res.get("meta", {}).get("pagination", {}) or {}
        last_page = int(pagination.get("last_page", page) or page)
        if page >= last_page:
            break
        page += 1
    return servers

async def hcloud_get_server(token: str, server_id: str):
    res = await hcloud_api_request(token, "get", f"/servers/{server_id}")
    return res.get("server") if res.get("success") else None

async def hcloud_get_server_types(token: str):
    items, page = [], 1
    while True:
        res = await hcloud_api_request(token, "get", "/server_types", params={"per_page": 50, "page": page})
        if not res.get("success"):
            logger.error(f"Hetzner Cloud server types request failed: {res.get('error')}")
            return []
        items.extend(res.get("server_types", []) or [])
        pagination = res.get("meta", {}).get("pagination", {}) or {}
        last_page = int(pagination.get("last_page", page) or page)
        if page >= last_page:
            break
        page += 1
    return items

async def hcloud_get_locations(token: str):
    items, page = [], 1
    while True:
        res = await hcloud_api_request(token, "get", "/locations", params={"per_page": 50, "page": page})
        if not res.get("success"):
            logger.error(f"Hetzner Cloud locations request failed: {res.get('error')}")
            return []
        items.extend(res.get("locations", []) or [])
        pagination = res.get("meta", {}).get("pagination", {}) or {}
        last_page = int(pagination.get("last_page", page) or page)
        if page >= last_page:
            break
        page += 1
    return items

async def hcloud_get_datacenters(token: str):
    items, page = [], 1
    while True:
        res = await hcloud_api_request(token, "get", "/datacenters", params={"per_page": 50, "page": page})
        if not res.get("success"):
            logger.error(f"Hetzner Cloud datacenters request failed: {res.get('error')}")
            return []
        items.extend(res.get("datacenters", []) or [])
        pagination = res.get("meta", {}).get("pagination", {}) or {}
        last_page = int(pagination.get("last_page", page) or page)
        if page >= last_page:
            break
        page += 1
    return items

async def hcloud_get_images(token):
    return await hcloud_get_collection(token, '/images', 'images', {'type': 'system'})

async def hcloud_get_pricing(token: str):
    res = await hcloud_api_request(token, "get", "/pricing")
    return res if res.get("success") else {}

async def hcloud_get_primary_ips(token: str, raise_on_error: bool = False):
    primary_ips, page = [], 1
    while True:
        res = await hcloud_api_request(token, "get", "/primary_ips", params={"per_page": 50, "page": page})
        if not res.get("success"):
            logger.error(f"Hetzner Cloud Primary IPs request failed: {res.get('error')}")
            if raise_on_error:
                raise RuntimeError(res.get('error') or 'Hetzner API request failed')
            return []
        primary_ips.extend(res.get("primary_ips", []) or [])
        pagination = res.get("meta", {}).get("pagination", {}) or {}
        last_page = int(pagination.get("last_page", page) or page)
        if page >= last_page:
            break
        page += 1
    return primary_ips

async def hcloud_create_floating_ip(token: str, ip_type: str, location: str, description: str = None, server_id: str = None):
    payload = {"type": ip_type}
    if server_id:
        payload["server"] = int(server_id)
    else:
        payload["home_location"] = location
    if description:
        payload["description"] = description
    return await hcloud_api_request(token, "post", "/floating_ips", json=payload)

async def hcloud_create_primary_ip(token: str, ip_type: str, location: str, name: str = None, assignee_id: str = None):
    payload = {"type": ip_type, "auto_delete": False}
    if assignee_id:
        payload["assignee_type"] = "server"
        payload["assignee_id"] = int(assignee_id)
    else:
        payload["location"] = location
    if name:
        payload["name"] = name
    return await hcloud_api_request(token, "post", "/primary_ips", json=payload)

async def hcloud_create_server(token: str, name: str, server_type: str, image: str, location: str, ssh_keys=None):
    payload = {
        "name": name,
        "server_type": server_type,
        "image": image,
        "location": location,
        "start_after_create": True,
        "public_net": {"enable_ipv4": True, "enable_ipv6": True}
    }
    if ssh_keys:
        payload['ssh_keys'] = [int(key) for key in ssh_keys]
    return await hcloud_api_request(token, "post", "/servers", json=payload)

async def hcloud_update_server(token: str, server_id: str, **fields):
    payload = {k: v for k, v in fields.items() if v is not None}
    if not payload:
        return {"success": False, "error": "No update fields provided."}
    return await hcloud_api_request(token, "put", f"/servers/{server_id}", json=payload)

async def hcloud_delete_server(token: str, server_id: str):
    return await hcloud_api_request(token, "delete", f"/servers/{server_id}")

async def hcloud_change_server_type(token: str, server_id: str, server_type: str, upgrade_disk: bool = False):
    return await hcloud_api_request(
        token, "post", f"/servers/{server_id}/actions/change_type",
        json={"server_type": server_type, "upgrade_disk": bool(upgrade_disk)}
    )

async def hcloud_rebuild_server(token: str, server_id: str, image: str):
    return await hcloud_api_request(token, "post", f"/servers/{server_id}/actions/rebuild", json={"image": image})

async def hcloud_change_protection(token: str, server_id: str, enabled: bool):
    return await hcloud_api_request(
        token, "post", f"/servers/{server_id}/actions/change_protection",
        json={"delete": bool(enabled), "rebuild": bool(enabled)}
    )

def hcloud_server_delete_protected(server: dict) -> bool:
    protection = (server or {}).get("protection") or {}
    return bool(protection.get("delete"))

def hcloud_server_rebuild_protected(server: dict) -> bool:
    protection = (server or {}).get("protection") or {}
    return bool(protection.get("rebuild"))

async def hcloud_create_server_snapshot(token: str, server_id: str, description: str = None):
    if not description:
        description = f"Snapshot from Telegram bot - {datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')}"
    return await hcloud_api_request(
        token, "post", f"/servers/{server_id}/actions/create_image",
        json={"type": "snapshot", "description": description}
    )

async def hcloud_get_snapshots(token: str, server_id: str = None):
    snapshots, page = [], 1
    while True:
        res = await hcloud_api_request(token, "get", "/images", params={"type": "snapshot", "per_page": 50, "page": page})
        if not res.get("success"):
            logger.error(f"Hetzner Cloud snapshots request failed: {res.get('error')}")
            return []
        snapshots.extend(res.get("images", []) or [])
        pagination = res.get("meta", {}).get("pagination", {}) or {}
        last_page = int(pagination.get("last_page", page) or page)
        if page >= last_page:
            break
        page += 1
    if server_id:
        filtered = []
        for img in snapshots:
            created_from = img.get("created_from") or {}
            if str(created_from.get("id")) == str(server_id):
                filtered.append(img)
        snapshots = filtered
    return snapshots

async def hcloud_get_image(token: str, image_id: str):
    if not str(image_id).isdigit():
        images = await hcloud_get_collection(token, '/images', 'images', {'name': image_id})
        return images[0] if len(images) == 1 else None
    res = await hcloud_api_request(token, "get", f"/images/{image_id}")
    return res.get("image") if res.get("success") else None

async def hcloud_change_image_protection(token: str, image_id: str, enabled: bool):
    return await hcloud_api_request(
        token, "post", f"/images/{image_id}/actions/change_protection",
        json={"delete": bool(enabled)}
    )

async def hcloud_delete_image(token: str, image_id: str):
    return await hcloud_api_request(token, "delete", f"/images/{image_id}")

async def hcloud_get_firewalls(token: str):
    firewalls, page = [], 1
    while True:
        res = await hcloud_api_request(token, "get", "/firewalls", params={"per_page": 50, "page": page})
        if not res.get("success"):
            logger.error(f"Hetzner Cloud firewalls request failed: {res.get('error')}")
            return []
        firewalls.extend(res.get("firewalls", []) or [])
        pagination = res.get("meta", {}).get("pagination", {}) or {}
        last_page = int(pagination.get("last_page", page) or page)
        if page >= last_page:
            break
        page += 1
    return firewalls

async def hcloud_get_firewall(token: str, firewall_id: str):
    res = await hcloud_api_request(token, "get", f"/firewalls/{firewall_id}")
    return res.get("firewall") if res.get("success") else None

async def hcloud_apply_firewall_to_server(token: str, firewall_id: str, server_id: str):
    return await hcloud_api_request(
        token, "post", f"/firewalls/{firewall_id}/actions/apply_to_resources",
        json={"apply_to": [{"type": "server", "server": {"id": int(server_id)}}]}
    )

async def hcloud_remove_firewall_from_server(token: str, firewall_id: str, server_id: str):
    return await hcloud_api_request(
        token, "post", f"/firewalls/{firewall_id}/actions/remove_from_resources",
        json={"remove_from": [{"type": "server", "server": {"id": int(server_id)}}]}
    )

def hcloud_firewall_applies_to_server(firewall: dict, server_id: str) -> bool:
    for item in firewall.get("applied_to", []) or []:
        if item.get("type") != "server":
            continue
        server = item.get("server") or {}
        if str(server.get("id")) == str(server_id):
            return True
    return False

def hcloud_firewall_rules_summary(firewall: dict, limit: int = 6) -> str:
    rules = firewall.get("rules", []) or []
    if not rules:
        return "-"
    parts = []
    for rule in rules[:limit]:
        direction = rule.get("direction", "-")
        protocol = rule.get("protocol", "-")
        port = rule.get("port") or "all"
        sources = rule.get("source_ips") or []
        destinations = rule.get("destination_ips") or []
        ips = sources if direction == "in" else destinations
        ip_text = ", ".join(ips[:2]) if ips else "any"
        if len(ips) > 2:
            ip_text += ", ..."
        parts.append(f"• {direction} · {protocol} · {port} · {ip_text}")
    if len(rules) > limit:
        parts.append(f"• ... +{len(rules)-limit}")
    return "\n".join(parts)

async def hcloud_get_floating_ips(token: str, raise_on_error: bool = False):
    floating_ips, page = [], 1
    while True:
        res = await hcloud_api_request(token, "get", "/floating_ips", params={"per_page": 50, "page": page})
        if not res.get("success"):
            logger.error(f"Hetzner Cloud Floating IPs request failed: {res.get('error')}")
            if raise_on_error:
                raise RuntimeError(res.get('error') or 'Hetzner API request failed')
            return []
        floating_ips.extend(res.get("floating_ips", []) or [])
        pagination = res.get("meta", {}).get("pagination", {}) or {}
        last_page = int(pagination.get("last_page", page) or page)
        if page >= last_page:
            break
        page += 1
    return floating_ips

async def hcloud_server_action(token: str, server_id: str, action: str):
    payload = None
    endpoint_action = action
    if action == "rescue_reset":
        rescue = await hcloud_api_request(token, "post", f"/servers/{server_id}/actions/enable_rescue", json={"type": "linux64"})
        if not rescue.get("success"):
            return rescue
        rescue = await hcloud_wait_action(token, rescue)
        if not rescue.get('success'):
            return rescue
        reset = await hcloud_api_request(token, "post", f"/servers/{server_id}/actions/reset")
        if not reset.get("success"):
            rescue["reset_warning"] = reset.get("error", "Reset/power-cycle failed. Rescue is enabled but the server was not rebooted.")
        rescue['next_actions'] = list(reset.get('next_actions') or []) + ([reset['action']] if reset.get('action') else [])
        rescue["composite_action"] = "rescue_reset"
        return rescue
    if action == "enable_rescue":
        endpoint_action = "enable_rescue"
        payload = {"type": "linux64"}
    elif action == "enable_backup":
        endpoint_action = "enable_backup"
    elif action == "disable_backup":
        endpoint_action = "disable_backup"
    elif action == "snapshot":
        return await hcloud_create_server_snapshot(token, server_id)
    elif action == "protect_on":
        return await hcloud_change_protection(token, server_id, True)
    elif action == "protect_off":
        return await hcloud_change_protection(token, server_id, False)
    elif action not in {"poweron", "reboot", "shutdown", "poweroff", "reset", "reset_password"}:
        return {"success": False, "error": f"Unsupported action: {action}"}

    kwargs = {"json": payload} if payload is not None else {}
    return await hcloud_api_request(token, "post", f"/servers/{server_id}/actions/{endpoint_action}", **kwargs)

async def hcloud_floating_ip_action(token: str, floating_ip_id: str, action: str, server_id: str = None):
    if action == "assign":
        return await hcloud_api_request(token, "post", f"/floating_ips/{floating_ip_id}/actions/assign", json={"server": int(server_id)})
    if action == "unassign":
        return await hcloud_api_request(token, "post", f"/floating_ips/{floating_ip_id}/actions/unassign")
    return {"success": False, "error": f"Unsupported Floating IP action: {action}"}

async def hcloud_primary_ip_action(token: str, primary_ip_id: str, action: str, server_id: str = None):
    if action == "assign":
        return await hcloud_api_request(
            token, "post", f"/primary_ips/{primary_ip_id}/actions/assign",
            json={"assignee_type": "server", "assignee_id": int(server_id)}
        )
    if action == "unassign":
        return await hcloud_api_request(token, "post", f"/primary_ips/{primary_ip_id}/actions/unassign")
    return {"success": False, "error": f"Unsupported Primary IP action: {action}"}

async def hcloud_change_primary_ip_protection(token: str, primary_ip_id: str, enabled: bool):
    return await hcloud_api_request(
        token, "post", f"/primary_ips/{primary_ip_id}/actions/change_protection",
        json={"delete": bool(enabled)}
    )

def hcloud_primary_ip_delete_protected(primary_ip: dict) -> bool:
    protection = (primary_ip or {}).get("protection") or {}
    return bool(protection.get("delete"))


def hcloud_resource_location(resource: dict) -> dict:
    """Current API location, with fallback for older saved responses."""
    location = resource.get('location') or resource.get('home_location')
    if isinstance(location, dict):
        return location
    datacenter = resource.get('datacenter') or {}
    return (datacenter.get('location') or {}) if isinstance(datacenter, dict) else {}

def hcloud_primary_assignment_issue(item: dict, server: dict) -> str | None:
    if item.get('blocked'):
        return 'hcloud_ip_blocked'
    if item.get('assignee_id') is not None:
        return 'hcloud_ip_delete_assigned'
    ip_location = hcloud_resource_location(item)
    server_location = hcloud_resource_location(server)
    same_location = (ip_location.get('id') is not None and server_location.get('id') is not None
                     and str(ip_location['id']) == str(server_location['id']))
    if not same_location:
        same_location = bool(ip_location.get('name') and ip_location.get('name') == server_location.get('name'))
    if not same_location:
        return 'hcloud_ip_location_mismatch'
    if server.get('status') != 'off':
        return 'hcloud_primary_server_must_be_off'
    ip_type = item.get('type')
    if ip_type not in ('ipv4', 'ipv6'):
        return 'hcloud_ip_type_unavailable'
    if (server.get('public_net') or {}).get(ip_type):
        return 'hcloud_primary_type_occupied'
    return None

def hcloud_floating_assignment_issue(item: dict, server: dict) -> str | None:
    if item.get('blocked'):
        return 'hcloud_ip_blocked'
    zone = hcloud_resource_location(item).get('network_zone')
    if not zone or zone != hcloud_resource_location(server).get('network_zone'):
        return 'hcloud_ip_zone_mismatch'
    ip_type = item.get('type')
    public_ip = (server.get('public_net') or {}).get(ip_type) if ip_type in ('ipv4', 'ipv6') else None
    if not public_ip or public_ip.get('blocked'):
        return 'hcloud_floating_requires_primary'
    assigned = item.get('server')
    assigned_id = assigned.get('id') if isinstance(assigned, dict) else assigned
    if assigned_id is not None and str(assigned_id) == str(server.get('id')):
        return 'hcloud_ip_already_on_server'
    return None

async def hcloud_get_ip(token: str, kind: str, ip_id: str):
    resource = 'primary_ips' if kind == 'primary' else 'floating_ips'
    key = 'primary_ip' if kind == 'primary' else 'floating_ip'
    res = await hcloud_api_request(token, 'get', f'/{resource}/{ip_id}')
    return res.get(key) if res.get('success') else None

async def hcloud_validate_assignment(update, context, kind: str, ip_id: str, server_id: str) -> bool:
    token, _ = hcloud_account_token(context)
    item = await hcloud_get_ip(token, kind, ip_id)
    server = await hcloud_get_server(token, server_id)
    lang = get_user_lang(context)
    if not item:
        key = 'errors.hcloud_primary_ip_not_found' if kind == 'primary' else 'errors.hcloud_fip_not_found'
    elif not server:
        key = 'errors.hcloud_server_not_found'
    else:
        issue = (hcloud_primary_assignment_issue if kind == 'primary' else hcloud_floating_assignment_issue)(item, server)
        if not issue:
            return True
        key = f'messages.{issue}'
    back = f'hcloud_server_primary_ips|{server_id}' if kind == 'primary' else f'hcloud_fip|{ip_id}'
    await send_or_edit(update, context, get_text(key, lang), InlineKeyboardMarkup([
        [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=back)]]))
    return False

async def hcloud_ip_delete_flow(update, context, kind: str, confirm: bool):
    query = update.callback_query
    if confirm:
        await query.answer()
        data = query.data
    else:
        data = await hcloud_consume_confirmation(update, context)
        if not data:
            return
    lang = get_user_lang(context)
    token, account = hcloud_account_token(context)
    ip_id = data.split('|', 1)[1]
    prefix = 'hcloud_primary' if kind == 'primary' else 'hcloud_fip'
    detail = f'hcloud_primary_ip|{ip_id}' if kind == 'primary' else f'hcloud_fip|{ip_id}'
    listing = 'hcloud_primary_ips' if kind == 'primary' else 'hcloud_fips'
    item = await hcloud_get_ip(token, kind, ip_id)
    buttons = [[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=detail)]]
    if not item:
        key = 'errors.hcloud_primary_ip_not_found' if kind == 'primary' else 'errors.hcloud_fip_not_found'
        text = get_text(key, lang)
        buttons[0][0] = InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=listing)
    elif (item.get('protection') or {}).get('delete'):
        text = get_text('messages.hcloud_ip_delete_protected', lang)
    elif (item.get('assignee_id') is not None if kind == 'primary' else bool(item.get('server'))):
        text = get_text('messages.hcloud_ip_delete_assigned', lang)
    elif confirm:
        text = get_text('messages.hcloud_ip_delete_confirm', lang,
                        ip=escape_html(item.get('ip', '-')), ip_type=escape_html(item.get('type', '-')))
        buttons.insert(0, [InlineKeyboardButton(get_text('buttons.confirm_action', lang),
            callback_data=hcloud_confirmation(context, f'{prefix}_delete|{ip_id}'))])
    else:
        resource = 'primary_ips' if kind == 'primary' else 'floating_ips'
        res = await hcloud_api_request(token, 'delete', f'/{resource}/{ip_id}')
        if res.get('success'):
            text = get_text('messages.hcloud_ip_delete_success', lang, ip=escape_html(item.get('ip', '-')))
            buttons[0][0] = InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=listing)
        else:
            text = get_text('messages.hcloud_ip_delete_failed', lang, error=escape_html(res.get('error', 'Unknown error')))
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def hcloud_primary_delete_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await hcloud_ip_delete_flow(update, context, 'primary', True)

async def hcloud_primary_delete_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await hcloud_ip_delete_flow(update, context, 'primary', False)

async def hcloud_fip_delete_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await hcloud_ip_delete_flow(update, context, 'floating', True)

async def hcloud_fip_delete_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await hcloud_ip_delete_flow(update, context, 'floating', False)

def hcloud_public_ips(server: dict) -> str:
    public_net = server.get("public_net", {}) or {}
    ipv4 = ((public_net.get("ipv4") or {}).get("ip")) or "-"
    ipv6 = ((public_net.get("ipv6") or {}).get("ip")) or "-"
    return f"IPv4: <code>{escape_html(ipv4)}</code>\nIPv6: <code>{escape_html(ipv6)}</code>"

def hcloud_account_token(context: ContextTypes.DEFAULT_TYPE):
    account = context.user_data.get("hcloud_account")
    return HETZNER_CLOUD_ACCOUNTS.get(account), account

def hcloud_format_eur(value, decimals: int = 2, trim: bool = True) -> str:
    try:
        number = float(value)
    except Exception:
        return "-"
    text = f"{number:.{decimals}f}"
    if trim and "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"€{text}"

def hcloud_format_gb(value, decimals: int = 2) -> str:
    try:
        number = float(value)
    except Exception:
        return "-"
    return f"{number:.{decimals}f}"

def hcloud_image_delete_protected(image: dict) -> bool:
    protection = image.get("protection") or {}
    return bool(protection.get("delete"))

HCLOUD_LIST_PAGE_SIZE = 5

def hcloud_paginate(items: list, page: int, per_page: int = HCLOUD_LIST_PAGE_SIZE):
    total_pages = max((len(items) + per_page - 1) // per_page, 1)
    page = max(0, min(int(page or 0), total_pages - 1))
    return items[page * per_page:(page + 1) * per_page], page, total_pages

def hcloud_pagination_buttons(prefix: str, page: int, total_pages: int, lang: str):
    if total_pages <= 1:
        return []
    row = []
    if page > 0:
        row.append(InlineKeyboardButton("⬅️", callback_data=f"{prefix}|{page-1}"))
    row.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        row.append(InlineKeyboardButton("➡️", callback_data=f"{prefix}|{page+1}"))
    return [row]

def hcloud_price_values(server_type_obj: dict) -> tuple[str | None, str | None]:
    prices = server_type_obj.get("prices") or []
    if not prices:
        return None, None
    preferred = None
    for item in prices:
        if (item.get("location") or "").lower() in {"fsn1", "nbg1", "hel1"}:
            preferred = item
            break
    item = preferred or prices[0]
    monthly = ((item.get("price_monthly") or {}).get("gross") or (item.get("price_monthly") or {}).get("net"))
    hourly = ((item.get("price_hourly") or {}).get("gross") or (item.get("price_hourly") or {}).get("net"))
    return monthly, hourly

def hcloud_price_text(server_type_obj: dict) -> str:
    monthly, hourly = hcloud_price_values(server_type_obj)
    if monthly is None and hourly is None:
        return "-"
    return f"{hcloud_format_eur(monthly, 2)}/mo · {hcloud_format_eur(hourly, 4)}/h"


def hcloud_server_type_price(server: dict, pricing: dict | None = None) -> str:
    entry = hcloud_server_price_entry(server, pricing)
    if entry is None:
        return '-'
    currency = (pricing or {}).get('currency') or 'EUR'
    return (f"{hcloud_money(hcloud_numeric_price(entry, 'price_monthly'), currency)}/mo · "
            f"{hcloud_money(hcloud_numeric_price(entry, 'price_hourly'), currency, 4)}/h")

def hcloud_human_gb(value) -> str:
    try:
        value = float(value)

        if value > 1024 ** 4:
            return f"{value / (1024 ** 4):.2f} TB"
        return f"{value / (1024 ** 3):.2f} GB"
    except Exception:
        return "-"

def hcloud_country_flag(country: str) -> str:
    flags = {
        "DE": "🇩🇪", "FI": "🇫🇮", "US": "🇺🇸", "SG": "🇸🇬",
        "Germany": "🇩🇪", "Finland": "🇫🇮", "United States": "🇺🇸", "Singapore": "🇸🇬"
    }
    return flags.get(str(country or '').strip(), "🌍")

def hcloud_location_button_label(loc: dict) -> str:
    flag = hcloud_country_flag(loc.get('country'))
    name = loc.get('name') or '-'
    city = loc.get('city') or loc.get('description') or ''
    country = loc.get('country') or ''
    suffix = f" · {city}, {country}" if city or country else ""
    return f"{flag} {name}{suffix}"

def hcloud_server_type_button_label(st: dict, location=None, pricing=None) -> str:
    name = st.get('name') or '-'
    cores = st.get('cores') or '-'
    memory = st.get('memory') or '-'
    disk = st.get('disk') or '-'
    price = (hcloud_server_type_price({'server_type': st, 'location': {'name': location}}, pricing)
             if location else hcloud_price_text(st))
    return f"{name} · {cores} CPU · {memory}GB RAM · {disk}GB · {price}"

def hcloud_server_type_available_in_location(st: dict, location_name: str | None) -> bool:
    """Return True only for server types currently orderable in the selected location.

    Hetzner's newer server_type payload exposes a per-location list with an
    `available` flag. Older payloads may only expose prices per location; in
    that case we keep the type visible so the bot remains backward compatible.
    """
    if not location_name:
        return True

    if st.get('deprecated') is True or st.get('deprecation'):
        return False
    locations = st.get('locations') or []
    if isinstance(locations, list) and locations:
        matched = False
        for item in locations:
            loc = item.get('location') if isinstance(item, dict) and isinstance(item.get('location'), dict) else item
            loc_name = loc.get('name') if isinstance(loc, dict) else item.get('name') if isinstance(item, dict) else None
            if str(loc_name) != str(location_name):
                continue
            matched = True
            if item.get('deprecation') or item.get('deprecated') is True:
                return False
            available = item.get('available')
            if available is False:
                return False
            return True

        if not matched:
            return False

    prices = st.get('prices') or []
    if isinstance(prices, list) and prices:
        price_locations = {str(x.get('location')) for x in prices if isinstance(x, dict) and x.get('location')}
        if price_locations and str(location_name) not in price_locations:
            return False
    return True

def hcloud_short_image_label(img: dict) -> str:
    name = img.get('name') or str(img.get('id') or '-')
    desc = img.get('description') or ''
    return f"{name} · {desc}"[:64]

def hcloud_traffic_percent(total_bytes, quota_tb: float) -> float | None:
    try:
        quota_bytes = float(quota_tb) * (1024 ** 4)
        if quota_bytes <= 0 or total_bytes is None:
            return None
        return (float(total_bytes) / quota_bytes) * 100
    except Exception:
        return None

def hcloud_location_text(obj: dict) -> str:
    if not obj:
        return "-"
    parts = []
    for key in ("name", "description", "city", "country"):
        value = obj.get(key)
        if value and str(value) not in parts:
            parts.append(str(value))
    nested_location = obj.get("location") if isinstance(obj.get("location"), dict) else None
    if nested_location:
        for key in ("name", "city", "country"):
            value = nested_location.get(key)
            if value and str(value) not in parts:
                parts.append(str(value))
    return " / ".join(parts) if parts else "-"

def hcloud_server_location_info(server: dict, assigned_primary_ips: list[dict] | None = None) -> tuple[str, str]:
    """Return human-readable datacenter and location for a server.

    Hetzner normally returns this on the server object as
    server.datacenter + server.datacenter.location. Some responses may omit it,
    while assigned Primary IP objects still include datacenter data.
    """
    candidates = []
    dc_obj = server.get('datacenter') if isinstance(server.get('datacenter'), dict) else None
    if dc_obj:
        candidates.append(dc_obj)

    loc_obj = server.get('location') if isinstance(server.get('location'), dict) else None
    if loc_obj:
        candidates.append({'location': loc_obj})

    if assigned_primary_ips:
        for ip in assigned_primary_ips:
            ip_dc = ip.get('datacenter') if isinstance(ip.get('datacenter'), dict) else None
            if ip_dc:
                candidates.append(ip_dc)

    for dc in candidates:
        datacenter = hcloud_location_text(dc)
        nested = dc.get('location') if isinstance(dc.get('location'), dict) else None
        location = hcloud_location_text(nested or dc)
        if datacenter != '-' or location != '-':
            return datacenter, location

    return '-', '-'

def hcloud_primary_ip_assignee_label(item: dict, servers: list[dict] | None = None) -> str:
    assignee_id = item.get("assignee_id")
    if not assignee_id:
        return "-"
    if item.get('assignee_type', 'server') != 'server':
        return f"{item.get('assignee_type')}:{assignee_id}"
    if servers:
        server = next((s for s in servers if str(s.get("id")) == str(assignee_id)), None)
        if server:
            return server.get("name") or str(assignee_id)
    return str(assignee_id)


def hcloud_money(value, currency: str = 'EUR', decimals: int = 2) -> str:
    if value is None:
        return '-'
    prefix = {'EUR': '€', 'USD': '$'}.get(currency, f'{currency} ')
    return f'{prefix}{float(value):.{decimals}f}'

def hcloud_location_price(prices: list, location: dict) -> dict | None:
    name = location.get('name')
    for entry in prices:
        value = entry.get('location')
        price_name = value.get('name') if isinstance(value, dict) else value
        if name and price_name == name:
            return entry
    return None

def hcloud_server_price_entry(server: dict, pricing: dict | None = None) -> dict | None:
    server_type = server.get('server_type') or {}
    location = hcloud_resource_location(server)
    entry = hcloud_location_price(server_type.get('prices') or [], location)
    if entry:
        return entry
    for item in (pricing or {}).get('server_types') or []:
        if ((server_type.get('id') is not None and str(item.get('id')) == str(server_type['id']))
                or (server_type.get('name') and item.get('name') == server_type['name'])):
            return hcloud_location_price(item.get('prices') or [], location)
    return None

def hcloud_ip_price_entry(item: dict, kind: str, pricing: dict) -> dict | None:
    category = 'primary_ips' if kind == 'primary' else 'floating_ips'
    for group in pricing.get(category) or []:
        if group.get('type') == item.get('type'):
            return hcloud_location_price(group.get('prices') or [], hcloud_resource_location(item))
    return None

def hcloud_numeric_price(entry: dict, key: str) -> float | None:
    price = entry.get(key) or {}
    for basis in ('gross', 'net'):
        try:
            value = float(price[basis])
            if math.isfinite(value) and value >= 0:
                return value
        except (KeyError, TypeError, ValueError):
            pass
    return None

def hcloud_resource_month_cost(resource: dict, price_entry: dict | None, now: datetime | None = None) -> float | None:
    """Estimate existing resource cost; no invoice or historical usage API."""
    if price_entry is None:
        return None
    now = now or datetime.now(timezone.utc)
    now = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    end = (datetime(now.year + 1, 1, 1, tzinfo=timezone.utc) if now.month == 12
           else datetime(now.year, now.month + 1, 1, tzinfo=timezone.utc))
    try:
        created = datetime.fromisoformat(str(resource['created']).replace('Z', '+00:00'))
        created = created.replace(tzinfo=timezone.utc) if created.tzinfo is None else created.astimezone(timezone.utc)
    except (KeyError, ValueError, TypeError):
        return None
    seconds = max((now - max(start, created)).total_seconds(), 0)
    monthly = hcloud_numeric_price(price_entry, 'price_monthly')
    hourly = hcloud_numeric_price(price_entry, 'price_hourly')
    if hourly is not None:
        cost = math.ceil(seconds / 3600) * hourly
    elif monthly is not None:
        cost = monthly * seconds / (end - start).total_seconds()
    else:
        return None
    return min(cost, monthly) if monthly is not None else cost

def hcloud_month_progress_ratio() -> float:
    now = datetime.utcnow()
    start = datetime(now.year, now.month, 1)
    if now.month == 12:
        end = datetime(now.year + 1, 1, 1)
    else:
        end = datetime(now.year, now.month + 1, 1)
    total = max((end - start).total_seconds(), 1)
    used = max((now - start).total_seconds(), 0)
    return min(max(used / total, 0), 1)


def hcloud_server_month_cost_estimate(server: dict, pricing: dict | None = None, now: datetime | None = None) -> float | None:
    return hcloud_resource_month_cost(server, hcloud_server_price_entry(server, pricing), now)

async def hcloud_estimate_server_traffic(token: str, server_id: str, server=None):
    server = server or await hcloud_get_server(token, server_id)
    if server:
        actual = hcloud_actual_traffic(server)
        if actual['total'] is not None:
            return actual
    now = datetime.utcnow()
    start = datetime(now.year, now.month, 1).isoformat() + "Z"
    end = now.isoformat() + "Z"
    res = await hcloud_api_request(token, "get", f"/servers/{server_id}/metrics", params={"type": "network", "start": start, "end": end, "step": 3600})
    if not res.get("success"):
        return {"in": None, "out": None, "total": None}
    metrics = ((res.get("metrics") or {}).get("time_series") or {})
    totals = {"in": 0.0, "out": 0.0}
    found = False
    for key, series in metrics.items():
        key_l = key.lower()
        if "bandwidth" not in key_l:
            continue
        direction = "out" if ("out" in key_l or "tx" in key_l) else ("in" if ("in" in key_l or "rx" in key_l) else None)
        if not direction:
            continue
        values = series.get("values") or []
        last_ts = None
        for pair in values:
            try:
                ts = float(pair[0])
                val = float(pair[1])
                if last_ts is None:
                    last_ts = ts
                    continue
                dt = max(ts - last_ts, 0)
                last_ts = ts

                totals[direction] += max(val, 0) * dt
                found = True
            except Exception:
                continue
    if not found:
        return {"in": None, "out": None, "total": None}
    return {"in": totals["in"], "out": totals["out"], "total": totals["in"] + totals["out"]}

def hcloud_action_label(action: str, lang: str) -> str:
    labels = {
        "poweron": "Power On",
        "reboot": "Reboot",
        "shutdown": "Shutdown",
        "poweroff": "Power Off",
        "reset": "Hard Reset",
        "reset_password": "Reset Root Password",
        "enable_rescue": "Enable Rescue",
        "rescue_reset": "Rescue + Power Cycle",
        "snapshot": "Create Snapshot",
        "enable_backup": "Enable Backups",
        "disable_backup": "Disable Backups",
        "protect_on": "Enable Protection",
        "protect_off": "Disable Protection",
    }
    return labels.get(action, action)

async def hcloud_traffic_job(context):
    config = load_config()
    if config and config.get('notifications', {}).get('enabled', True):
        await hcloud_check_traffic_alerts(context, config)

async def hcloud_check_traffic_alerts(context, config):
    settings = config.setdefault('hcloud_traffic_alerts', {'enabled': True, 'quota_tb': 20, 'threshold_percent': 85, 'notified': {}})
    outgoing_settings = config.setdefault('hcloud_outgoing_alerts', {'enabled': True, 'threshold_percent': 85, 'notified': {}})
    recipients = {int(value.strip()) for value in os.getenv('TELEGRAM_ADMIN_IDS', '').split(',') if value.strip().isdigit()}
    recipients.update(((config.get('notifications') or {}).get('recipients') or {}).get('__default__') or [])
    if not recipients:
        return
    month = datetime.now(timezone.utc).strftime('%Y-%m')
    changed = False
    for account, token in HETZNER_CLOUD_ACCOUNTS.items():
        try:
            servers = await hcloud_get_servers(token, True)
        except RuntimeError as exc:
            logger.warning('Traffic alerts fetch failed: %s', exc)
            continue
        pricing = (await hcloud_get_pricing(token)).get('pricing') or {}
        for server in servers:
            sid = str(server['id'])
            traffic = await hcloud_estimate_server_traffic(token, sid, server=server)
            quota = hcloud_actual_traffic(server, pricing)['included']
            for direction, alert, limit, message in [
                ('in', settings, (valid_number(settings.get('quota_tb', 20)) or 20) * 1024 ** 4, 'hcloud_traffic_alert_notification'),
                ('out', outgoing_settings, quota, 'hcloud_outgoing_alert_notification')]:
                if not alert.get('enabled', True) or limit is None or limit <= 0:
                    continue
                threshold = valid_number(alert.get('threshold_percent', 85)) or 85
                pct = hcloud_traffic_percent(traffic.get(direction), limit / (1024 ** 4))
                if pct is None or pct < threshold:
                    continue
                key = f'{month}:{account}:{sid}:{direction}:{threshold:g}'
                notified = alert.setdefault('notified', {})
                if notified.get(key):
                    continue
                await send_notification(context, recipients, f'messages.{message}', account=account,
                                        server=server.get('name', sid), used=hcloud_human_gb(traffic.get(direction)),
                                        quota=hcloud_human_gb(limit), percent=f'{pct:.1f}%', threshold=f'{threshold:g}%', add_settings_button=True)
                notified[key] = True
                changed = True
    if changed:
        latest = load_config()
        if latest is not None:
            for name, alert in [('hcloud_traffic_alerts', settings), ('hcloud_outgoing_alerts', outgoing_settings)]:
                latest.setdefault(name, {}).setdefault('notified', {}).update(alert.get('notified') or {})
                latest[name]['notified'] = {key: value for key, value in latest[name]['notified'].items() if key.startswith(month + ':')}
            save_config(latest)

def policy_zone(policy):
    return get_policy_provider(policy), policy.get('account_nickname'), policy.get('zone_name')

def policy_targets(policy):
    return {(policy_zone(policy), name) for name in policy.get('record_names', [])}

def policy_version(policy):
    pending = policy.get('pending_primary_change') or {}
    return (policy.get('policy_id'), pending.get('revision'), policy.get('primary_ip'),
            policy_zone(policy), tuple(policy.get('record_names', [])), policy.get('check_port'),
            tuple(policy.get('backup_ips', [])), policy.get('primary_monitoring_group'),
            policy.get('backup_monitoring_group'), policy.get('monitoring_group'),
            policy.get('auto_failback', True), policy.get('failback_minutes'), policy.get('failover_minutes'),
            policy.get('ips'), policy.get('rotation_algorithm'), policy.get('record_ids'),
            policy.get('rotation_min_hours'), policy.get('rotation_max_hours'),
            policy.get('check_type'), policy.get('pending_primary_change'), policy.get('rank_backups', False))

def policy_position(config, kind, identity):
    key = 'load_balancer_policies' if kind == 'lb' else 'failover_policies'
    items = (config or {}).get(key, [])
    for index, item in enumerate(items):
        if item.get('policy_id') == identity:
            return index
    raise IndexError(identity)

def select_policy(context, query, config, kind):
    key = 'load_balancer_policies' if kind == 'lb' else 'failover_policies'
    data = getattr(query, 'data', '') or ''
    parts = data.split('|')
    if parts[0] in (kind + '_policy_view', kind + '_policy_edit', kind + '_policy_toggle',
                    'failover_policy_toggle_failback', 'toggle_maintenance'):
        identity = parts[-1]
    else:
        identity = context.user_data.get('edit_policy_id')
    if not identity:
        raise IndexError('No selected policy')
    index = policy_position(config, kind, identity)
    context.user_data['edit_policy_id'] = config[key][index]['policy_id']
    context.user_data['edit_policy_index'] = index
    context.user_data['editing_policy_type'] = kind
    for field in ('is_editing_policy_records', 'policy_all_records', 'policy_selected_records',
                  'current_selection_zone', 'record_selection_purpose'):
        context.user_data.pop(field, None)
    context.user_data.pop('edit_policy_field', None)
    context.user_data.pop('edit_field_policy_id', None)
    return index

def find_policy(config, identity):
    for key in ('failover_policies', 'load_balancer_policies'):
        for item in (config or {}).get(key, []):
            if item.get('policy_id') == identity:
                return item
    return None

def current_policy(policy):
    config = load_config()
    live = find_policy(config, policy.get('policy_id'))
    if (not live or not live.get('enabled', True) or live.get('maintenance_mode')
            or policy_version(policy) != policy_version(live)):
        return None, None
    return config, live

def policy_is_current(policy):
    return current_policy(policy)[1] is not None

def selected_dns_records(policy, records, target_ip):
    """Match only the selected address family, and never guess between duplicate names."""
    if records is None or not is_valid_ip(target_ip):
        return None
    zone = policy['zone_name']
    family = 'AAAA' if ':' in target_ip else 'A'
    names = set(policy.get('record_names', []))
    bindings = policy.get('record_ids', {})
    matches = {}
    for record in records:
        name = get_short_name(record.get('name', ''), zone)
        if name not in names or record.get('type', '').upper() != family:
            continue
        if not record.get('id') or name in matches:
            return None
        if bindings and str(record['id']) != str(bindings.get(name)):
            return None
        if get_policy_provider(policy) == 'arvan':
            raw = record.get('raw') or {}
            values = raw.get('value') or raw.get('values')
            if isinstance(values, list) and len(values) > 1:
                return None
        matches[name] = record
    return matches if names and matches.keys() == names else None

def normalized_address(value):
    return str(ipaddress.ip_address(value)) if is_valid_ip(value) else value

_zone_generation = {}

class DNSCycle:
    """Reuse a zone listing within a pass. A write always requires a fresh readback."""
    def __init__(self):
        self.zones = {}
        self.records = {}
        self.generations = {}

    async def read(self, policy, ip, refresh=False):
        provider, account, zone = policy_zone(policy)
        token = get_account_token(provider, account)
        if not token or not zone:
            return None
        if provider == 'cloudflare':
            if account not in self.zones:
                self.zones[account] = {z['name']: z['id'] for z in await get_all_zones(token)}
            zone_id = self.zones[account].get(zone)
            if not zone_id:
                return None
        else:
            zone_id = zone
        key = policy_zone(policy)
        if refresh or key not in self.records or self.generations.get(key) != _zone_generation.get(key, 0):
            self.records[key] = await (arvan_get_dns_records(token, zone_id) if provider == 'arvan'
                                       else get_dns_records(token, zone_id))
            self.generations[key] = _zone_generation.get(key, 0)
        return selected_dns_records(policy, self.records[key], ip)

    def invalidate(self, policy):
        key = policy_zone(policy)
        self.records.pop(key, None)
        _zone_generation[key] = _zone_generation.get(key, 0) + 1

_dns_locks = {}

def dns_lock(policy):
    return _dns_locks.setdefault(policy_zone(policy), asyncio.Lock())

def update_policy_runtime(policy, **changes):
    config, live = current_policy(policy)
    if not live:
        return False
    for key, value in changes.items():
        if value is None:
            live.pop(key, None)
            policy.pop(key, None)
        else:
            live[key] = copy.deepcopy(value)
            policy[key] = copy.deepcopy(value)
    save_config(config)
    return True

async def log_policy_event(config, policy, event_type, **details):
    event = {'timestamp': datetime.now().isoformat(), 'event_type': event_type,
             'policy_name': policy.get('policy_name'), 'policy_id': policy['policy_id'], **details}
    try:
        await monitoring_log_transaction(config, event=event)
    except Exception:
        logger.exception("Could not save policy event %s", event_type)

def policy_recipients(config, policy):
    recipients = config.get('notifications', {}).get('recipients', {})
    return set(SUPER_ADMIN_IDS) | set(recipients.get('__policy__' + policy['policy_name'],
                                                    recipients.get('__default__', [])))

async def policy_alert(context, config, policy, key, **values):
    if config.get('notifications', {}).get('enabled', True):
        await send_notification(context, policy_recipients(config, policy), 'messages.' + key,
                                policy_name=policy['policy_name'], add_settings_button=True, **values)

_primary_rechecks = set()

def recheck_after_stale_write(context, policy):
    """A provider can finish an already submitted write after the user edits the rule."""
    latest = find_policy(load_config(), policy['policy_id'])
    if not latest or not primary_pending(latest) or not policy_is_current(latest):
        return
    if primary_pending(latest).get('revision') == primary_pending(policy).get('revision'):
        return

    async def reconcile():
        try:
            await check_one_policy(context, latest)
        except Exception:
            logger.exception("Could not reconcile edited primary; pending for next health check")

    task = asyncio.create_task(reconcile())
    _primary_rechecks.add(task)
    task.add_done_callback(_primary_rechecks.discard)

async def apply_policy_dns(context, policy, dns, records, target, event, previous, *, grouped=False):
    """Called under the zone lock. Save retry intent before the first provider write."""
    config, live = current_policy(policy)
    if not live:
        return 'stale'
    bindings = {name: str(record['id']) for name, record in records.items()}
    retry = {'target': target, 'event': event, 'previous': previous}
    if not update_policy_runtime(policy, record_ids=bindings, dns_retry=retry):
        return 'stale'
    provider, account, zone = policy_zone(policy)
    token = get_account_token(provider, account)
    zone_id = dns.zones[account][zone] if provider == 'cloudflare' else zone
    changed = 0
    attempted = False
    for record in records.values():
        if normalized_address(record.get('content')) == target:
            continue
        if not policy_is_current(policy):
            dns.invalidate(policy)
            if attempted:
                recheck_after_stale_write(context, policy)
            return 'stale'
        attempted = True
        try:
            result = await update_provider_record(provider, token, zone_id, record, target, policy=policy)
            if result.get('success') is True:
                changed += 1
        except Exception:
            logger.exception("DNS update failed for %s", record['name'])
    if attempted:
        dns.invalidate(policy)
        if not policy_is_current(policy):
            recheck_after_stale_write(context, policy)
            return 'stale'
        try:
            verified = await dns.read(policy, target, refresh=True)
        except Exception:
            logger.exception("DNS verification failed for %s", zone)
            verified = None
    else:
        verified = records
    config, live = current_policy(policy)
    if not live:
        if attempted:
            recheck_after_stale_write(context, policy)
        return 'stale'
    total = len(records)
    confirmed = sum(normalized_address(r.get('content')) == target for r in (verified or {}).values())
    status = context.bot_data.setdefault('health_status', {}).setdefault(policy['policy_id'], {})
    if confirmed != total:
        status['active_ip'] = None
        failure = (target, confirmed, total)
        if status.get('last_failure') != failure:
            status['last_failure'] = failure
            if not grouped or event == 'PRIMARY_IP_CHANGE':
                await policy_alert(context, config, policy, 'dns_partial', ip=target,
                                   confirmed=confirmed, failed=total-confirmed)
        return 'partial'
    pending = policy.get('pending_primary_change') or {}
    changes = {'dns_retry': None}
    if event in ('PRIMARY_IP_CHANGE', 'FAILBACK') and pending:
        changes['pending_primary_change'] = None
    if not update_policy_runtime(policy, **changes):
        return 'stale'
    status.update(active_ip=target, downtime_start=None, uptime_start=None, critical_alert_sent=False)
    status.pop('last_failure', None)
    if attempted and provider == 'cloudflare':
        try:
            await clear_zone_cache_for_all_users(context.application.persistence, zone_id)
        except Exception:
            logger.warning("Could not invalidate cached records for %s", zone)
    await log_policy_event(config, policy, event, from_ip=previous, to_ip=target, updated_records=changed, total_records=total)
    if grouped and event != 'PRIMARY_IP_CHANGE':
        return 'applied'
    if pending and event in ('PRIMARY_IP_CHANGE', 'FAILBACK'):
        await policy_alert(context, config, policy, 'primary_ip_change_applied_notification',
                           from_ip=pending.get('from_ip') or previous, to_ip=target,
                           updated_count=changed, total_records=total)
    elif event == 'FAILBACK':
        await policy_alert(context, config, policy, 'failback_executed_notification', primary_ip=target)
    elif event == 'FAILOVER':
        await policy_alert(context, config, policy, 'failover_notification_message', from_ip=previous, to_ip=target)
    elif event == 'LB_ROTATION':
        await policy_alert(context, config, policy, 'lb_rotation_notification', from_ip=previous, to_ip=target)
    return 'applied'

def policy_health_status(context, policy):
    states = context.bot_data.setdefault('health_status', {})
    return states.setdefault(policy['policy_id'], {})

def active_addresses(records):
    return {normalized_address(record.get('content')) for record in records.values()}

def primary_pending(policy):
    pending = policy.get('pending_primary_change') or {}
    return pending if pending.get('to_ip') == policy.get('primary_ip') else {}

def overlaps_load_balancer(config, policy):
    targets = policy_targets(policy)
    return any(lb.get('enabled', True) and targets & policy_targets(lb)
               for lb in config.get('load_balancer_policies', []))

def backup_history(entries, ips, now):
    """Time-weighted availability, not a count of UP/DOWN transitions."""
    start = now - timedelta(days=7)
    history = {}
    for event in entries:
        if event.get('event_type') != 'IP_STATUS' or event.get('ip') not in ips:
            continue
        stamp = _safe_parse_timestamp(event.get('timestamp'))
        if stamp and stamp <= now:
            history.setdefault(event['ip'], []).append((max(stamp, start), event.get('status')))
    scores = {}
    for ip, samples in history.items():
        samples.sort(key=lambda pair: pair[0])
        known = up = 0
        for (stamp, label), (end, _) in zip(samples, samples[1:] + [(now, None)]):
            if label in ('UP', 'DOWN'):
                seconds = (end - stamp).total_seconds()
                known += seconds
                if label == 'UP':
                    up += seconds
        if known >= 86400:
            scores[ip] = round(100 * up / known, 2)
    return scores

def choose_backup(policy, primary, backups, health, scores):
    eligible = [ip for ip in backups if ip != primary and health.get(ip) is True
                and (':' in ip) == (':' in primary)]
    if not eligible:
        return None
    if policy.get('rank_backups') and all(ip in scores for ip in eligible):
        return max(eligible, key=scores.get)
    return eligible[0]

async def process_failover(context, policy, health, resolved, dns, hybrid=None, *, scores=None, grouped=False):
    async with dns_lock(policy):
        config, live = current_policy(policy)
        if not live:
            return 'stale'
        status = policy_health_status(context, policy)
        status['last_action'] = None
        status.pop('grace_expired', None)
        status.pop('checked_primary', None)
        primary_ips = resolved.get(policy.get('primary_ip'), [])
        primary = primary_ips[0] if primary_ips else None
        backups = [ip for value in policy.get('backup_ips', []) for ip in resolved.get(value, [])]
        groups = config.get('monitoring_groups', {})
        if not _probe_spec(policy, groups.get(policy.get('primary_monitoring_group'))):
            primary = None
        if backups and not _probe_spec(policy, groups.get(policy.get('backup_monitoring_group'))):
            logger.warning("[FAILOVER] rule=%s invalid backup monitoring group", policy.get('policy_name'))
            backups = []
        pending = primary_pending(policy)
        if overlaps_load_balancer(config, policy):
            if hybrid is None or any(key not in hybrid for key in policy_targets(policy)):
                return 'hybrid'
            active = {hybrid[key] for key in policy_targets(policy)}
            if len(active) != 1 or health.get(next(iter(active))) is not False:
                return 'hybrid'
            primary = next(iter(active))
            pending = {}
        if not primary or health.get(primary) is None:
            logger.info("[FAILOVER] rule=%s primary=%s result=unknown; DNS unchanged",
                        policy.get('policy_name'), primary or policy.get('primary_ip'))
            status.pop('uptime_start', None)
            status.pop('downtime_start', None)
            status['active_ip'] = None
            return 'unknown'
        status['checked_primary'] = primary
        if pending and health[primary] is False and not pending.get('requires_failback'):
            pending = dict(pending, requires_failback=True, primary_down_observed_at=datetime.now().isoformat())
            if not update_policy_runtime(policy, pending_primary_change=pending):
                return 'stale'
        records = await dns.read(policy, primary)
        if not policy_is_current(policy):
            return 'stale'
        if not records:
            status['active_ip'] = None
            logger.warning("[FAILOVER] rule=%s result=dns_unavailable; check selected record names, family and IDs",
                           policy.get('policy_name'))
            return 'dns_unavailable'
        addresses = active_addresses(records)
        active = next(iter(addresses)) if len(addresses) == 1 else None
        status['active_ip'] = active
        previous = active or ', '.join(sorted(str(ip) for ip in addresses))
        retry = policy.get('dns_retry') or {}
        if active in backups and active != primary and health.get(active) is True and health[primary] is False:
            if retry and retry.get('event') == 'FAILOVER' and retry.get('target') == active:
                status['last_action'] = 'FAILOVER'
                return await apply_policy_dns(context, policy, dns, records, active, 'FAILOVER',
                                              retry['previous'], grouped=grouped)
            if retry and not update_policy_runtime(policy, dns_retry=None):
                return 'stale'
            status.update(downtime_start=None, uptime_start=None, critical_alert_sent=False)
            return 'backup'
        if retry:
            target = retry.get('target')
            event = retry.get('event')
            retry_backup = (event == 'FAILOVER' and health[primary] is False and target in backups
                            and target != primary and (':' in target) == (':' in primary))
            retry_primary = (target == primary and health[primary] is True and (
                (event == 'FAILBACK' and policy.get('auto_failback', True)) or
                (event == 'PRIMARY_IP_CHANGE' and pending and not pending.get('requires_failback'))))
            if health.get(target) is True and (retry_backup or retry_primary):
                status['last_action'] = event
                return await apply_policy_dns(context, policy, dns, records, target,
                                              event, retry['previous'], grouped=grouped)
            if retry_backup and not choose_backup(policy, primary, backups, health, scores or {}):
                return 'unknown' if (len(backups) < len(policy.get('backup_ips', []))
                                     or any(health.get(ip) is None for ip in backups)) else 'down'
            if not update_policy_runtime(policy, dns_retry=None):
                return 'stale'
            retry = {}
            status.pop('last_failure', None)
        if health[primary] is True:
            status['downtime_start'] = None
            status['critical_alert_sent'] = False
            if pending and not pending.get('requires_failback'):
                status['last_action'] = 'PRIMARY_IP_CHANGE'
                return await apply_policy_dns(context, policy, dns, records, primary, 'PRIMARY_IP_CHANGE', previous)
            if addresses == {primary}:
                status.pop('uptime_start', None)
                if pending or retry:
                    update_policy_runtime(policy, pending_primary_change=None, dns_retry=None)
                return 'active'
            if not policy.get('auto_failback', True):
                status.pop('uptime_start', None)
                if any(ip in backups and health.get(ip) is False for ip in addresses):
                    replacement = choose_backup(policy, primary, backups, health, scores or {})
                    if replacement:
                        status['last_action'] = 'FAILOVER'
                        return await apply_policy_dns(context, policy, dns, records, replacement,
                                                      'FAILOVER', previous, grouped=grouped)
                    return 'backup_unavailable'
                return 'failback_disabled'
            if pending or addresses.intersection(backups):
                now = datetime.now()
                if not status.get('uptime_start'):
                    status['uptime_start'] = now.isoformat()
                    if not grouped:
                        await policy_alert(context, config, policy, 'failback_alert_notification',
                                           primary_ip=primary, failback_minutes=policy.get('failback_minutes', 5))
                if now - datetime.fromisoformat(status['uptime_start']) < timedelta(minutes=policy.get('failback_minutes', 5)):
                    return 'waiting'
            status['last_action'] = 'FAILBACK'
            return await apply_policy_dns(context, policy, dns, records, primary, 'FAILBACK', previous,
                                          grouped=grouped)

        status.pop('uptime_start', None)
        if addresses == {primary}:
            now = datetime.now()
            if not status.get('downtime_start'):
                status['downtime_start'] = now.isoformat()
                if not grouped:
                    await policy_alert(context, config, policy, 'server_alert_notification', ip=primary)
            if now - datetime.fromisoformat(status['downtime_start']) < timedelta(minutes=policy.get('failover_minutes', 2)):
                logger.info("[FAILOVER] rule=%s result=waiting started=%s delay_minutes=%s",
                            policy.get('policy_name'), status['downtime_start'], policy.get('failover_minutes', 2))
                return 'waiting'
            status['grace_expired'] = True
        backup = choose_backup(policy, primary, backups, health, scores or {})
        logger.info("[FAILOVER] rule=%s primary=%s active=%s candidates=%s chosen=%s",
                    policy.get('policy_name'), primary, previous,
                    [(ip, colored_online_status(health.get(ip)), (scores or {}).get(ip)) for ip in backups],
                    backup or '-')
        if backup:
            status['last_action'] = 'FAILOVER'
            return await apply_policy_dns(context, policy, dns, records, backup, 'FAILOVER', previous, grouped=grouped)
        if len(backups) < len(policy.get('backup_ips', [])) or any(health.get(ip) is None for ip in backups):
            return 'unknown'
        if not status.get('critical_alert_sent'):
            status['critical_alert_sent'] = True
            if not grouped:
                await policy_alert(context, config, policy, 'failover_notification_all_down',
                                   primary_ip=primary, backup_ips=', '.join(backups))
        return 'down'

async def process_load_balancer(context, policy, health, resolved, dns, hybrid, *, incidents=None):
    async with dns_lock(policy):
        config, live = current_policy(policy)
        if not live or not _probe_spec(policy, config.get('monitoring_groups', {}).get(policy.get('monitoring_group'))):
            return
        pool = {}
        for item in policy.get('ips', []):
            if not item.get('enabled', True):
                continue
            for ip in resolved.get(item.get('value'), []):
                pool[ip] = pool.get(ip, 0) + max(1, int(item.get('weight', 1)))
        status = policy_health_status(context, policy)
        if not pool:
            status['active_ip'] = None
            return
        healthy = {ip: weight for ip, weight in pool.items() if health.get(ip) is True}
        records = await dns.read(policy, next(iter(healthy or pool)))
        if not policy_is_current(policy):
            return
        if not records:
            status['active_ip'] = None
            return
        addresses = active_addresses(records)
        active = next(iter(addresses)) if len(addresses) == 1 else None
        status['active_ip'] = active
        if incidents is not None:
            tracked = status.setdefault('lb_outages', {})
            for ip in list(tracked):
                if ip not in pool:
                    tracked.pop(ip)
            if active in pool and health.get(active) is False:
                tracked[active] = True
            for ip in list(tracked):
                if health.get(ip) is True:
                    incidents.append((ip, policy_recipients(config, policy), 'p:' + policy['policy_id'],
                                      policy['policy_name'], 'lb_up', active or '', True))
                    tracked.pop(ip)
                elif ip != active:
                    incidents.append((ip, policy_recipients(config, policy), 'p:' + policy['policy_id'],
                                      policy['policy_name'], 'lb_active' if active else 'dns_unavailable',
                                      active or '', health.get(ip)))
        if not healthy:
            if incidents is not None and active in pool and health.get(active) is False:
                outcome = 'down' if all(health.get(ip) is False for ip in pool) else 'lb_unknown'
                incidents.append((active, policy_recipients(config, policy), 'p:' + policy['policy_id'],
                                  policy['policy_name'], outcome, '', False))
            if all(health.get(ip) is False for ip in pool):
                status['lb_next_rotation_time'] = None
                if active in pool:
                    hybrid.update(dict.fromkeys(policy_targets(policy), active))
            return
        now = datetime.now()
        due = status.get('lb_next_rotation_time')
        retry = (policy.get('dns_retry') or {}).get('target')
        if active in healthy and not retry and due and datetime.fromisoformat(due) > now:
            hybrid.update(dict.fromkeys(policy_targets(policy), active))
            return
        if active in pool and health.get(active) is None:
            return
        if retry in healthy:
            chosen = retry
        elif policy.get('rotation_algorithm') == 'round_robin':
            weights = status.get('wrr_state', {})
            scores = {ip: weights.get(ip, 0) + weight for ip, weight in healthy.items()}
            chosen = max(scores, key=scores.get)
            scores[chosen] -= sum(healthy.values())
            status['wrr_state'] = scores
        else:
            chosen = random.choices(list(healthy), weights=list(healthy.values()), k=1)[0]
        if active != chosen or retry:
            affected = [ip for ip in status.get('lb_outages', {}) if ip in addresses and health.get(ip) is False]
            group_outage = incidents is not None and bool(affected)
            result = await apply_policy_dns(context, policy, dns, records, chosen, 'LB_ROTATION',
                                            active or ', '.join(sorted(addresses)), grouped=group_outage)
            if group_outage and result in ('applied', 'partial'):
                target = chosen
                if result == 'partial':
                    _, verified, total = status['last_failure']
                    target = f'{chosen} · {verified}/{total}'
                for ip in affected:
                    incidents.append((ip, policy_recipients(config, policy), 'p:' + policy['policy_id'],
                                      policy['policy_name'], 'lb_active' if result == 'applied' else 'partial',
                                      target, False))
            if result != 'applied':
                return
        minimum = policy.get('rotation_min_hours', 1.0)
        delay = random.uniform(minimum, policy.get('rotation_max_hours', minimum))
        status['lb_next_rotation_time'] = (now + timedelta(hours=delay)).isoformat()
        hybrid.update(dict.fromkeys(policy_targets(policy), chosen))

_incident_lock = asyncio.Lock()

def incident_rows(config, policy, health, resolved, outcome, status):
    """Report the affected primary, not the current DNS address after a switch."""
    ips = resolved.get(policy.get('primary_ip'), [])
    if not ips or outcome in ('hybrid', 'stale') or status.get('last_action') == 'PRIMARY_IP_CHANGE':
        return []
    ip = status.get('checked_primary') or ips[0]
    target = status.get('active_ip') or ''
    if outcome == 'applied':
        outcome = 'returned' if status.get('last_action') == 'FAILBACK' else 'switched'
        if outcome == 'switched' and health.get(ip) is True:
            outcome = 'failback_disabled'
    if outcome == 'waiting' and health.get(ip) is True:
        outcome = 'recovering'
    if outcome == 'partial':
        target, confirmed, total = status['last_failure']
        target = f'{target} · {confirmed}/{total}'
    value = health.get(ip) if status.get('checked_primary') else None
    if outcome == 'unknown':
        outcome = 'backup_unknown' if value is False else 'primary_unknown'
    if outcome == 'backup':
        outcome = 'switched'
    if outcome == 'active':
        outcome = 'returned'
    if outcome == 'recovering':
        target = f"{target} · {policy.get('failback_minutes', 5)}"
    return [(ip, policy_recipients(config, policy), 'p:' + policy['policy_id'],
             policy['policy_name'], outcome, target, value)]

def incident_body(ip, item, lang, now):
    rows = item['rows']
    states = {row[1] for row in rows.values()}
    if item.get('unknown'):
        phase = 'unknown'
    elif item.get('recovered') is not None:
        phase = 'recovering' if states & {'recovering', 'partial', 'dns_unavailable', 'backup_unavailable'} else 'restored'
    else:
        phase = 'outage'
    elapsed = max(0, int((item.get('recovered') or now) - item['started']))
    duration = f'{elapsed // 3600:02}:{elapsed // 60 % 60:02}:{elapsed % 60:02}'
    domains = [row[2] for key, row in rows.items() if key.startswith('m:') and not is_valid_ip(row[2])]
    domain_only = len(rows) == 1 and bool(domains)
    display = domains[0] if domain_only else ip
    prefix = 'incident_domain_' if domain_only and phase in ('outage', 'restored') else 'incident_'
    header = get_text('messages.' + prefix + phase, lang, ip=escape_html(display), duration=duration)
    lines = []
    length = len(header)
    for key, (name, result, target) in rows.items():
        label = get_text('messages.incident_row_' + result, lang, target=escape_html(target))
        if key.startswith('m:') and not is_valid_ip(target) and target != display:
            label = f'<code>{escape_html(target)}</code> · {label}'
        line = f'• <b>{escape_html(name[:120])}</b> — {label}'
        if length + len(line) > 3700:
            lines.append(get_text('messages.incident_more', lang, count=len(rows) - len(lines)))
            break
        lines.append(line)
        length += len(line) + 1
    return header + '\n' + '\n'.join(lines)

async def publish_incidents(context, rows, *, full=False):
    """Keep a single editable message per IP and recipient, including across restarts."""
    async with _incident_lock:
        config = load_config() or {}
        if not config.get('notifications', {}).get('enabled', True):
            return
        incidents = context.bot_data.setdefault('ip_incidents', {})
        grouped = {}
        for ip, recipients, key, name, outcome, target, value in rows:
            if key.startswith('p:'):
                live = find_policy(config, key[2:])
                if not live or not live.get('enabled', True) or live.get('maintenance_mode'):
                    continue
                recipients = policy_recipients(config, live)
                name = live['policy_name']
            elif key.startswith('m:'):
                monitors = config.get('standalone_monitors', [])
                if not any(m.get('monitor_name') == name and m.get('enabled', True) for m in monitors):
                    continue
                configured = config.get('notifications', {}).get('recipients', {})
                recipients = set(SUPER_ADMIN_IDS) | set(configured.get(
                    '__monitor__' + name, configured.get('__default__', [])))
            for chat in recipients:
                grouped.setdefault((chat, ip), {})[key] = (name, outcome, target, value)
        if full:
            for key, old in list(incidents.items()):
                if key in grouped or len(old['rows']) != 1:
                    continue
                identity, previous = next(iter(old['rows'].items()))
                if not identity.startswith('m:') or is_valid_ip(previous[2]):
                    continue
                for destination, changes in grouped.items():
                    if (destination[0] == key[0] and destination not in incidents
                            and identity in changes and (changes[identity][2] == previous[2]
                                                         or previous[2].isdecimal())):
                        incidents[destination] = incidents.pop(key)
                        break
            for key in list(incidents):
                if key not in grouped:
                    incidents.pop(key, None)
        if not grouped or (not incidents and not any(
                row[3] is False or row[1] in ('partial', 'recovering', 'backup_unavailable')
                for group in grouped.values() for row in group.values())):
            return
        try:
            users = await context.application.persistence.get_user_data()
        except Exception:
            users = {}
        now = time.time()
        for (chat, ip), changes in grouped.items():
            key = (chat, ip)
            item = incidents.get(key)
            values = [row[3] for row in changes.values()]
            if not item and False not in values and not any(
                    row[1] in ('partial', 'recovering', 'backup_unavailable') for row in changes.values()):
                continue
            if not item:
                item = incidents[key] = {'started': now, 'rows': {}}
            if full:
                item['rows'] = {}
            else:
                for identity in list(item['rows']):
                    if identity.startswith('p:'):
                        live = find_policy(config, identity[2:])
                        if not live or chat not in policy_recipients(config, live):
                            item['rows'].pop(identity)
                    elif identity.startswith('m:'):
                        recipients = config.get('notifications', {}).get('recipients', {})
                        if chat not in SUPER_ADMIN_IDS and chat not in recipients.get(
                                '__monitor__' + identity[2:], recipients.get('__default__', [])):
                            item['rows'].pop(identity)
            for identity, row in changes.items():
                item['rows'][identity] = row[:3]
            if not full and any(identity not in changes for identity in item['rows']):
                if False not in values:
                    values.append(False if not item.get('recovered') and not item.get('unknown') else None)
            if False in values:
                item.pop('recovered', None)
            elif all(value is True for value in values):
                item.setdefault('recovered', now)
            else:
                item.pop('recovered', None)
            item['unknown'] = None in values
            lang = users.get(chat, {}).get('language', 'fa')
            signature = (item['rows'].copy(), item.get('recovered'), item['unknown'], lang)
            if signature == item.get('sent'):
                continue
            body = incident_body(ip, item, lang, now)
            try:
                if item.get('message_id'):
                    try:
                        await context.bot.edit_message_text(chat_id=chat, message_id=item['message_id'],
                                                            text=body, parse_mode='HTML')
                    except error.BadRequest as exc:
                        reason = str(exc).lower()
                        if 'not modified' in reason:
                            pass
                        elif 'message to edit not found' in reason or "message can't be edited" in reason:
                            item.pop('message_id', None)
                        else:
                            raise
                if not item.get('message_id'):
                    sent = await context.bot.send_message(chat_id=chat, text=body, parse_mode='HTML')
                    item['message_id'] = sent.message_id
                item['sent'] = signature
                if item.get('recovered') is not None and not item['unknown'] and not any(
                        row[1] in ('recovering', 'partial', 'dns_unavailable', 'backup_unknown', 'backup_unavailable')
                        for row in item['rows'].values()):
                    incidents.pop(key, None)
            except Exception:
                logger.exception("Could not deliver incident update for %s", ip)

async def check_one_policy(context, policy):
    config, current = current_policy(policy)
    if not current:
        return 'stale'
    if overlaps_load_balancer(config, policy):
        return 'hybrid'
    resolved = {}
    checks = await gather_all_ips_to_check(config, resolved, only=policy)
    primary = resolved.get(policy.get('primary_ip'), [])
    if not primary or primary[0] not in checks:
        policy_health_status(context, policy).pop('checked_primary', None)
        return 'unknown'
    cycle = current_health_cycle(config)
    health, _, _ = await perform_health_checks(context, {primary[0]: checks[primary[0]]}, cycle)
    if not policy_is_current(policy):
        return 'stale'
    backups = {}
    if health.get(primary[0]) is False or (health.get(primary[0]) is True and not policy.get('auto_failback', True)
                                           and primary_pending(policy).get('requires_failback')):
        backups = {ip: checks[ip] for value in policy.get('backup_ips', [])
                   for ip in resolved.get(value, []) if ip in checks}
        results, _, _ = await perform_health_checks(context, backups, cycle)
        health.update(results)
    scores = {}
    if policy.get('rank_backups') and any(health.get(ip) is True for ip in backups):
        try:
            scores = await asyncio.to_thread(backup_history, await read_monitoring_log(),
                                             set(backups), datetime.now())
        except Exception:
            logger.exception('Backup history unavailable; using configured order')
    result = await process_failover(context, policy, health, resolved, DNSCycle(), scores=scores, grouped=True)
    if result != 'stale':
        rows = incident_rows(config, policy, health, resolved, result, policy_health_status(context, policy))
        await publish_incidents(context, rows)
        latest = context.bot_data.setdefault('last_health_results', {})
        for ip in [primary[0], *backups]:
            latest.pop(ip, None)
        latest.update(health)
    return result

_applying_primary = set()

async def apply_primary_now_callback(update, context):
    query = update.callback_query
    lang = get_user_lang(context)
    if not is_admin(update):
        await query.answer(get_text('messages.not_a_super_admin', lang), show_alert=True)
        return
    _, identity, revision = query.data.split('|')
    policy = find_policy(load_config(), identity)
    if not policy or primary_pending(policy).get('revision') != revision:
        await query.answer(get_text('messages.primary_stale', lang), show_alert=True)
        return
    if not policy.get('enabled', True) or policy.get('maintenance_mode'):
        await query.answer(get_text('messages.primary_inactive', lang), show_alert=True)
        return
    if (identity, revision) in _applying_primary:
        await query.answer(get_text('messages.manual_check_in_progress', lang))
        return
    _applying_primary.add((identity, revision))
    try:
        await query.answer()
        await query.edit_message_text(get_text('messages.manual_check_in_progress', lang))
        try:
            result = await check_one_policy(context, policy)
        except Exception:
            logger.exception("Immediate primary check failed")
            result = 'dns_unavailable'
    finally:
        _applying_primary.discard((identity, revision))
    key = 'primary_' + result
    if result == 'unknown' and policy_health_status(context, policy).get('checked_primary'):
        key = 'primary_backup_unknown'
    await query.edit_message_text(get_text('messages.' + key, lang, ip=escape_html(policy['primary_ip'])),
                                  parse_mode='HTML', reply_markup=InlineKeyboardMarkup([[
                                      InlineKeyboardButton(get_text('buttons.back_to_policy_details', lang),
                                                           callback_data=f'failover_policy_view|{identity}')]]))

CIDR_MAX_HOSTS = 256
CIDR_MAX_TOTAL_HOSTS = 1024
CIDR_BATCH_SIZE = 16
CIDR_MONITOR_LOCK = asyncio.Lock()

def cidr_scan_settings(config):
    settings = config.get('settings', {})
    if not isinstance(settings, dict):
        settings = {}
    def bounded(key, default, maximum):
        try:
            return max(1, min(maximum, int(settings.get(key, default))))
        except (TypeError, ValueError, OverflowError):
            return default
    return {'batch_size': bounded('cidr_batch_size', CIDR_BATCH_SIZE, 256),
            'concurrency': bounded('cidr_concurrency', 2, 8),
            'round_report': settings.get('cidr_round_report', False) is True}

async def cidr_save_progress(context):
    context.bot_data['check_host_rate_limit'] = check_host.rate_limit_state()
    await context.application.update_persistence()
    await context.application.persistence.flush()

async def cidr_settings_callback(update, context):
    if not is_admin(update):
        return
    await update.callback_query.answer()
    for key in ('state', 'cidr_setting_field', 'monitor_add_step', 'monitor_edit_step',
                'new_monitor_data', 'awaiting_health_check_interval', 'last_health_interval_prompt'):
        context.user_data.pop(key, None)
    lang = get_user_lang(context)
    config = load_config() or {}
    settings = cidr_scan_settings(config)
    text = get_text('messages.cidr_settings', lang, batch=settings['batch_size'],
                    concurrency=settings['concurrency'], interval=format_health_interval(get_health_check_interval_seconds(config), lang),
                    report=get_text('buttons.cidr_report_on' if settings['round_report'] else 'buttons.cidr_report_off', lang))
    buttons = [[InlineKeyboardButton(get_text('buttons.cidr_set_batch', lang), callback_data='cidr_setting|batch_size')],
               [InlineKeyboardButton(get_text('buttons.cidr_set_concurrency', lang), callback_data='cidr_setting|concurrency')],
               [InlineKeyboardButton(get_text('buttons.cidr_toggle_report', lang), callback_data='cidr_setting|round_report')],
               [InlineKeyboardButton(get_text('buttons.cidr_interval', lang), callback_data='health_interval_menu')],
               [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data='monitors_menu')]]
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def cidr_setting_callback(update, context):
    if not is_admin(update):
        return
    query = update.callback_query
    await query.answer()
    field = query.data.split('|')[-1]
    if field not in ('batch_size', 'concurrency', 'round_report'):
        return
    config = load_config()
    if config is None:
        return
    if field == 'round_report':
        if not isinstance(config.get('settings'), dict):
            config['settings'] = {}
        config.setdefault('settings', {})['cidr_round_report'] = not cidr_scan_settings(config)['round_report']
        save_config(config)
        await cidr_settings_callback(update, context)
        return
    context.user_data['state'] = 'awaiting_cidr_setting'
    context.user_data['cidr_setting_field'] = field
    lang = get_user_lang(context)
    await send_or_edit(update, context, get_text('messages.cidr_ask_'+field, lang),
                       InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data='cidr_settings')]]))

async def _handle_state_cidr_setting(update, context):
    if not is_admin(update):
        return
    field = context.user_data.get('cidr_setting_field')
    maximum = {'batch_size': 256, 'concurrency': 8}.get(field)
    if maximum is None:
        context.user_data.pop('state', None)
        return
    lang = get_user_lang(context)
    try:
        value = int(update.message.text.strip())
        if not 1 <= value <= maximum:
            raise ValueError('Outside setting bounds')
    except ValueError:
        await update.message.reply_text(get_text('messages.cidr_ask_'+field, lang), parse_mode='HTML')
        return
    config = load_config()
    if config is None:
        return
    if not isinstance(config.get('settings'), dict):
        config['settings'] = {}
    config.setdefault('settings', {})['cidr_'+field] = value
    save_config(config)
    context.user_data.pop('state', None)
    context.user_data.pop('cidr_setting_field', None)
    await update.message.reply_text(get_text('messages.cidr_setting_saved', lang, value=value),
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.cidr_settings', lang), callback_data='cidr_settings')]]), parse_mode='HTML')

def cidr_monitor_hosts(address):
    """Bound expansion before iterating. Ordinary IP/domain monitors return None."""
    if not isinstance(address, str) or '/' not in address:
        return None
    network = ipaddress.ip_network(address.strip(), strict=False)
    count = network.num_addresses
    if network.version == 4 and network.prefixlen < 31:
        count -= 2
    elif network.version == 6 and network.prefixlen < 127:
        count -= 1
    if count > CIDR_MAX_HOSTS:
        raise ValueError('CIDR exceeds host limit')
    return [str(ip) for ip in network.hosts()]

def cidr_validate_address(address, config, exclude_index=None):
    hosts = cidr_monitor_hosts(address)
    if hosts is None:
        return address.strip()
    total = len(hosts)
    for index, monitor in enumerate(config.get('standalone_monitors', [])):
        if index == exclude_index:
            continue
        other_hosts = cidr_monitor_hosts(monitor.get('ip'))
        total += len(other_hosts or [])
    if total > CIDR_MAX_TOTAL_HOSTS:
        raise ValueError('Total CIDR host limit exceeded')
    return str(ipaddress.ip_network(address.strip(), strict=False))

def cidr_monitor_key(monitor, group):
    signature = [monitor.get('cidr_id', monitor.get('monitor_name')), monitor.get('ip'),
                 monitor.get('check_port'), monitor.get('monitoring_group'),
                 sorted(set(group.get('nodes') or [])), group.get('threshold')]
    return hashlib.sha256(json.dumps(signature, sort_keys=True).encode()).hexdigest()

def cidr_monitor_specs(config, enabled_only=True):
    specs = []
    total = 0
    for index, monitor in enumerate(config.get('standalone_monitors', [])):
        if enabled_only and not monitor.get('enabled', True):
            continue
        try:
            hosts = cidr_monitor_hosts(monitor.get('ip'))
            if hosts is None:
                continue
            group = config.get('monitoring_groups', {}).get(monitor.get('monitoring_group'), {})
            nodes = sorted(set(group.get('nodes') or []))
            threshold = int(group.get('threshold', 0))
            port = int(monitor.get('check_port', 0))
            if not nodes or not 1 <= threshold <= len(nodes) or not 1 <= port <= 65535:
                raise ValueError('Invalid CIDR monitoring group/port')
            if total + len(hosts) > CIDR_MAX_TOTAL_HOSTS:
                raise ValueError('Total CIDR host limit exceeded')
            total += len(hosts)
            specs.append({'index': index, 'monitor': monitor, 'hosts': hosts, 'nodes': nodes,
                          'threshold': threshold, 'port': port, 'key': cidr_monitor_key(monitor, group)})
        except (ValueError, TypeError):
            logger.warning('Skipping invalid CIDR monitor: %s', monitor.get('monitor_name'))
    return specs

async def cidr_check_host(spec, ip, cycle=None):
    if cycle is None:
        cycle = current_health_cycle(load_config() or {})
    rules = [(tuple(spec['nodes']), spec['threshold'])]
    result = await cycle.check(ip, {spec['port']: rules})
    if result is None and check_host.rate_limit_remaining():
        raise check_host.CheckHostRateLimited()
    return result

async def cidr_send_summary(context, recipients, message_key, down_ips, **summary):
    """Include unreachable addresses, splitting large lists into short messages."""
    pages = max(1, math.ceil(len(down_ips) / 16))
    for page in range(pages):
        await send_notification(context, recipients, message_key,
            ips='\n'.join(down_ips[page*16:(page+1)*16]) or '—',
            report_page=f' ({page+1}/{pages})' if pages > 1 else '', **summary)


async def cidr_monitor_job(context: ContextTypes.DEFAULT_TYPE):
    """Independent, bounded rotating scan; does not add ranges to DNS/failover checks."""
    if CIDR_MONITOR_LOCK.locked():
        return
    async with CIDR_MONITOR_LOCK:
        config = load_config()
        if config is None:
            return
        if check_host.rate_limit_remaining():
            await cidr_save_progress(context)
            return
        cycle = current_health_cycle(config)
        scan_settings = cidr_scan_settings(config)
        states = context.bot_data.setdefault('cidr_monitor_status', {})
        all_specs = cidr_monitor_specs(config, enabled_only=False)
        valid_keys = {spec['key'] for spec in all_specs}
        for key in list(states):
            if key not in valid_keys:
                states.pop(key, None)
        specs = [spec for spec in all_specs if spec['monitor'].get('enabled', True)]
        queue = [(spec, ip) for spec in specs for ip in spec['hosts']]
        if not queue:
            return
        cursor = int(context.bot_data.get('cidr_scan_cursor', 0)) % len(queue)
        batch = [queue[(cursor + offset) % len(queue)] for offset in range(min(scan_settings['batch_size'], len(queue)))]
        started = 0
        interval = get_health_check_interval_seconds(config)
        deadline = time.monotonic() + max(20, min(1800, interval-5))
        start_spacing = max(1.0, min(5.0, interval/max(1, len(batch))*0.5))
        next_start = time.monotonic()
        start_lock = asyncio.Lock()
        deferred = []
        observations = []
        batch_ips = {ip for _, ip in batch}
        shared = await gather_all_ips_to_check(config, only={'backup_ips': list(batch_ips)})
        plans = {ip: shared.get(ip, {}).get('ports', {}) for ip in batch_ips}
        for spec in specs:
            for ip in batch_ips.intersection(spec['hosts']):
                rules = plans[ip].setdefault(spec['port'], [])
                rule = (tuple(spec['nodes']), spec['threshold'])
                if rule not in rules:
                    rules.append(rule)

        async def worker():
            nonlocal started, next_start
            while True:
                async with start_lock:
                    if started >= len(batch) or check_host.rate_limit_remaining():
                        return
                    delay = max(0.0, next_start-time.monotonic())
                    if time.monotonic()+delay >= deadline:
                        return
                    if delay:
                        await asyncio.sleep(delay)
                    if check_host.rate_limit_remaining():
                        return
                    offset = started
                    spec, ip = batch[offset]
                    started += 1
                    next_start = time.monotonic()+start_spacing
                try:
                    online = await asyncio.wait_for(cycle.check(ip, plans[ip]),
                                                    timeout=min(120, max(0.1, deadline-time.monotonic())))
                    if online is None and check_host.rate_limit_remaining():
                        raise check_host.CheckHostRateLimited()
                except check_host.CheckHostRateLimited:
                    deferred.append(offset)
                    return
                except Exception:
                    online = None
                observations.append((spec, ip, online))

        await asyncio.gather(*(worker() for _ in range(min(scan_settings['concurrency'], len(batch)))))
        advance = min(deferred) if deferred else started
        context.bot_data['cidr_scan_cursor'] = (cursor + advance) % len(queue)
        latest_config = load_config()
        if latest_config is None:
            return
        current = {spec['key']: spec for spec in cidr_monitor_specs(latest_config)}
        changes = {}
        stamp = datetime.now(timezone.utc).isoformat()
        for spec, ip, online in observations:
            if spec['key'] not in current:
                continue
            state = states.setdefault(spec['key'], {'hosts': {}, 'initial_report_sent': False})
            previous = state['hosts'].get(ip)
            sample = {'online': online if online is not None else (previous or {}).get('online'),
                      'checked_at': stamp, 'unknown': online is None}
            state['hosts'][ip] = sample
            if online is not None and previous is not None and previous.get('online') is not None and previous['online'] != online:
                changes.setdefault(spec['key'], []).append((ip, online))
        recipients_map = latest_config.get('notifications', {}).get('recipients', {})
        notifications_enabled = latest_config.get('notifications', {}).get('enabled', True)
        try:
            for key, spec in current.items():
                state = states.get(key)
                if not state:
                    continue
                monitor = spec['monitor']
                recipients = set(SUPER_ADMIN_IDS)
                recipients.update(recipients_map.get(f"__monitor__{monitor.get('monitor_name')}",
                                                     recipients_map.get('__default__', [])))
                common = {'monitor_name': str(monitor.get('monitor_name', ''))[:100],
                          'cidr': monitor.get('ip'), 'port': spec['port']}
                if notifications_enabled:
                    for online in (False, True):
                        ips = [ip for ip, status in changes.get(key, []) if status is online]
                        for start in range(0, len(ips), 16):
                            await send_notification(context, recipients,
                                'messages.cidr_up_alert' if online else 'messages.cidr_down_alert',
                                ips='\n'.join(ips[start:start+16]), **common)
                    if scan_settings['round_report']:
                        samples = [(ip, online) for observed_spec, ip, online in observations if observed_spec['key'] == key]
                        if samples:
                            down_ips = sorted((ip for ip, online in samples if online is False), key=ipaddress.ip_address)
                            await cidr_send_summary(context, recipients, 'messages.cidr_round_report', down_ips,
                                checked=len(samples), up=sum(online is True for ip, online in samples),
                                down=len(down_ips), unknown=sum(online is None for ip, online in samples), **common)
                if not state['initial_report_sent'] and all(
                    state['hosts'].get(ip, {}).get('online') is not None and not state['hosts'].get(ip, {}).get('unknown', True)
                    for ip in spec['hosts']
                ):
                    if notifications_enabled:
                        up = sum(state['hosts'][ip]['online'] for ip in spec['hosts'])
                        down_ips = [ip for ip in spec['hosts'] if state['hosts'][ip]['online'] is False]
                        await cidr_send_summary(context, recipients, 'messages.cidr_baseline_alert', down_ips,
                                                up=up, down=len(down_ips), **common)
                    state['initial_report_sent'] = True
        finally:
            await cidr_save_progress(context)

async def cidr_status_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, monitor_index=None):
    if not is_admin(update):
        return
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    try:
        if monitor_index is None:
            parts = query.data.split('|')
            index, page = int(parts[1]), max(0, int(parts[2]))
        else:
            index, page = monitor_index, 0
        config = load_config() or {}
        monitor = config['standalone_monitors'][index]
        spec = next((spec for spec in cidr_monitor_specs(config, enabled_only=False) if spec['index'] == index), None)
        if not spec:
            raise ValueError('Invalid CIDR monitor')
        samples = context.bot_data.get('cidr_monitor_status', {}).get(spec['key'], {}).get('hosts', {})
        up = sum(sample.get('online') is True and not sample.get('unknown') for sample in samples.values())
        down = sum(sample.get('online') is False and not sample.get('unknown') for sample in samples.values())
        pages = max(1, math.ceil(len(spec['hosts'])/20))
        page = min(page, pages-1)
        text = get_text('messages.cidr_status_header', lang,
                        monitor_name=escape_html(monitor.get('monitor_name', '')[:100]),
                        cidr=escape_html(monitor.get('ip')), port=spec['port'],
                        group=escape_html(str(monitor.get('monitoring_group', ''))[:100]),
                        total=len(spec['hosts']), up=up, down=down, unknown=len(spec['hosts'])-up-down,
                        page=page+1, pages=pages)
        settings = cidr_scan_settings(config)
        text += get_text('messages.cidr_status_settings', lang, batch=settings['batch_size'],
                         concurrency=settings['concurrency'], interval=format_health_interval(get_health_check_interval_seconds(config), lang))
        remaining = check_host.rate_limit_remaining()
        if remaining:
            text += get_text('messages.cidr_paused', lang, seconds=math.ceil(remaining))
        for ip in spec['hosts'][page*20:(page+1)*20]:
            sample = samples.get(ip, {})
            icon = '⚪️' if sample.get('online') is None or sample.get('unknown') else ('🟢' if sample['online'] else '🔴')
            checked = sample.get('checked_at', '')[:19].replace('T', ' ') or '—'
            text += f"\n{icon} <code>{ip}</code> | {checked} UTC"
        buttons = []
        nav = []
        if page:
            nav.append(InlineKeyboardButton('⬅️', callback_data=f'cidr_status|{index}|{page-1}'))
        if page+1 < pages:
            nav.append(InlineKeyboardButton('➡️', callback_data=f'cidr_status|{index}|{page+1}'))
        if nav:
            buttons.append(nav)
        buttons.append([InlineKeyboardButton(get_text('buttons.refresh', lang), callback_data=f'cidr_status|{index}|{page}')])
        buttons.append([InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data='monitors_menu')])
        await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))
    except (KeyError, IndexError, ValueError):
        await send_or_edit(update, context, get_text('messages.cidr_invalid', lang))

def _probe_spec(policy, group):
    if not isinstance(group, dict) or policy.get('check_type', 'tcp') != 'tcp':
        return None
    try:
        port = int(policy.get('check_port'))
        nodes = tuple(dict.fromkeys(group.get('nodes') or []))
        threshold = int(group.get('threshold', 1))
    except (ValueError, TypeError, OverflowError):
        return None
    if not (1 <= port <= 65535 and 1 <= threshold <= len(nodes)
            and all(isinstance(n, str) and n for n in nodes)):
        return None
    return port, nodes, threshold

async def gather_all_ips_to_check(config: dict, resolved=None, only=None) -> dict:
    """One IP, ordered distinct ports, one request per port with the union of its nodes."""
    if resolved is None:
        resolved = {}
    groups = config.get('monitoring_groups', {})
    targets = []
    for policy in config.get('failover_policies', []):
        if not policy.get('enabled', True) or policy.get('maintenance_mode'):
            continue
        targets.append((policy.get('primary_ip'), policy, 'primary_monitoring_group'))
        targets.extend((ip, policy, 'backup_monitoring_group') for ip in policy.get('backup_ips', []))
    for policy in config.get('load_balancer_policies', []):
        if policy.get('enabled', True) and not policy.get('maintenance_mode'):
            targets.extend((item.get('value'), policy, 'monitoring_group')
                           for item in policy.get('ips', []) if item.get('enabled', True))
    for monitor in config.get('standalone_monitors', []):
        if monitor.get('enabled', True) and '/' not in str(monitor.get('ip', '')):
            targets.append((monitor.get('ip'), monitor, 'monitoring_group'))
    hosts = list(dict.fromkeys(value for value, _, _ in targets if isinstance(value, str) and value))
    if only is not None:
        selected = {only.get('primary_ip'), *only.get('backup_ips', [])}
        hosts = [host for host in hosts if host in selected or is_valid_ip(host)]
    hosts = [host for host in hosts if host not in resolved]
    results = await asyncio.gather(*(resolve_dns_to_ips(host) for host in hosts), return_exceptions=True)
    resolved.update({host: ips if isinstance(ips, list) else [] for host, ips in zip(hosts, results)})
    checks = {}
    for value, policy, group_field in targets:
        spec = _probe_spec(policy, groups.get(policy.get(group_field)))
        if spec is None:
            continue
        port, nodes, threshold = spec
        for ip in resolved.get(value, []):
            check = checks.setdefault(ip, {'ip': ip, 'ports': {}})
            rules = check['ports'].setdefault(port, [])
            if (nodes, threshold) not in rules:
                rules.append((nodes, threshold))
    for spec in cidr_monitor_specs(config):
        for ip in checks.keys() & set(spec['hosts']):
            rules = checks[ip]['ports'].setdefault(spec['port'], [])
            rule = (tuple(spec['nodes']), spec['threshold'])
            if rule not in rules:
                rules.append(rule)
    return checks

class IPHealthCycle:
    """Share in-flight probes and their results between all entry points in this cycle."""
    def __init__(self, interval):
        self.started = time.monotonic()
        self.interval = interval
        self.tasks = {}
        self.plans = {}
        self.attempted = {}
        self.healthy = set()

    async def check(self, ip, ports, sources=None):
        if sources is not None:
            sources[ip] = 'cycle-cache'
        if ip in self.healthy:
            return True
        plan = self.plans.setdefault(ip, {})
        for port, rules in ports.items():
            selected = plan.setdefault(port, [])
            selected.extend(rule for rule in rules if rule not in selected)
        task = self.tasks.get(ip)
        if task is not None and not task.done():
            if sources is not None:
                sources[ip] = 'shared-in-flight'
        else:
            if sources is not None and any(port not in self.attempted.get(ip, {}) for port in plan):
                sources[ip] = 'rate-limited' if check_host.rate_limit_remaining() else 'fresh'
            task = asyncio.create_task(self._run(ip))
            self.tasks[ip] = task
        return await asyncio.shield(task)

    async def _run(self, ip):
        attempts = self.attempted.setdefault(ip, {})
        while True:
            pending = next((p for p in self.plans[ip] if p not in attempts), None)
            if pending is None or check_host.rate_limit_remaining():
                break
            rules = list(self.plans[ip][pending])
            nodes = list(dict.fromkeys(node for group, _ in rules for node in group))
            try:
                raw = await check_host.perform_check(ip, pending, nodes, allow_fallback=False, thresholds=rules)
            except Exception:
                logger.exception("Check-Host failed for %s:%s", ip, pending)
                raw = None
            attempts[pending] = raw
            if any(check_host.node_verdict(raw, group, threshold) is True
                   for group, threshold in self.plans[ip][pending]):
                self.healthy.add(ip)
                return True
        verdicts = [check_host.node_verdict(attempts.get(port), group, threshold)
                    for port, rules in self.plans[ip].items() for group, threshold in rules]
        if True in verdicts:
            self.healthy.add(ip)
            return True
        return False if verdicts and all(v is False for v in verdicts) else None

_health_cycle = None

def current_health_cycle(config, scheduled=False):
    global _health_cycle
    if scheduled or _health_cycle is None or time.monotonic() - _health_cycle.started >= _health_cycle.interval:
        old = _health_cycle
        _health_cycle = IPHealthCycle(get_health_check_interval_seconds(config))
        if old:
            for ip, task in old.tasks.items():
                if not task.done():
                    _health_cycle.tasks[ip] = task
                    _health_cycle.plans[ip] = old.plans[ip]
                    _health_cycle.attempted[ip] = old.attempted.setdefault(ip, {})
    return _health_cycle

async def perform_health_checks(context, unique_checks, cycle=None):
    if cycle is None:
        cycle = current_health_cycle(load_config() or {})
    try:
        timeout = max(10, int(os.getenv('ADVANCED_CHECK_TIMEOUT_SECONDS', '120')))
    except ValueError:
        timeout = 120
    sources = {}
    tasks = [asyncio.wait_for(cycle.check(ip, check['ports'], sources), timeout)
             for ip, check in unique_checks.items()]
    logger.info("Dispatching %d health checks concurrently", len(tasks))
    results = await asyncio.gather(*tasks, return_exceptions=True)
    health = {ip: value for ip, value in zip(unique_checks, results) if type(value) is bool}
    unknown = set(unique_checks) - health.keys()
    for ip in unique_checks:
        if ip in unknown and check_host.rate_limit_remaining():
            sources[ip] = 'rate-limited'
        logger.info("[IP STATUS] %s %s source=%s", ip, colored_online_status(health.get(ip)),
                    sources.get(ip, 'unavailable'))
    return health, bool(unknown), unknown

async def health_check_job(context: ContextTypes.DEFAULT_TYPE, *, scheduled=True):
    async with health_check_lock:
        job_started_at = time.monotonic()
        load_translations()
        try:
            logger.info("--- [HEALTH CHECK] Job Started ---")
            config = load_config()
            if config is None:
                logger.error("--- [HEALTH CHECK] HALTED: Config file is corrupted."); return

            gather_started_at = time.monotonic()
            resolved = {}
            cycle = current_health_cycle(config, scheduled=scheduled)
            unique_checks = await gather_all_ips_to_check(config, resolved)
            logger.info(f"[HEALTH TIMER] gather_all_ips_to_check finished in {time.monotonic() - gather_started_at:.1f}s. Unique checks: {len(unique_checks)}")
            if not unique_checks:
                logger.info("No valid checks configured")

            checks_started_at = time.monotonic()
            health_results, service_failure_detected_in_job, unknown_health_ips = await perform_health_checks(context, unique_checks, cycle)
            logger.info(f"[HEALTH TIMER] health check stage finished in {time.monotonic() - checks_started_at:.1f}s.")

            now_iso = datetime.now().isoformat()

            if scheduled and service_failure_detected_in_job and not health_results:
                new_failure_count = context.bot_data.get('check_host_failure_count', 0) + 1
                context.bot_data['check_host_failure_count'] = new_failure_count
                logger.warning("All IP checks inconclusive for %d consecutive runs", new_failure_count)
                if new_failure_count == 3 and config.get('notifications', {}).get('enabled', True):
                    await send_notification(context, SUPER_ADMIN_IDS, 'messages.check_host_api_down_alert', add_settings_button=True)
            elif scheduled and context.bot_data.get('check_host_failure_count', 0) > 0:
                context.bot_data['check_host_failure_count'] = 0
            if unknown_health_ips:
                logger.warning("[HEALTH CHECK] Inconclusive IPs: %s", sorted(unknown_health_ips))

            context.bot_data['last_health_results'] = health_results
            context.bot_data['last_health_check_time'] = datetime.now()
            rank_ips = {ip for p in config.get('failover_policies', []) if p.get('enabled', True)
                        and not p.get('maintenance_mode') and p.get('rank_backups')
                        for value in p.get('backup_ips', []) for ip in resolved.get(value, [])}
            scores = {}
            incident_updates = []
            try:
                observations = {ip: health_results.get(ip) for ip in unique_checks}
                history = await monitoring_log_transaction(config, health=observations, timestamp=now_iso,
                                                           rank_ips=rank_ips)
                if rank_ips:
                    scores = history
            except Exception:
                logger.exception("Could not save monitoring history; continuing policy checks")
            context.bot_data['backup_scores'] = scores
            context.bot_data['backup_score_time'] = now_iso
            dns = DNSCycle()
            lb_active_ips_map = {}
            recipients_map = config.setdefault("notifications", {}).setdefault("recipients", {})
            recipients_map.setdefault("__default__", [])

            for policy in config.get('load_balancer_policies', []):
                if not policy.get('enabled', True) or policy.get('maintenance_mode'):
                    continue
                try:
                    await process_load_balancer(context, policy, health_results, resolved, dns, lb_active_ips_map,
                                                incidents=incident_updates)
                except Exception:
                    logger.exception("Load balancer failed: %s", policy.get('policy_name'))

            for policy in config.get('failover_policies', []):
                if not policy.get('enabled', True) or policy.get('maintenance_mode'):
                    continue
                try:
                    result = await process_failover(context, policy, health_results, resolved, dns,
                                                    lb_active_ips_map, scores=scores, grouped=True)
                    state = policy_health_status(context, policy)
                    logger.info("[FAILOVER] rule=%s result=%s active=%s", policy.get('policy_name'),
                                result, state.get('active_ip') or '-')
                    incident_updates.extend(incident_rows(config, policy, health_results, resolved, result, state))
                except Exception:
                    logger.exception("Failover failed: %s", policy.get('policy_name'))

            logger.info("--- [HEALTH CHECK] Stage 3: Processing Standalone Monitors ---")

            if 'monitor_status' not in context.bot_data:
                context.bot_data['monitor_status'] = {}

            standalone_monitors = config.get("standalone_monitors", [])
            recipients_map = config.setdefault("notifications", {}).setdefault("recipients", {})
            recipients_map.setdefault("__default__", [])

            live_config = load_config() or {}
            for monitor in standalone_monitors:
                if monitor not in live_config.get('standalone_monitors', []):
                    continue
                if not monitor.get('enabled', True): continue
                if '/' in str(monitor.get('ip', '')): continue

                monitor_name = monitor.get("monitor_name")
                input_addr = monitor.get("ip")
                port = monitor.get("check_port")

                if not all([monitor_name, input_addr, port]):
                    continue

                ips = resolved.get(input_addr, [])
                is_currently_online = (True if any(health_results.get(ip) is True for ip in ips)
                                       else None if not ips or any(ip not in health_results for ip in ips) else False)

                recipients = set(SUPER_ADMIN_IDS) | set(recipients_map.get(
                    f"__monitor__{monitor_name}", recipients_map['__default__']))
                outcome = 'monitor_up' if is_currently_online is True else (
                    'monitor_down' if is_currently_online is False else 'unknown')
                group_key = ips[0] if len(ips) == 1 else input_addr
                incident_updates.append((group_key, recipients, 'm:' + monitor_name, monitor_name,
                                         outcome, input_addr, is_currently_online))
                if is_currently_online is not None:
                    context.bot_data['monitor_status'][monitor_name] = is_currently_online
            await publish_incidents(context, incident_updates, full=True)

        except Exception as e:
            logger.error(f"!!! [HEALTH CHECK] An unhandled exception in health_check_job !!!", exc_info=True)

        finally:
            logger.info("--- [HEALTH CHECK] Finalizing job and saving logs. ---")
            try:
                await cidr_save_progress(context)
            except Exception as e:
                logger.error(f"Failed to flush persistence at the end of health check job: {e}")
            logger.info(f"[HEALTH TIMER] total health_check_job time: {time.monotonic() - job_started_at:.1f}s.")
            logger.info("--- [HEALTH CHECK] Job Finished ---")

async def manual_health_check_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Performs an on-demand health check for a specific policy or monitor."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    await query.edit_message_text(get_text('messages.manual_check_in_progress', lang))

    try:
        _, item_type, item_index_str = query.data.split('|')
        config = load_config()
        item_index = int(item_index_str) if item_type == 'monitor' else policy_position(config, item_type, item_index_str)
        items_to_check = []
        policy_name = "N/A"
        policy = {}

        if item_type == 'monitor':
            policy = config['standalone_monitors'][item_index]
            if '/' in str(policy.get('ip', '')):
                await cidr_status_callback(update, context, monitor_index=item_index)
                return
            policy_name = policy.get("monitor_name", "N/A")
            ip = policy.get('ip')
            if ip:
                items_to_check.append({'value': ip, 'type': 'ip', 'group': policy.get('monitoring_group')})
        else:
            policy_list_key = "load_balancer_policies" if item_type == 'lb' else "failover_policies"
            policy = config[policy_list_key][item_index]
            policy_name = policy.get("policy_name", "N/A")

            if item_type == 'failover':
                primary_ip = policy.get('primary_ip')
                if primary_ip:
                    items_to_check.append({'value': primary_ip, 'type': 'ip', 'group': policy.get('primary_monitoring_group')})
                for backup_ip in policy.get('backup_ips', []):
                    items_to_check.append({'value': backup_ip, 'type': 'ip', 'group': policy.get('backup_monitoring_group')})

            elif item_type == 'lb':
                for item in policy.get('ips', []):
                    if not item.get("enabled", True):
                        continue
                    items_to_check.append({
                        'value': item.get('value'),
                        'type': item.get('type', 'ip'),
                        'group': policy.get('monitoring_group')
                    })

        final_ips_to_check = []
        resolved = {}
        for item in items_to_check:
            value = item['value']
            if value not in resolved:
                resolved[value] = await resolve_dns_to_ips(value)
            for ip in resolved[value]:
                final_ips_to_check.append({'ip': ip, 'group': item['group']})

        if not final_ips_to_check:
            await query.edit_message_text(get_text('messages.manual_check_no_ips', lang))
            return

        checks = await gather_all_ips_to_check(config, resolved)
        requested = {}
        for item in items_to_check:
            for ip in resolved[item['value']]:
                if ip in checks:
                    requested[ip] = checks[ip]
                else:
                    spec = _probe_spec(policy, config.get('monitoring_groups', {}).get(item['group']))
                    if spec:
                        port, nodes, threshold = spec
                        requested[ip] = {'ip': ip, 'ports': {port: [(nodes, threshold)]}}
        health, _, _ = await perform_health_checks(context, requested, current_health_cycle(config))
        results = []
        for ip in dict.fromkeys(item['ip'] for item in final_ips_to_check):
            value = health.get(ip)
            key = 'online' if value is True else 'offline' if value is False else 'unknown'
            status_text = get_text('messages.manual_check_status_' + key, lang)
            results.append(get_text('messages.manual_check_result_item', lang, ip=escape_html(ip), status=status_text))

        result_text = get_text('messages.manual_check_results_header', lang, policy_name=escape_html(policy_name)) + "\n".join(results)

        buttons = []
        if item_type == 'monitor':
            back_to_source_callback = "monitors_menu"
            back_to_source_text_key = 'buttons.back_to_list'
        else:
            back_to_source_callback = f"{item_type}_policy_view|{item_index_str}"
            back_to_source_text_key = 'buttons.back_to_policy_details'

        buttons.append([InlineKeyboardButton(get_text(back_to_source_text_key, lang), callback_data=back_to_source_callback)])
        buttons.append([InlineKeyboardButton(get_text('buttons.back_to_status_list', lang), callback_data="status_refresh")])

        await query.edit_message_text(result_text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

    except (IndexError, KeyError, ValueError) as e:
        logger.error(f"A session/key error in manual_health_check_callback: {e}", exc_info=True)
        await query.edit_message_text(get_text('messages.session_expired_error', lang))
    except Exception as e:
        logger.error(f"Error in manual_health_check_callback: {e}", exc_info=True)
        await query.edit_message_text(get_text('messages.manual_check_error', lang))

def report_uptime(log, start, end):
    """Weight status by elapsed time, not by the number of transition events."""
    events = {}
    for item in log:
        if item.get('event_type') != 'IP_STATUS' or not item.get('ip'):
            continue
        stamp = _safe_parse_timestamp(item.get('timestamp'))
        if stamp and stamp <= end:
            events.setdefault(item['ip'], []).append((max(stamp, start), item.get('status')))
    stats = {}
    for ip, history in events.items():
        history.sort(key=lambda row: row[0])
        known = up = 0
        for (stamp, status), (until, _) in zip(history, history[1:] + [(end, None)]):
            if status in ('UP', 'DOWN'):
                seconds = (until - stamp).total_seconds()
                known += seconds
                if status == 'UP':
                    up += seconds
        if known:
            stats[ip] = f'{100 * up / known:.2f}'
    return stats

async def send_daily_report_job(context: ContextTypes.DEFAULT_TYPE):
    """Generates and sends the daily monitoring report to all admins."""
    logger.info("--- [JOB] Generating and sending daily report... ---")

    log = await monitoring_log_transaction(load_config() or {}, cleanup=True)
    now = datetime.now()
    cutoff_date = now - timedelta(hours=24)
    recent_events = [e for e in log if datetime.fromisoformat(e['timestamp']) >= cutoff_date]

    failover_events = [e for e in recent_events if e['event_type'] == 'FAILOVER']
    failback_events = [e for e in recent_events if e['event_type'] == 'FAILBACK']
    lb_rotations = [e for e in recent_events if e['event_type'] == 'LB_ROTATION']

    lb_duration_stats = {}
    if lb_rotations:
        rotations_by_policy = {}
        for event in lb_rotations:
            policy_name = event.get('policy_name')
            if not policy_name: continue
            if policy_name not in rotations_by_policy:
                rotations_by_policy[policy_name] = []
            rotations_by_policy[policy_name].append(event)

        for policy_name, events in rotations_by_policy.items():
            if not events: continue
            events.sort(key=lambda e: e['timestamp'])

            ip_durations_seconds = {}

            involved_ips = set()
            for event in events:
                involved_ips.add(event.get('from_ip'))
                involved_ips.add(event.get('to_ip'))

            for ip in involved_ips:
                if not ip: continue
                total_active_time = timedelta()

                for i, event in enumerate(events):
                    if event.get('to_ip') == ip:
                        start_time = datetime.fromisoformat(event['timestamp'])
                        end_time = now
                        if i + 1 < len(events):
                            end_time = datetime.fromisoformat(events[i+1]['timestamp'])

                        start_time = max(start_time, cutoff_date)
                        end_time = min(end_time, now)

                        if end_time > start_time:
                            total_active_time += (end_time - start_time)

                initial_events = [e for e in log if e.get('policy_name') == policy_name and e.get('event_type') == 'LB_ROTATION' and datetime.fromisoformat(e['timestamp']) < cutoff_date]
                if initial_events:
                    active_ip_at_start = initial_events[-1].get('to_ip')
                    if active_ip_at_start == ip:
                        first_event_time_in_window = events[0]['timestamp']
                        duration = datetime.fromisoformat(first_event_time_in_window) - cutoff_date
                        if duration.total_seconds() > 0:
                            total_active_time += duration

                if total_active_time.total_seconds() > 0:
                    ip_durations_seconds[ip] = total_active_time.total_seconds()

            total_duration_seconds = sum(ip_durations_seconds.values())
            if total_duration_seconds > 0:
                lb_duration_stats[policy_name] = {
                    ip: {
                        "hours": seconds / 3600,
                        "percent": (seconds / total_duration_seconds) * 100
                    } for ip, seconds in ip_durations_seconds.items()
                }

    uptime_stats = report_uptime(log, cutoff_date, now)
    config = load_config()
    if not config or not config.get('notifications', {}).get('enabled', True):
        return
    all_admin_ids = set(config.get('notifications', {}).get('recipients', {}).get('__default__', [])) | SUPER_ADMIN_IDS
    user_data = await context.application.persistence.get_user_data()

    for chat_id in all_admin_ids:
        lang = user_data.get(chat_id, {}).get('language', 'fa')
        message_parts = [get_text('messages.daily_report_header', lang)]

        if not failover_events and not lb_rotations and not failback_events:
            message_parts.append(get_text('messages.daily_report_no_events', lang))
        else:
            message_parts.append(get_text('messages.daily_report_summary', lang, failovers=len(failover_events), failbacks=len(failback_events), rotations=len(lb_rotations)))
            if failover_events:
                message_parts.append(get_text('messages.daily_report_failover_header', lang))
                for event in failover_events:
                    safe_event = {k: escape_html(str(v)) for k, v in event.items()}
                    message_parts.append(get_text('messages.daily_report_failover_entry', lang, **safe_event))

        if lb_duration_stats:
            message_parts.append(get_text('messages.report_lb_duration_header', lang))
            for policy_name, stats in sorted(lb_duration_stats.items()):
                message_parts.append(get_text('messages.report_lb_duration_entry', lang, policy_name=escape_html(policy_name)))
                for ip, data in sorted(stats.items(), key=lambda item: item[1]['percent'], reverse=True):
                    message_parts.append(get_text('messages.report_lb_duration_ip_entry', lang, ip=ip, hours=data['hours'], percent=data['percent']))

        if uptime_stats:
            message_parts.append(get_text('messages.report_uptime_header', lang))
            for ip, uptime_percent in sorted(uptime_stats.items()):
                message_parts.append(get_text('messages.report_uptime_entry', lang, ip=ip, uptime_percent=uptime_percent))

        full_message = "\n".join(message_parts)
        try:
            await context.bot.send_message(chat_id=chat_id, text=full_message, parse_mode="HTML")
        except Exception as e:
            logger.error(f"Failed to send daily report to {chat_id}: {e}")

def clear_state(context: ContextTypes.DEFAULT_TYPE, preserve=None):
    if preserve is None: preserve = []
    if 'language' not in preserve: preserve.append('language')
    preserved_data = {key: context.user_data[key] for key in preserve if key in context.user_data}
    context.user_data.clear()
    context.user_data.update(preserved_data)

async def display_records_for_selection(update: Update, context: ContextTypes.DEFAULT_TYPE, page: int = 0):
    """Displays a paginated list of records for policy selection."""
    query = update.callback_query
    lang = get_user_lang(context)

    selection_purpose = context.user_data.get('record_selection_purpose', 'policy_records')

    if selection_purpose == 'pool_items':
        prompt_key = 'prompts.select_records_for_lb_pool'
        confirm_callback = "confirm_pool_selection"
    elif selection_purpose == 'primary_ip':
        prompt_key = 'prompts.select_primary_ip_method'
        confirm_callback = "policy_confirm_records"
    else:
        prompt_key = 'prompts.select_records_for_policy'
        confirm_callback = "policy_confirm_records"

    is_editing = context.user_data.get('is_editing_policy_records', False)
    policy_type = context.user_data.get('editing_policy_type') if is_editing else context.user_data.get('add_policy_type')

    try:
        if is_editing:
            policy_index = context.user_data['edit_policy_index']
            config = load_config()
            policy_list_key = 'load_balancer_policies' if context.user_data.get('editing_policy_type') == 'lb' else 'failover_policies'
            policy = config[policy_list_key][policy_index]
            if policy.get('policy_id') != context.user_data.get('edit_policy_id'):
                raise KeyError('policy_id')
            account_nickname, zone_name = policy['account_nickname'], policy['zone_name']
            provider = get_policy_provider(policy)
        else:
            account_nickname = context.user_data['new_policy_data']['account_nickname']
            zone_name = context.user_data['new_policy_data']['zone_name']
            provider = context.user_data['new_policy_data'].get('provider', 'cloudflare')
    except (KeyError, IndexError, TypeError):
        logger.error("Failed to retrieve policy data in display_records_for_selection context.", exc_info=True)
        if query: await query.edit_message_text(get_text('messages.session_expired_error', lang))
        return

    selection_key = (provider, account_nickname, zone_name, selection_purpose)
    if 'policy_all_records' not in context.user_data or context.user_data.get('selection_key') != selection_key:
        if query: await query.edit_message_text(get_text('messages.fetching_records', lang))
        token = get_account_token(provider, account_nickname)
        if not token:
            if query: await query.edit_message_text(get_text('messages.error_no_token', lang)); return

        zone_identifier = zone_name
        if provider == 'cloudflare':
            zones = await get_all_zones(token)
            zone_identifier = next((z['id'] for z in zones if z['name'] == zone_name), None)
            if not zone_identifier:
                if query: await query.edit_message_text(get_text('messages.error_no_zone_id', lang)); return

        all_records_raw = await get_provider_dns_records(provider, token, zone_identifier)

        if selection_purpose in ['pool_items', 'primary_ip', 'backup_ips']:
            record_types = ['A', 'AAAA', 'CNAME']
        else:
            record_types = ['A', 'AAAA']
        context.user_data['policy_all_records'] = [r for r in all_records_raw if str(r.get('type', '')).upper() in record_types]
        context.user_data['current_selection_zone'] = zone_name
        context.user_data['selection_key'] = selection_key

    all_records = context.user_data.get('policy_all_records', [])
    selected_records = context.user_data.get('policy_selected_records', [])

    if not all_records:
        await query.edit_message_text(get_text('errors.no_selectable_records', lang, zone_name=zone_name))
        return

    start_index = page * RECORDS_PER_PAGE
    end_index = start_index + RECORDS_PER_PAGE
    records_on_page = all_records[start_index:end_index]

    buttons = []
    for record in records_on_page:
        short_name = get_short_name(record['name'], zone_name)
        check_icon = "✅" if short_name in selected_records else "▫️"
        button_text = f"{check_icon} {record.get('type', '')} {short_name} ({record.get('content', '')})"
        buttons.append([InlineKeyboardButton(button_text, callback_data=f"policy_select_record|{short_name}|{page}")])

    pagination_buttons = []
    if page > 0:
        pagination_buttons.append(InlineKeyboardButton(get_text('buttons.previous', lang), callback_data=f"policy_records_page|{page - 1}"))
    if end_index < len(all_records):
        pagination_buttons.append(InlineKeyboardButton(get_text('buttons.next', lang), callback_data=f"policy_records_page|{page + 1}"))
    if pagination_buttons: buttons.append(pagination_buttons)

    buttons.append([InlineKeyboardButton(get_text('buttons.confirm_selection', lang, count=len(selected_records)), callback_data=confirm_callback)])

    try:
        if query:
            await query.edit_message_text(get_text(prompt_key, lang), reply_markup=InlineKeyboardMarkup(buttons))
    except error.BadRequest as e:
        if "Message is not modified" not in str(e):
            logger.error("A BadRequest error occurred in display_records_for_selection", exc_info=True)

NODES_PER_PAGE = 12

async def display_countries_for_selection(update: Update, context: ContextTypes.DEFAULT_TYPE, page: int = 0):
    query = update.callback_query
    lang = get_user_lang(context)

    now = datetime.now()
    nodes_last_updated = context.bot_data.get('nodes_last_updated')
    should_refresh_nodes = 'all_nodes' not in context.bot_data or \
                           not nodes_last_updated or \
                           (now - nodes_last_updated) > timedelta(hours=24)

    if should_refresh_nodes:
        await send_or_edit(update, context, get_text('messages.fetching_locations_message', lang))
        nodes_data = await check_host.get_nodes()
        if not nodes_data:
            await send_or_edit(update, context, get_text('messages.fetching_locations_error', lang))
            return

        countries = {}
        for node_id, info in nodes_data.items():
            country_code = info.get('location', 'UN').lower()
            country_name = info.get('country', 'Unknown')
            if country_code not in countries:
                countries[country_code] = {'name': country_name, 'nodes': []}
            countries[country_code]['nodes'].append(node_id)

        context.bot_data['all_nodes'] = nodes_data
        context.bot_data['countries'] = dict(sorted(countries.items(), key=lambda item: item[1]['name']))
        context.bot_data['nodes_last_updated'] = now
        logger.info(f"Successfully fetched and cached {len(nodes_data)} nodes.")

    countries = context.bot_data.get('countries', {})
    country_codes = list(countries.keys())

    buttons = []

    selected_nodes = context.user_data.get('policy_selected_nodes', [])
    header_text = f"<b>Selected Nodes:</b>\n"
    if selected_nodes:
        selected_cities = []
        for node_id in sorted(selected_nodes)[:10]:
            node_info = context.bot_data.get('all_nodes', {}).get(node_id, {})
            city = escape_html(node_info.get('city', 'Unknown'))
            country = escape_html(node_info.get('country', 'Unknown'))
            selected_cities.append(f"<code>{city} ({country})</code>")
        header_text += ", ".join(selected_cities)
        if len(selected_nodes) > 10:
            header_text += f" ...and {len(selected_nodes) - 10} more."
    else:
        header_text += "<i>None</i>"

    message_text = f"{header_text}\n\n" + get_text('messages.select_country_message', lang)

    action_buttons = [
        InlineKeyboardButton(get_text('buttons.select_all_nodes', lang), callback_data="policy_nodes_select_all_global"),
        InlineKeyboardButton(get_text('buttons.clear_all_nodes', lang), callback_data="policy_nodes_clear_all_global")
    ]
    buttons.append(action_buttons)
    buttons.append([InlineKeyboardButton(get_text('buttons.force_update_nodes', lang), callback_data="policy_force_update_nodes")])

    start_index = page * NODES_PER_PAGE
    end_index = start_index + NODES_PER_PAGE
    page_countries = country_codes[start_index:end_index]

    row = []
    for code in page_countries:
        country_info = countries[code]
        flag = get_flag_emoji(code)
        country_name = f"{flag} {country_info['name']}"
        row.append(InlineKeyboardButton(country_name, callback_data=f"policy_select_country|{code}|0"))
        if len(row) == 2: buttons.append(row); row = []
    if row: buttons.append(row)

    pagination_buttons = []
    if page > 0:
        pagination_buttons.append(InlineKeyboardButton(get_text('buttons.back_button', lang), callback_data=f"policy_country_page|{page - 1}"))
    if end_index < len(country_codes):
        pagination_buttons.append(InlineKeyboardButton(get_text('buttons.next_button', lang), callback_data=f"policy_country_page|{page + 1}"))
    if pagination_buttons: buttons.append(pagination_buttons)

    buttons.append([InlineKeyboardButton(get_text('buttons.confirm_selection_button', lang, count=len(selected_nodes)), callback_data="policy_confirm_nodes")])

    policy_type = context.user_data.get('editing_policy_type')

    if policy_type == 'group':
        back_button_callback = "groups_menu"
        back_button_text = get_text('buttons.back_to_list', lang)
    else:
        policy_index = context.user_data.get('edit_policy_id')
        if policy_index is None:
            await send_or_edit(update, context, get_text('messages.session_expired_error', lang))
            return
        back_button_callback = f"lb_policy_edit|{policy_index}" if policy_type == 'lb' else f"failover_policy_edit|{policy_index}"
        back_button_text = get_text('buttons.back_to_edit_menu_button', lang)

    buttons.append([InlineKeyboardButton(back_button_text, callback_data=back_button_callback)])

    await send_or_edit(update, context, message_text, InlineKeyboardMarkup(buttons))

NODES_PER_PAGE = 12

async def display_nodes_for_selection(update: Update, context: ContextTypes.DEFAULT_TYPE, country_code: str, page: int = 0):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    countries = context.bot_data.get('countries', {})
    country_info = countries.get(country_code)
    if not country_info:
        await send_or_edit(update, context, get_text('messages.internal_error', lang)); return

    all_node_ids_in_country = sorted(country_info['nodes'])
    selected_nodes = context.user_data.get('policy_selected_nodes', [])

    start_index = page * NODES_PER_PAGE
    end_index = start_index + NODES_PER_PAGE
    page_nodes = all_node_ids_in_country[start_index:end_index]

    buttons = []
    for node_id in page_nodes:
        check_icon = "✅" if node_id in selected_nodes else "▫️"
        city = context.bot_data['all_nodes'][node_id].get('city', 'Unknown')
        button_text = f"{check_icon} {city}"
        buttons.append([InlineKeyboardButton(button_text, callback_data=f"policy_toggle_node|{country_code}|{page}|{node_id}")])

    pagination_buttons = []
    if page > 0:
        pagination_buttons.append(InlineKeyboardButton(get_text('buttons.back_button', lang), callback_data=f"policy_nodes_page|{country_code}|{page - 1}"))
    if end_index < len(all_node_ids_in_country):
        pagination_buttons.append(InlineKeyboardButton(get_text('buttons.next_button', lang), callback_data=f"policy_nodes_page|{country_code}|{page + 1}"))
    if pagination_buttons:
        buttons.append(pagination_buttons)

    buttons.append([InlineKeyboardButton(get_text('buttons.confirm_selection_button', lang, count=len(selected_nodes)), callback_data="policy_confirm_nodes")])
    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_countries_button', lang), callback_data="policy_country_page|0")])

    header_text = f"<b>Selected Nodes:</b>\n"
    if selected_nodes:
        selected_cities = []
        for node_id in sorted(selected_nodes)[:10]:
            node_info = context.bot_data.get('all_nodes', {}).get(node_id, {})
            city = escape_html(node_info.get('city', 'Unknown'))
            country = escape_html(node_info.get('country', 'Unknown'))
            selected_cities.append(f"<code>{city} ({country})</code>")
        header_text += ", ".join(selected_cities)
        if len(selected_nodes) > 10:
            header_text += f" ...and {len(selected_nodes) - 10} more."
    else:
        header_text += "<i>None</i>"

    message_text = f"{header_text}\n\n" + get_text('messages.select_nodes_message', lang, country_name=f"<b>{escape_html(country_info['name'])}</b>")

    await send_or_edit(update, context, message_text, InlineKeyboardMarkup(buttons))

async def display_account_list(update: Update, context: ContextTypes.DEFAULT_TYPE, force_new_message: bool = False):
    lang = get_user_lang(context)
    buttons = get_dns_accounts_for_buttons("select_account")
    if not buttons:
        text = "No DNS provider accounts configured. Please set CF_ACCOUNTS and/or ARVAN_ACCOUNTS in .env."
    else:
        text = get_text('messages.choose_account', lang)
    reply_markup = InlineKeyboardMarkup(buttons) if buttons else None

    query = update.callback_query

    if query and not force_new_message:
        try:
            await query.edit_message_text(text, reply_markup=reply_markup)
        except Exception as e:
            logger.error(f"Error editing message in display_account_list: {e}")
            await context.bot.send_message(chat_id=update.effective_chat.id, text=text, reply_markup=reply_markup)
    else:
        chat_id = update.effective_chat.id
        await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)

async def display_zones_list(update: Update, context: ContextTypes.DEFAULT_TYPE, page: int = 0):
    query = update.callback_query
    lang = get_user_lang(context)
    provider = get_current_provider(context)
    token = get_current_token(context)

    if not token:
        await display_account_list(update, context)
        return

    cache_key = f"all_zones_cache_{provider}_{context.user_data.get('selected_account_nickname', '')}"
    if cache_key not in context.user_data:
        await send_or_edit(update, context, get_text('messages.fetching_zones', lang, default="Fetching zones/domains..."))
        zones = await get_provider_zones(provider, token)
        logger.info(f"Fetched {len(zones) if zones else 0} zones/domains for {get_provider_label(provider)} account '{context.user_data.get('selected_account_nickname')}'.")
        if not zones:
            msg = get_text('messages.no_zones_found', lang, default="No zones/domains found for this account.")
            buttons = [[InlineKeyboardButton(get_text('buttons.back_to_accounts', lang), callback_data="back_to_accounts")]]
            await send_or_edit(update, context, msg, reply_markup=InlineKeyboardMarkup(buttons))
            return
        context.user_data[cache_key] = zones

    all_zones = context.user_data[cache_key]
    context.user_data['all_zones_cache'] = all_zones
    context.user_data['all_zones'] = {z['id']: z for z in all_zones}

    config = load_config()
    aliases = config.get('zone_aliases', {})

    sorted_zones = sorted(all_zones, key=lambda z: aliases.get(z['id'], z['name']))

    start_index = page * ZONES_PER_PAGE
    end_index = start_index + ZONES_PER_PAGE
    zones_on_page = sorted_zones[start_index:end_index]

    buttons = []
    for zone in zones_on_page:
        zone_id = zone['id']
        zone_name = zone['name']
        alias = aliases.get(zone_id)
        button_text = alias if alias else zone_name
        buttons.append([
            InlineKeyboardButton(button_text, callback_data=f"select_zone|{zone_id}"),
            InlineKeyboardButton(get_text('buttons.set_zone_alias', lang), callback_data=f"set_alias_start|{zone_id}")
        ])

    pagination_buttons = []
    if page > 0:
        pagination_buttons.append(InlineKeyboardButton(get_text('buttons.previous', lang), callback_data=f"zones_page|{page - 1}"))
    if end_index < len(sorted_zones):
        pagination_buttons.append(InlineKeyboardButton(get_text('buttons.next', lang), callback_data=f"zones_page|{page + 1}"))

    if pagination_buttons:
        buttons.append(pagination_buttons)

    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_accounts', lang), callback_data="back_to_accounts")])

    text = get_text('messages.choose_zone', lang)
    await send_or_edit(update, context, text, reply_markup=InlineKeyboardMarkup(buttons))

async def display_records_list(update: Update, context: ContextTypes.DEFAULT_TYPE, page=0):
    lang = get_user_lang(context)
    token = get_current_token(context)
    provider = get_current_provider(context)
    zone_id, zone_name = context.user_data.get('selected_zone_id'), context.user_data.get('selected_zone_name')
    if not token or not zone_id:
        await list_records_command(update, context); return

    context.user_data['current_page'] = page
    records_cache = context.user_data.get('records_list_cache', {})
    records = records_cache.get('data', [])
    cache_time = records_cache.get('timestamp')

    if not records or not cache_time or (datetime.now() - cache_time) > timedelta(minutes=5):
        await send_or_edit(update, context, get_text('messages.fetching_records', lang))
        records = await get_provider_dns_records(provider, token, zone_id)
        context.user_data['records_list_cache'] = {'data': records, 'timestamp': datetime.now()}
    context.user_data['all_records'] = records

    config = load_config()
    record_aliases = config.get('record_aliases', {}).get(zone_id, {})

    monitored_records_failover = set()
    for policy in config.get('failover_policies', []):
        if policy.get('zone_name') == zone_name:
            for record_name in policy.get('record_names', []):
                monitored_records_failover.add(record_name)

    monitored_records_lb = set()
    for policy in config.get('load_balancer_policies', []):
        if policy.get('zone_name') == zone_name:
            for record_name in policy.get('record_names', []):
                monitored_records_lb.add(record_name)

    search_query, search_ip_query = context.user_data.get('search_query'), context.user_data.get('search_ip_query')

    if search_query:
        q = search_query.lower().strip()
        records_in_view = [r for r in context.user_data.get('all_records', []) if q in str(r.get('name', '')).lower()]
        context.user_data['records_in_view'] = records_in_view
        context.user_data.pop('pending_global_search', None)
    elif search_ip_query:
        ip_q = search_ip_query.strip()
        records_in_view = [r for r in context.user_data.get('all_records', []) if str(r.get('content', '')).strip() == ip_q]
        context.user_data['records_in_view'] = records_in_view
        context.user_data.pop('pending_global_search', None)
    else:
        records_in_view = context.user_data.get('records_in_view', context.user_data.get('all_records', []))

    header_text = f"<i>{escape_html(context.user_data.get('selected_account_nickname', 'N/A'))}</i> / <code>{escape_html(zone_name or '')}</code>"
    message_text = get_text('messages.all_records_list', lang)
    if search_query: message_text = get_text('messages.search_results', lang, query=escape_html(search_query))
    elif search_ip_query: message_text = get_text('messages.search_results_ip', lang, query=f"<code>{escape_html(search_ip_query)}</code>")

    buttons = []
    if not records_in_view:
        buttons.extend([
            [InlineKeyboardButton(get_text('buttons.add_record', lang), callback_data="add")],
            [InlineKeyboardButton(get_text('buttons.back_to_zones', lang), callback_data="back_to_zones")]
        ])
        msg_text = get_text('messages.no_records_found_search' if (search_query or search_ip_query) else 'messages.no_records_found', lang)
        await send_or_edit(update, context, f"{header_text}\n\n{msg_text}", InlineKeyboardMarkup(buttons))
        return

    context.user_data["records"] = {r['id']: r for r in context.user_data.get('all_records', [])}
    records_on_page = records_in_view[page * RECORDS_PER_PAGE:(page + 1) * RECORDS_PER_PAGE]
    is_bulk_mode, selected_records = context.user_data.get('is_bulk_mode', False), context.user_data.get('selected_records', [])

    if is_bulk_mode:
        all_ids_in_view = {r['id'] for r in records_in_view}
        select_all_text = get_text('buttons.deselect_all' if all_ids_in_view and all_ids_in_view.issubset(set(selected_records)) else 'buttons.select_all', lang)
        buttons.append([InlineKeyboardButton(select_all_text, callback_data=f"bulk_select_all|{page}")])

    for r in records_on_page:
        short_name = get_short_name(r['name'], zone_name)

        status_icons = []
        if short_name in monitored_records_failover:
            status_icons.append("🛡️")
        if short_name in monitored_records_lb:
            status_icons.append("🚦")

        icons_str = "".join(status_icons)

        proxy_icon = "☁️" if r.get('proxied') else "⬜️"
        check_icon = "✅" if is_bulk_mode and r['id'] in selected_records else "▫️"

        alias_key = f"{r['type']}:{r['name']}"
        alias = record_aliases.get(alias_key)
        alias_display = f" ({escape_html(alias)})" if alias else ""

        button_text = f"{icons_str} {check_icon if is_bulk_mode else proxy_icon} {r['type']} {short_name}{alias_display}"
        callback_data = f"bulk_select|{r['id']}|{page}" if is_bulk_mode else f"select|{r['id']}"
        buttons.append([InlineKeyboardButton(button_text, callback_data=callback_data)])

    pagination_buttons = []
    if page > 0: pagination_buttons.append(InlineKeyboardButton(get_text('buttons.previous', lang), callback_data=f"list_page|{page - 1}"))
    if (page + 1) * RECORDS_PER_PAGE < len(records_in_view): pagination_buttons.append(InlineKeyboardButton(get_text('buttons.next', lang), callback_data=f"list_page|{page + 1}"))
    if pagination_buttons: buttons.append(pagination_buttons)

    if is_bulk_mode:
        count = len(selected_records)
        buttons.append([
            InlineKeyboardButton(get_text('buttons.change_ip_selected', lang, count=count), callback_data="bulk_change_ip_start"),
            InlineKeyboardButton(get_text('buttons.delete_selected', lang, count=count), callback_data="bulk_delete_confirm")
        ])
        buttons.append([InlineKeyboardButton(get_text('buttons.cancel', lang), callback_data="bulk_cancel")])
    else:
        buttons.append([
            InlineKeyboardButton(get_text('buttons.add_record', lang), callback_data="add"),
            InlineKeyboardButton(get_text('buttons.search', lang), callback_data="search_menu"),
            InlineKeyboardButton(get_text('buttons.bulk_actions', lang), callback_data="bulk_start")
        ])
        buttons.append([
            InlineKeyboardButton(get_text('buttons.refresh', lang), callback_data="refresh_list"),
            InlineKeyboardButton(get_text('buttons.settings', lang), callback_data="go_to_settings")
        ])

    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_zones', lang), callback_data="back_to_zones")])
    await send_or_edit(update, context, f"{header_text}\n\n{message_text}", InlineKeyboardMarkup(buttons))

async def lb_force_rotate_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Forces an immediate rotation for a Load Balancer policy."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        config = load_config()
        policy_index = policy_position(config, 'lb', query.data.split('|')[1])
        policy = config['load_balancer_policies'][policy_index]
        policy_name = policy.get('policy_name')

        if policy_name and 'health_status' in context.bot_data and policy['policy_id'] in context.bot_data['health_status']:
            context.bot_data['health_status'][policy['policy_id']].pop('lb_next_rotation_time', None)
            logger.info(f"User forced a rotation for policy '{policy_name}'. Next rotation time cleared.")

            await query.answer(get_text('messages.rotation_triggered', lang, default="Rotation triggered. Please wait a moment for the next health check cycle to apply it."), show_alert=True)
        else:
            await query.answer("Bot state for this policy not found. It will rotate on the next cycle.", show_alert=True)

    except (IndexError, KeyError, ValueError):
        await query.edit_message_text(get_text('messages.session_expired_error', lang))

async def add_policy_failover_manual_primary_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles manual input for the primary IP in a new Failover policy."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    context.user_data['add_policy_step'] = 'primary_ip'
    await query.edit_message_text(get_text('prompts.enter_primary_ip', lang))

async def add_policy_failover_from_list_primary_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts record selection for the primary IP in a new Failover policy."""
    query = update.callback_query
    await query.answer()

    context.user_data['record_selection_purpose'] = 'primary_ip'
    context.user_data['policy_selected_records'] = []

    await display_records_for_selection(update, context, page=0)

async def add_policy_failover_select_records_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts record selection for the main records of a new Failover policy."""
    query = update.callback_query
    await query.answer()

    context.user_data['record_selection_purpose'] = 'policy_records'
    context.user_data['policy_selected_records'] = []

    context.user_data['is_editing_policy_records'] = False
    await display_records_for_selection(update, context, page=0)

async def confirm_pool_selection_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Confirms the selection of records for the LB POOL and proceeds to the next step."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    selected_short_names = context.user_data.get('policy_selected_records', [])
    if not selected_short_names:
        await query.answer(get_text('errors.select_at_least_one_record', lang), show_alert=True)
        return

    new_items = []
    zone_name = context.user_data.get('new_policy_data', {}).get('zone_name')
    if not zone_name:
        await query.edit_message_text(get_text('messages.session_expired_error', lang))
        return

    for short_name in selected_short_names:
        full_name = zone_name if short_name == '@' else f"{short_name}.{zone_name}"
        new_items.append({
            "type": "hostname",
            "value": full_name,
            "weight": 1,
            "enabled": True
        })

    context.user_data['new_policy_data']['ips'] = new_items

    context.user_data.pop('record_selection_purpose', None)
    context.user_data.pop('policy_selected_records', None)
    context.user_data.pop('policy_all_records', None)
    context.user_data.pop('current_selection_zone', None)

    context.user_data['add_policy_step'] = 'rotation_interval_hours'
    await send_or_edit(update, context, get_text('prompts.enter_lb_interval', lang))

async def add_policy_lb_select_records_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts the record selection for a new LB policy after port has been entered."""
    query = update.callback_query
    await query.answer()

    context.user_data['is_selecting_for_pool'] = False
    context.user_data['policy_selected_records'] = []

    context.user_data['is_editing_policy_records'] = False
    await display_records_for_selection(update, context, page=0)

async def add_policy_lb_from_list_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts the record selection process for the POOL of a new LB policy."""
    query = update.callback_query
    await query.answer()

    context.user_data['record_selection_purpose'] = 'pool_items'
    context.user_data['lb_pool_selected_records'] = []

    await display_records_for_selection(update, context, page=0)

async def add_policy_lb_manual_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles the 'Type Manually' button during the add policy flow."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    context.user_data['add_policy_step'] = 'ips'
    text = get_text('prompts.enter_new_lb_items', lang)
    buttons = [[InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="settings_lb_policies")]]

    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

async def wizard_lb_add_manual_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles the 'Type Manually' button during the wizard."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    context.user_data['wizard_step'] = 'ask_lb_ips'
    text = get_text('prompts.enter_new_lb_items', lang)
    buttons = [[InlineKeyboardButton(get_text('buttons.wizard_cancel', lang), callback_data="wizard_cancel")]]

    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

async def clone_policy_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts the process of cloning a policy."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        _, policy_type, policy_index_str = query.data.split('|')

        context.user_data['clone_info'] = {
            'type': policy_type,
            'index': policy_index_str
        }

        context.user_data['state'] = 'awaiting_clone_name'

        text = get_text('prompts.enter_clone_name', lang)

        back_callback = f"{policy_type}_policy_view|{policy_index_str}"
        buttons = [[InlineKeyboardButton(get_text('buttons.cancel', lang), callback_data=back_callback)]]

        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons))
        context.user_data['clone_start_message_id'] = query.message.message_id

    except (IndexError, ValueError):
        await query.edit_message_text(get_text('messages.session_expired_error', lang))

async def toggle_maintenance_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Toggles the maintenance mode for a specific policy."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        _, policy_type, policy_index_str = query.data.split('|')
        config = load_config()
        policy_index = policy_position(config, policy_type, policy_index_str)
        policy_list_key = "load_balancer_policies" if policy_type == 'lb' else "failover_policies"

        policy = config[policy_list_key][policy_index]
        policy_name = policy.get('policy_name', 'N/A')

        current_status = policy.get('maintenance_mode', False)
        new_status = not current_status
        policy['maintenance_mode'] = new_status

        save_config(config)

        reset_policy_health_status(context, policy['policy_id'])

        if new_status:
            await query.answer(get_text('messages.maintenance_mode_enabled', lang, policy_name=policy_name), show_alert=True)
        else:
            await query.answer(get_text('messages.maintenance_mode_disabled', lang, policy_name=policy_name), show_alert=True)

        if policy_type == 'lb':
            await lb_policy_view_callback(update, context)
        else:
            await failover_policy_view_callback(update, context)

    except (IndexError, KeyError, ValueError):
        await query.edit_message_text(get_text('messages.session_expired_error', lang))

async def send_test_alert_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update): return
    await update.message.reply_text("Sending a test alert to default recipients...")
    await send_notification(context, 'messages.welcome', add_settings_button=True)

async def get_chat_id_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Replies with the current chat's ID."""
    chat_id = update.effective_chat.id
    chat_type = update.effective_chat.type

    message = (
        f"ℹ️ The ID for this chat is:\n\n"
        f"👉 <code>{chat_id}</code> 👈\n\n"
        f"Chat Type: {chat_type}"
    )

    if chat_type in ["group", "supergroup"]:
        message += "\n\nSince this is a group, you can add this negative ID to any notification group to receive alerts here."

    await update.message.reply_text(message, parse_mode="HTML")

async def set_notification_group_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Displays a list of available notification groups for the user to assign to a
    specific item (monitor, failover policy, or lb policy).
    """
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        _, item_type, item_index_str = query.data.split('|')
        item_index = int(item_index_str)

        context.user_data['set_notification_group_context'] = {'type': item_type, 'index': item_index}
    except (ValueError, IndexError):
        await query.edit_message_text(get_text('messages.internal_error', lang))
        return

    config = load_config()
    groups = config.get("notification_groups", {})

    buttons = [[InlineKeyboardButton(name, callback_data=f"set_notification_group_execute|{name}")] for name in sorted(groups.keys())]

    buttons.append([InlineKeyboardButton("🔕 None (Use Default)", callback_data="set_notification_group_execute|__NONE__")])

    if item_type == 'monitor':
        back_cb = f"monitor_edit|{item_index}"
    elif item_type == 'failover':
        back_cb = f"failover_policy_edit|{item_index}"
    else:
        back_cb = f"lb_policy_edit|{item_index}"

    buttons.append([InlineKeyboardButton(get_text('buttons.cancel', lang), callback_data=back_cb)])

    await query.edit_message_text(
        get_text('messages.select_notification_group_prompt', lang),
        reply_markup=InlineKeyboardMarkup(buttons)
    )

async def set_notification_group_execute_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Saves the selected notification group to the corresponding item's configuration
    and returns the user to the item's edit menu.
    """
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        group_name = query.data.split('|', 1)[1]

        ctx = context.user_data.pop('set_notification_group_context')
        item_type, item_index = ctx['type'], ctx['index']
    except (IndexError, KeyError):
        await query.edit_message_text(get_text('messages.session_expired_error', lang))
        return

    config = load_config()

    list_key_map = {
        'monitor': 'standalone_monitors',
        'failover': 'failover_policies',
        'lb': 'load_balancer_policies'
    }
    list_key = list_key_map.get(item_type)

    if not list_key:
        await query.edit_message_text(get_text('messages.internal_error', lang))
        return

    try:
        if group_name == '__NONE__':
            if 'notification_group' in config[list_key][item_index]:
                del config[list_key][item_index]['notification_group']
            await query.answer(get_text('messages.notification_group_cleared', lang), show_alert=True)
        else:
            config[list_key][item_index]['notification_group'] = group_name
            await query.answer(get_text('messages.notification_group_set_success', lang, group_name=escape_html(group_name)), show_alert=True)

        save_config(config)
    except (IndexError, KeyError):
        await query.edit_message_text(get_text('messages.error_generic_request', lang))
        return

    if item_type == 'monitor':
        await monitor_edit_menu_callback(update, context)
    elif item_type == 'failover':
        await failover_policy_edit_callback(update, context)
    else:
        await lb_policy_edit_callback(update, context)

async def monitor_purge_old_ip_logs_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Removes all IP_STATUS events for a specific IP from the monitoring log."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        ip_to_purge = query.data.split('|', 1)[1]
    except IndexError:
        await query.edit_message_text(get_text('messages.internal_error', lang))
        return

    try:
        old_hosts = set(cidr_monitor_hosts(ip_to_purge) or [ip_to_purge])
    except ValueError:
        old_hosts = {ip_to_purge}
    if await monitoring_log_transaction(load_config() or {}, purge=old_hosts):
        await query.answer(get_text('messages.monitor_logs_purged', lang, old_ip=escape_html(ip_to_purge)), show_alert=True)
    else:
        await query.answer(get_text('messages.monitor_no_old_logs', lang), show_alert=True)

    monitor_index = context.user_data.get('edit_monitor_index')
    if monitor_index is not None:
        await monitor_edit_menu_callback(update, context)
    else:
        await monitors_menu_callback(update, context)

async def policy_add_step_ask_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays the list of monitoring groups for the user to choose when adding a new policy."""
    lang = get_user_lang(context)
    config = load_config()
    groups = config.get("monitoring_groups", {})

    if not groups:
        await send_or_edit(update, context, get_text('messages.no_groups_for_selection', lang))
        for key in ['add_policy_step', 'new_policy_data', 'add_policy_type']:
            context.user_data.pop(key, None)
        return

    buttons = [[InlineKeyboardButton(name, callback_data=f"policy_add_select_group|{name}")] for name in sorted(groups.keys())]
    buttons.append([InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="back_to_settings_main")])

    text = get_text('messages.policy_add_ask_group', lang)
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def policy_add_select_group_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Saves the selected group and creates the new policy."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        group_name = query.data.split('|', 1)[1]
        policy_data = context.user_data['new_policy_data']
        policy_type = context.user_data['add_policy_type']
    except (IndexError, KeyError):
        await query.edit_message_text(get_text('messages.session_expired_error', lang))
        return

    config = load_config()

    if group_name not in config.get('monitoring_groups', {}):
        await query.edit_message_text(get_text('messages.session_expired_error', lang))
        return
    if policy_type == 'failover':
        policy_data['primary_monitoring_group'] = group_name
        policy_data['backup_monitoring_group'] = group_name
        policy_data.setdefault('auto_failback', True)
        policy_data.setdefault('failback_minutes', 5.0)
        config.setdefault('failover_policies', []).append(policy_data)

    else:
        policy_data['monitoring_group'] = group_name
        config.setdefault('load_balancer_policies', []).append(policy_data)

    save_config(config)

    for key in ['add_policy_step', 'new_policy_data', 'add_policy_type', 'last_callback_query']:
        context.user_data.pop(key, None)

    await query.edit_message_text(get_text('messages.policy_added_successfully', lang, name=escape_html(policy_data['policy_name'])), parse_mode="HTML")
    await asyncio.sleep(2)

    if policy_type == 'failover':
        await settings_failover_policies_callback(update, context)
    else:
        await settings_lb_policies_callback(update, context)

async def policy_change_group_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts the process of changing the monitoring group for any policy type."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    parts = query.data.split('|')
    monitoring_type = parts[1]
    if len(parts) != 3 or parts[2] != context.user_data.get('edit_policy_id'):
        await query.edit_message_text(get_text('messages.session_expired_error', lang))
        return
    context.user_data['monitoring_type'] = monitoring_type

    config = load_config()
    groups = config.get("monitoring_groups", {})

    if not groups:
        await query.answer(get_text('messages.no_groups_for_selection', lang), show_alert=True)
        return

    policy_type = context.user_data.get('editing_policy_type')
    policy_index = context.user_data.get('edit_policy_id')
    back_button_cb = f"{policy_type}_policy_edit|{policy_index}"

    buttons = [[InlineKeyboardButton(name, callback_data=f"policy_change_group_execute|{name}")] for name in sorted(groups.keys())]
    buttons.append([InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=back_button_cb)])

    text = get_text('messages.select_monitoring_group_prompt', lang, monitoring_type=monitoring_type)
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

async def policy_change_group_execute_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Saves the new monitoring group for the policy and removes old fields."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        new_group_name = query.data.split('|', 1)[1]
        policy_type = context.user_data['editing_policy_type']
        policy_index = context.user_data['edit_policy_index']
        monitoring_type = context.user_data['monitoring_type']

        config = load_config()

        if new_group_name not in config.get('monitoring_groups', {}):
            raise KeyError(new_group_name)
        if policy_type == 'failover':
            policy = config['failover_policies'][policy_index]
            group_field_name = f"{monitoring_type}_monitoring_group"
            nodes_field_name = f"{monitoring_type}_monitoring_nodes"
            threshold_field_name = f"{monitoring_type}_threshold"

            policy[group_field_name] = new_group_name
            policy.pop(nodes_field_name, None)
            policy.pop(threshold_field_name, None)

        else:
            policy = config['load_balancer_policies'][policy_index]
            policy['monitoring_group'] = new_group_name
            policy.pop('monitoring_nodes', None)
            policy.pop('threshold', None)

        if policy.get('policy_id') != context.user_data.get('edit_policy_id'):
            raise KeyError('policy_id')
        save_config(config)
        reset_policy_health_status(context, policy['policy_id'])

        await query.answer(get_text('messages.monitoring_group_updated', lang, monitoring_type=monitoring_type, group_name=new_group_name), show_alert=True)
    except (IndexError, KeyError):
        await query.answer(get_text('messages.session_expired_error', lang), show_alert=True)
        return

    if policy_type == 'failover':
        await failover_policy_edit_callback(update, context)
    else:
        await lb_policy_edit_callback(update, context)

async def monitor_change_group_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts the process of changing the monitoring group for a monitor."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        monitor_index = int(query.data.split('|')[1])
        context.user_data['edit_monitor_index'] = monitor_index
    except (IndexError, ValueError):
        await query.edit_message_text(get_text('messages.session_expired_error', lang))
        return

    config = load_config()
    groups = config.get("monitoring_groups", {})

    if not groups:
        await query.answer(get_text('messages.no_groups_for_selection', lang), show_alert=True)
        return

    buttons = [[InlineKeyboardButton(name, callback_data=f"monitor_change_group_execute|{name}")] for name in sorted(groups.keys())]
    buttons.append([InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"monitor_edit|{monitor_index}")])

    text = get_text('messages.monitor_select_new_group', lang)

    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons))

async def monitor_change_group_execute_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Saves the new monitoring group for the monitor."""
    query = update.callback_query
    await query.answer()

    try:
        new_group_name = query.data.split('|', 1)[1]
        monitor_index = context.user_data['edit_monitor_index']

        config = load_config()
        monitor = config['standalone_monitors'][monitor_index]
        if '/' in str(monitor.get('ip', '')):
            group = config.get('monitoring_groups', {}).get(new_group_name, {})
            nodes = group.get('nodes') or []
            if not nodes or not 1 <= int(group.get('threshold', 0)) <= len(set(nodes)):
                await query.answer(get_text('messages.cidr_invalid', get_user_lang(context)), show_alert=True)
                return
        config['standalone_monitors'][monitor_index]['monitoring_group'] = new_group_name
        save_config(config)

        await query.answer("✅ Monitoring group updated successfully!", show_alert=True)
    except (IndexError, KeyError, ValueError, TypeError):
        await query.answer(get_text('messages.session_expired_error', get_user_lang(context)), show_alert=True)
        await monitors_menu_callback(update, context)
        return

    await monitor_edit_menu_callback(update, context)

async def monitor_step_ask_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays the list of monitoring groups for the user to choose during monitor creation."""
    lang = get_user_lang(context)
    config = load_config()
    groups = config.get("monitoring_groups", {})

    if not groups:
        await send_or_edit(update, context, get_text('messages.no_groups_for_selection', lang))
        context.user_data.pop('monitor_add_step', None)
        context.user_data.pop('new_monitor_data', None)
        return

    buttons = [[InlineKeyboardButton(name, callback_data=f"monitor_select_group|{name}")] for name in sorted(groups.keys())]
    buttons.append([InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="monitors_menu")])

    text = get_text('messages.monitor_ask_group', lang)
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def monitor_select_group_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Saves the selected group, creates the monitor, and finishes the process."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        group_name = query.data.split('|', 1)[1]
    except IndexError:
        await query.edit_message_text(get_text('messages.internal_error', lang))
        return

    monitor_data = context.user_data.get('new_monitor_data')
    if not monitor_data:
        await query.edit_message_text(get_text('messages.session_expired_error', lang))
        return

    monitor_data['monitoring_group'] = group_name
    monitor_data['check_type'] = 'tcp'
    monitor_data['enabled'] = True

    config = load_config()
    try:
        monitor_data['ip'] = cidr_validate_address(monitor_data['ip'], config)
        if '/' in monitor_data['ip']:
            group = config.get('monitoring_groups', {}).get(group_name, {})
            nodes = group.get('nodes') or []
            if not nodes or not 1 <= int(group.get('threshold', 0)) <= len(set(nodes)):
                raise ValueError('Invalid CIDR group')
            monitor_data['cidr_id'] = secrets.token_hex(12)
    except (ValueError, TypeError):
        await query.edit_message_text(get_text('messages.cidr_invalid', lang))
        return
    config.setdefault("standalone_monitors", []).append(monitor_data)
    save_config(config)

    for key in ['monitor_add_step', 'new_monitor_data', 'last_callback_query']:
        context.user_data.pop(key, None)

    await query.edit_message_text(get_text('messages.monitor_created_success', lang))
    await asyncio.sleep(2)

    await monitors_menu_callback(update, context)

async def group_delete_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Asks for confirmation before deleting a monitoring group."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        group_name = query.data.split('|', 1)[1]
    except IndexError:
        await query.edit_message_text(get_text('messages.internal_error', lang))
        return

    buttons = [
        [InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=f"group_delete_execute|{group_name}")],
        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="groups_menu")]
    ]
    text = get_text('messages.confirm_delete_group', lang, group_name=escape_html(group_name))
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

async def group_delete_execute_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Deletes a monitoring group from the config."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        group_name = query.data.split('|', 1)[1]
        config = load_config()
        if group_name in config.get("monitoring_groups", {}):
            items = (config.get('failover_policies', []) + config.get('load_balancer_policies', [])
                     + config.get('standalone_monitors', []))
            if any(item.get(field) == group_name for item in items
                   for field in ('monitoring_group', 'primary_monitoring_group', 'backup_monitoring_group')):
                await query.edit_message_text(get_text('messages.group_in_use', lang),
                                              reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                                                  get_text('buttons.back_to_list', lang), callback_data='groups_menu')]]))
                return
            del config["monitoring_groups"][group_name]
            save_config(config)
            await query.answer(get_text('messages.group_deleted_success', lang, group_name=escape_html(group_name)), show_alert=True)
        else:
            await query.answer("Group not found.", show_alert=True)
    except (IndexError, KeyError):
        await query.answer(get_text('messages.internal_error', lang), show_alert=True)

    await groups_menu_callback(update, context)

async def group_edit_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts the process of editing an existing monitoring group."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        group_name = query.data.split('|', 1)[1]
        config = load_config()
        group_data = config['monitoring_groups'][group_name]
    except (IndexError, KeyError):
        await query.edit_message_text(get_text('messages.internal_error', lang))
        return

    context.user_data['editing_policy_type'] = 'group'
    context.user_data['new_group_name'] = group_name
    context.user_data['policy_selected_nodes'] = group_data.get('nodes', [])

    await query.edit_message_text(get_text('messages.group_edit_prompt_nodes', lang, group_name=escape_html(group_name)), parse_mode="HTML")
    await asyncio.sleep(2)

    await display_countries_for_selection(update, context, page=0)

async def group_add_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts the process of adding a new monitoring group."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    context.user_data['group_add_step'] = 'ask_name'

    buttons = [[InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="groups_menu")]]
    await query.edit_message_text(
        get_text('messages.group_add_prompt_name', lang),
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode="HTML"
    )

async def groups_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays the main menu for managing monitoring groups."""
    query = update.callback_query
    if query and not getattr(query, 'is_dummy', False):
        await query.answer()
    lang = get_user_lang(context)

    config = load_config()
    groups = config.get("monitoring_groups", {})

    buttons = []
    groups_list_text = ""
    if not groups:
        groups_list_text = get_text('messages.no_groups_defined', lang)
    else:
        for group_name, group_data in sorted(groups.items()):
            groups_list_text += get_text('messages.group_list_entry', lang,
                                         group_name=escape_html(group_name),
                                         node_count=len(group_data.get('nodes', [])),
                                         threshold=group_data.get('threshold', 1))
            buttons.append([
                InlineKeyboardButton(f"» {group_name}", callback_data=f"group_edit_start|{group_name}"),
                InlineKeyboardButton(get_text('buttons.edit_group', lang), callback_data=f"group_edit_start|{group_name}"),
                InlineKeyboardButton(get_text('buttons.delete_group', lang), callback_data=f"group_delete_confirm|{group_name}")
            ])

    text = get_text('messages.groups_menu_header', lang, groups_list=groups_list_text)

    buttons.append([InlineKeyboardButton(get_text('buttons.add_new_group', lang), callback_data="group_add_start")])
    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="back_to_settings_main")])

    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def monitor_edit_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, force_new_message: bool = False):
    """Displays the edit menu for a specific standalone monitor."""
    query = update.callback_query
    if query and not getattr(query, 'is_dummy', False):
        await query.answer()
    lang = get_user_lang(context)

    try:
        if query and "monitor_edit|" in query.data:
            monitor_index = int(query.data.split('|')[1])
        else:
            monitor_index = context.user_data.get('edit_monitor_index')

        if monitor_index is None:
             raise KeyError("Monitor index not found in context or query.")

        config = load_config()
        monitor = config['standalone_monitors'][monitor_index]
        monitor_name = monitor.get('monitor_name', 'N/A')

        context.user_data['edit_monitor_index'] = monitor_index

    except (IndexError, ValueError, KeyError):
        await send_or_edit(update, context, get_text('messages.internal_error', lang))
        return

    is_enabled = monitor.get('enabled', True)
    toggle_text = "🔴 خاموش کردن مانیتور مستقل" if is_enabled else "🟢 روشن کردن مانیتور مستقل"
    buttons = [
        [InlineKeyboardButton(toggle_text, callback_data=f"monitor_toggle|{monitor_index}|edit")],
        [InlineKeyboardButton(get_text('buttons.edit_monitor_name', lang), callback_data=f"monitor_edit_field|monitor_name")],
        [InlineKeyboardButton(get_text('buttons.edit_monitor_address', lang), callback_data=f"monitor_edit_field|ip")],
        [InlineKeyboardButton(get_text('buttons.edit_monitor_port', lang), callback_data=f"monitor_edit_field|check_port")],
        [InlineKeyboardButton(get_text('buttons.edit_monitor_group', lang), callback_data=f"monitor_change_group_start|{monitor_index}")],
        [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="monitors_menu")]
    ]

    text = get_text('messages.monitor_edit_menu_header', lang, monitor_name=escape_html(monitor_name))

    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons), force_new_message=force_new_message)

async def monitor_edit_field_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts the process of editing a specific field of a monitor."""
    query = update.callback_query
    context.user_data['last_callback_query'] = query
    await query.answer()
    lang = get_user_lang(context)

    try:
        _, field_to_edit = query.data.split('|')
        monitor_index = context.user_data['edit_monitor_index']
    except (ValueError, KeyError):
        await query.edit_message_text(get_text('messages.session_expired_error', lang))
        return

    context.user_data['monitor_edit_step'] = field_to_edit

    prompt_map = {
        'monitor_name': 'messages.monitor_ask_name_edit',
        'ip': 'messages.monitor_ask_ip_edit',
        'check_port': 'messages.monitor_ask_port_edit'
    }
    prompt_key = prompt_map.get(field_to_edit)

    if not prompt_key:
        await query.edit_message_text("Invalid field to edit.")
        return

    buttons = [[InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"monitor_edit|{monitor_index}")]]
    await query.edit_message_text(get_text(prompt_key, lang), reply_markup=InlineKeyboardMarkup(buttons))

async def monitor_delete_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Asks for confirmation before deleting a standalone monitor."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        monitor_index = int(query.data.split('|')[1])
        config = load_config()
        monitor_name = config['standalone_monitors'][monitor_index]['monitor_name']
    except (IndexError, ValueError, KeyError):
        await query.edit_message_text(get_text('messages.internal_error', lang))
        return

    buttons = [
        [InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=f"monitor_delete_execute|{monitor_index}")],
        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="monitors_menu")]
    ]
    text = get_text('messages.confirm_delete_monitor', lang, monitor_name=escape_html(monitor_name))
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

async def monitor_delete_execute_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Deletes a standalone monitor from the config."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        monitor_index = int(query.data.split('|')[1])
        config = load_config()
        monitor = config['standalone_monitors'].pop(monitor_index)
        save_config(config)
        await query.answer(get_text('messages.monitor_deleted_success', lang, monitor_name=escape_html(monitor['monitor_name'])), show_alert=True)
    except (IndexError, ValueError, KeyError):
        await query.answer(get_text('messages.internal_error', lang), show_alert=True)

    await monitors_menu_callback(update, context)

async def monitors_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays the main menu for standalone monitors with clear per-monitor ON/OFF controls."""
    query = update.callback_query
    if query and not getattr(query, 'is_dummy', False):
        await query.answer()
    lang = get_user_lang(context)

    config = load_config()
    monitors = config.get("standalone_monitors", [])

    buttons = []
    monitors_list_text = ""

    if not monitors:
        monitors_list_text = get_text('messages.no_standalone_monitors', lang)
    else:
        for i, monitor in enumerate(monitors):
            is_enabled = monitor.get('enabled', True)
            status_icon = "🟢" if is_enabled else "🔴"
            status_word = "روشن" if is_enabled else "خاموش"
            monitor_name = escape_html(monitor.get('monitor_name', 'N/A'))
            ip = escape_html(monitor.get('ip', 'N/A'))
            port = escape_html(str(monitor.get('check_port', 'N/A')))

            try:
                monitors_list_text += get_text(
                    'messages.monitor_list_entry_enabled' if is_enabled else 'messages.monitor_list_entry',
                    lang,
                    monitor_name=monitor_name,
                    ip=ip,
                    check_port=port
                )
            except Exception:
                monitors_list_text += f"{status_icon} <b>{monitor_name}</b> — <code>{ip}:{port}</code> — {status_word}\n"

            toggle_text = "🔴 خاموش کردن" if is_enabled else "🟢 روشن کردن"

            buttons.append([
                InlineKeyboardButton(f"{status_icon} {monitor.get('monitor_name', 'N/A')}", callback_data=f"monitor_edit|{i}"),
                InlineKeyboardButton(toggle_text, callback_data=f"monitor_toggle|{i}|list")
            ])

            buttons.append([
                InlineKeyboardButton(get_text('buttons.edit', lang), callback_data=f"monitor_edit|{i}"),
                InlineKeyboardButton(
                    get_text('buttons.cidr_status' if '/' in str(monitor.get('ip', '')) else 'buttons.manual_check_short', lang),
                    callback_data=f"cidr_status|{i}|0" if '/' in str(monitor.get('ip', '')) else f"manual_check|monitor|{i}"),
                InlineKeyboardButton(get_text('buttons.delete', lang), callback_data=f"monitor_delete_confirm|{i}")
            ])

    text = get_text('messages.standalone_monitors_menu_header', lang, monitors_list=monitors_list_text)

    buttons.append([InlineKeyboardButton(get_text('buttons.add_new_monitor', lang), callback_data="monitor_add_start")])
    buttons.append([InlineKeyboardButton(get_text('buttons.cidr_settings', lang), callback_data='cidr_settings')])
    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="back_to_settings_main")])

    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def monitor_add_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts the process of adding a new standalone monitor."""
    query = update.callback_query
    context.user_data['last_callback_query'] = query
    await query.answer()
    lang = get_user_lang(context)

    context.user_data['monitor_add_step'] = 'ask_name'
    context.user_data['new_monitor_data'] = {}

    buttons = [[InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="monitors_menu")]]
    await query.edit_message_text(
        get_text('messages.add_monitor_prompt_name', lang),
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode="HTML"
    )

async def failover_start_backup_monitoring_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles the 'No, configure separately' button to start backup monitoring setup."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        policy_index = int(query.data.split('|')[1])
    except (IndexError, ValueError):
        await query.edit_message_text(get_text('messages.session_expired_error', lang))
        return

    context.user_data['edit_policy_index'] = policy_index
    context.user_data['editing_policy_type'] = 'failover'
    context.user_data['monitoring_type'] = 'backup'

    config = load_config()
    policy = config['failover_policies'][policy_index]
    context.user_data['policy_selected_nodes'] = policy.get('backup_monitoring_nodes', [])

    msg = get_text('messages.start_backup_monitoring_setup', lang)

    await query.edit_message_text(msg, parse_mode="HTML")

    await asyncio.sleep(2)

    await display_countries_for_selection(update, context, page=0)

async def set_record_alias_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts the process of setting a record alias."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        rid = query.data.split('|')[1]
        record = context.user_data['records'][rid]
    except (IndexError, KeyError):
        await query.edit_message_text(get_text('messages.internal_error', lang))
        return

    prompt_message_id = query.message.message_id

    context.user_data['awaiting_record_alias'] = {
        'record_id': rid,
        'record_name': record['name'],
        'record_type': record['type'],
        'prompt_message_id': prompt_message_id
    }

    text = get_text('prompts.set_record_alias_prompt', lang, record_name=escape_html(record['name']))
    await query.edit_message_text(text, parse_mode="HTML")

async def set_alias_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts the process of setting a zone alias."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        zone_id = query.data.split('|')[1]
        zone_name = context.user_data['all_zones'][zone_id]['name']
    except (IndexError, KeyError):
        await query.edit_message_text(get_text('messages.internal_error', lang))
        return

    context.user_data['awaiting_zone_alias'] = {
        'zone_id': zone_id,
        'zone_name': zone_name
    }
    context.user_data['last_menu_message_id'] = query.message.message_id

    text = get_text('prompts.set_alias_prompt', lang, zone_name=escape_html(zone_name))
    await query.edit_message_text(text, parse_mode="HTML")

async def clear_logs_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Asks for confirmation before clearing logs."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    buttons = [
        [InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data="clear_logs_execute")],
        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="reporting_menu")]
    ]
    text = get_text('messages.confirm_clear_logs', lang)
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons))

async def clear_logs_execute_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Clears all monitoring logs."""
    query = update.callback_query

    await monitoring_log_transaction(load_config() or {}, clear=True)

    await query.answer(get_text('messages.logs_cleared_success', get_user_lang(context)), show_alert=True)

    await reporting_menu_callback(update, context)

async def log_retention_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays options for setting the log retention period."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    buttons = [
        [InlineKeyboardButton(get_text('messages.log_retention_7_days', lang), callback_data="set_log_retention|7")],
        [InlineKeyboardButton(get_text('messages.log_retention_30_days', lang), callback_data="set_log_retention|30")],
        [InlineKeyboardButton(get_text('messages.log_retention_90_days', lang), callback_data="set_log_retention|90")],
        [InlineKeyboardButton(get_text('messages.log_retention_never', lang), callback_data="set_log_retention|0")],
        [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="reporting_menu")]
    ]
    text = get_text('messages.log_retention_menu_header', lang)
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

async def set_log_retention_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Saves the selected log retention period to the config."""
    query = update.callback_query
    lang = get_user_lang(context)

    days = int(query.data.split('|')[1])

    config = load_config()
    config['log_retention_days'] = days
    save_config(config)

    if days > 0:
        await query.answer(get_text('messages.log_retention_set_success', lang, days=days), show_alert=True)
    else:
        await query.answer(get_text('messages.log_retention_set_never', lang), show_alert=True)

    await reporting_menu_callback(update, context)

async def admin_remove_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Shows a list of configurable admins to be removed."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    if not is_super_admin(update):
        await query.answer(get_text('messages.not_a_super_admin', lang), show_alert=True)
        return

    config = load_config()
    admins = config.get("admins", [])

    if not admins:
        await query.answer(get_text('messages.no_admins_in_config', lang), show_alert=True)
        return

    buttons = [[InlineKeyboardButton(str(admin_id), callback_data=f"admin_remove_confirm|{admin_id}")] for admin_id in sorted(admins)]
    buttons.append([InlineKeyboardButton(get_text('buttons.cancel', lang), callback_data="user_management_menu")])

    await query.edit_message_text(get_text('prompts.remove_admin_prompt', lang), reply_markup=InlineKeyboardMarkup(buttons))

async def admin_remove_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    lang = get_user_lang(context)

    if not is_super_admin(update):
        await query.answer(get_text('messages.not_a_super_admin', lang), show_alert=True)
        return

    admin_id_to_remove = int(query.data.split('|')[1])
    config = load_config()

    if admin_id_to_remove in config.get("admins", []):
        config["admins"].remove(admin_id_to_remove)
        save_config(config)
        await query.answer(get_text('messages.admin_removed_success', lang, user_id=admin_id_to_remove), show_alert=True)
    else:
        await query.answer()

    await user_management_menu_callback(update, context)

async def add_recipient_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts the process of adding a new notification recipient."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    context.user_data['awaiting_recipient_id_to_add'] = True
    context.user_data['last_menu_message_id'] = query.message.message_id

    await query.edit_message_text(get_text('prompts.add_recipient_prompt', lang))

async def remove_recipient_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Shows a list of notification recipients to be removed."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    config = load_config()

    recipients = config.get("notifications", {}).get("chat_ids", [])

    if not recipients:
        await query.answer(get_text('messages.no_recipients_to_remove', lang), show_alert=True)
        return

    buttons = []
    for recipient_id in sorted(recipients):
        buttons.append([InlineKeyboardButton(str(recipient_id), callback_data=f"remove_recipient_confirm|{recipient_id}")])

    buttons.append([InlineKeyboardButton(get_text('buttons.cancel', lang), callback_data="settings_notifications")])

    await query.edit_message_text(get_text('prompts.remove_recipient_prompt', lang), reply_markup=InlineKeyboardMarkup(buttons))

async def remove_recipient_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Removes a selected recipient from the config."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    recipient_id_to_remove = int(query.data.split('|')[1])
    config = load_config()

    if recipient_id_to_remove in config.get("notifications", {}).get("chat_ids", []):
        config['notifications']['chat_ids'].remove(recipient_id_to_remove)
        save_config(config)
        await query.answer(get_text('messages.recipient_removed_success', lang, user_id=recipient_id_to_remove), show_alert=True)

    await show_settings_notifications_menu(update, context)

async def user_management_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not is_super_admin(update):
        await query.answer(get_text('messages.not_a_super_admin', get_user_lang(context)), show_alert=True)
        return

    lang = get_user_lang(context)
    config = load_config()

    super_admins_str = ", ".join(map(str, sorted(list(SUPER_ADMIN_IDS))))

    admins = config.get("admins", [])
    admins_str = ", ".join(map(str, sorted(admins))) if admins else get_text('messages.no_admins_in_config', lang)

    text = get_text('messages.user_management_menu_header', lang, super_admins=super_admins_str, admins=admins_str)

    buttons = [
        [
            InlineKeyboardButton(get_text('buttons.add_admin_id', lang), callback_data="admin_add_start"),
            InlineKeyboardButton(get_text('buttons.remove_admin_id', lang), callback_data="admin_remove_start")
        ],
        [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="back_to_settings_main")]
    ]

    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

async def admin_add_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    if not is_super_admin(update):
        await query.answer(get_text('messages.not_a_super_admin', lang), show_alert=True)
        return

    context.user_data['awaiting_admin_id_to_add'] = True
    context.user_data['last_menu_message_id'] = query.message.message_id

    await query.edit_message_text(get_text('prompts.add_admin_prompt', lang))

async def reporting_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    config = load_config()
    retention_days = config.get("log_retention_days", 30)

    if retention_days > 0:
        retention_text = get_text('buttons.log_retention_period', lang, days=retention_days)
    else:
        retention_text = get_text('buttons.log_retention_never', lang)

    buttons = [
        [InlineKeyboardButton(get_text('messages.report_time_range_1', lang), callback_data="report_generate|1")],
        [InlineKeyboardButton(get_text('messages.report_time_range_7', lang), callback_data="report_generate|7")],
        [InlineKeyboardButton(get_text('messages.report_time_range_30', lang), callback_data="report_generate|30")],
        [InlineKeyboardButton(retention_text, callback_data="log_retention_menu")],
        [InlineKeyboardButton(get_text('buttons.clear_monitoring_logs', lang), callback_data="clear_logs_confirm")],
        [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="back_to_settings_main")]
    ]

    text = get_text('messages.reporting_menu_header_with_options', lang)
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

async def generate_report_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    lang = get_user_lang(context)
    await query.answer()

    try:
        days = int(query.data.split('|')[1])

        await query.edit_message_text(get_text('messages.generating_report', lang), parse_mode="HTML")

        log = await read_monitoring_log()

        now = datetime.now()
        cutoff_date = now - timedelta(days=days)

        recent_events = [e for e in log if datetime.fromisoformat(e['timestamp']) >= cutoff_date]

        uptime_stats = report_uptime(log, cutoff_date, now)
        if not recent_events and not uptime_stats:
            buttons = [[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="reporting_menu")]]
            await query.edit_message_text(get_text('messages.no_events_found', lang, days=days), reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")
            return

        failover_events = [e for e in recent_events if e['event_type'] == 'FAILOVER']
        failback_events = [e for e in recent_events if e['event_type'] == 'FAILBACK']
        lb_rotations = [e for e in recent_events if e['event_type'] == 'LB_ROTATION']

        lb_duration_stats = {}
        if lb_rotations:
            rotations_by_policy = {}
            for event in lb_rotations:
                policy_name = event.get('policy_name')
                if not policy_name: continue
                if policy_name not in rotations_by_policy:
                    rotations_by_policy[policy_name] = []
                rotations_by_policy[policy_name].append(event)

            for policy_name, events in rotations_by_policy.items():
                try:
                    if not events: continue
                    events.sort(key=lambda e: e['timestamp'])

                    ip_durations_seconds = {}
                    involved_ips = set()
                    for event in events:
                        involved_ips.add(event.get('from_ip'))
                        involved_ips.add(event.get('to_ip'))

                    for ip in involved_ips:
                        if not ip: continue
                        total_active_time = timedelta()
                        for i, event in enumerate(events):
                            if event.get('to_ip') == ip:
                                start_time = datetime.fromisoformat(event['timestamp'])
                                end_time = now
                                if i + 1 < len(events):
                                    end_time = datetime.fromisoformat(events[i+1]['timestamp'])

                                start_time = max(start_time, cutoff_date)
                                end_time = min(end_time, now)
                                if end_time > start_time:
                                    total_active_time += (end_time - start_time)

                        initial_events = [e for e in log if e.get('policy_name') == policy_name and e.get('event_type') == 'LB_ROTATION' and datetime.fromisoformat(e['timestamp']) < cutoff_date]
                        if initial_events:
                            active_ip_at_start = initial_events[-1].get('to_ip')
                            if active_ip_at_start == ip and events:
                                first_event_time_in_window = events[0]['timestamp']
                                duration = datetime.fromisoformat(first_event_time_in_window) - cutoff_date
                                if duration.total_seconds() > 0:
                                    total_active_time += duration

                        if total_active_time.total_seconds() > 0:
                            ip_durations_seconds[ip] = total_active_time.total_seconds()

                    total_duration_seconds = sum(ip_durations_seconds.values())
                    if total_duration_seconds > 0:
                        lb_duration_stats[policy_name] = {
                            ip: {
                                "hours": seconds / 3600,
                                "percent": (seconds / total_duration_seconds) * 100
                            } for ip, seconds in ip_durations_seconds.items()
                        }
                except Exception as e:
                    logger.error(f"Error calculating LB stats for policy '{policy_name}' in generate_report: {e}", exc_info=True)
                    continue

        message_parts = [get_text('messages.report_header', lang, days=days)]

        summary_text = get_text('messages.report_summary', lang,
                                  failovers=len(failover_events),
                                  failbacks=len(failback_events),
                                  rotations=len(lb_rotations))
        message_parts.append(summary_text)

        if failover_events:
            message_parts.append(get_text('messages.report_failover_header', lang))
            for event in failover_events[:5]:
                utc_time = datetime.fromisoformat(event['timestamp'])
                local_time = utc_time.astimezone(USER_TIMEZONE)
                ts = local_time.strftime('%Y-%m-%d %H:%M')
                safe_event = {k: escape_html(str(v)) for k, v in event.items()}
                safe_event['ts'] = ts
                message_parts.append(get_text('messages.report_failover_entry', lang, **safe_event))

        if lb_duration_stats:
            message_parts.append(get_text('messages.report_lb_duration_header', lang))
            for policy_name, stats in sorted(lb_duration_stats.items()):
                message_parts.append(get_text('messages.report_lb_duration_entry', lang, policy_name=escape_html(policy_name)))
                for ip, data in sorted(stats.items(), key=lambda item: item[1]['percent'], reverse=True):
                    message_parts.append(get_text('messages.report_lb_duration_ip_entry', lang, ip=ip, hours=data['hours'], percent=data['percent']))

        if uptime_stats:
            message_parts.append(get_text('messages.report_uptime_header', lang))
            for ip, uptime_percent in sorted(uptime_stats.items()):
                message_parts.append(get_text('messages.report_uptime_entry', lang, ip=ip, uptime_percent=uptime_percent))

        full_message = "\n".join(message_parts)
        buttons = [[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="reporting_menu")]]

        await query.edit_message_text(full_message, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

    except Exception as e:
        logger.error(f"!!! An unhandled exception occurred in generate_report_callback: {e} !!!", exc_info=True)
        try:
            await send_or_edit(update, context, "An unexpected error occurred while generating the report.")
        except:
            pass

async def lb_policy_change_algo_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        config = load_config()
        policy_index = policy_position(config, 'lb', query.data.split('|')[1])
        policy = config['load_balancer_policies'][policy_index]

        current_algo = policy.get('rotation_algorithm', 'random')
        new_algo = 'round_robin' if current_algo == 'random' else 'random'

        config['load_balancer_policies'][policy_index]['rotation_algorithm'] = new_algo

        policy_name = policy.get('policy_name')
        if policy_name and 'health_status' in context.bot_data and policy['policy_id'] in context.bot_data['health_status']:
            if 'wrr_state' in context.bot_data['health_status'][policy['policy_id']]:
                del context.bot_data['health_status'][policy['policy_id']]['wrr_state']
                logger.info(f"Cleared WRR state for policy '{policy_name}' due to algorithm change.")

        save_config(config)

        new_algo_name = "Weighted Random" if new_algo == 'random' else "Weighted Round-Robin"
        confirmation_message = get_text('messages.algorithm_changed', lang, algo_name=new_algo_name)
        await query.answer(confirmation_message, show_alert=True)

        await lb_policy_edit_callback(update, context)

    except (IndexError, ValueError):
        await query.edit_message_text(get_text('messages.error_policy_not_found', lang))
    except Exception as e:
        logger.error(f"Error in lb_policy_change_algo_callback: {e}", exc_info=True)
        await query.edit_message_text(get_text('messages.error_generic_request', lang))

async def policy_nodes_select_all_global_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Selects ALL available nodes from ALL countries and refreshes the view."""
    query = update.callback_query
    await query.answer()

    if 'all_nodes' not in context.bot_data:
        await query.edit_message_text(get_text('messages.fetching_locations_message', get_user_lang(context)))
        await display_countries_for_selection(update, context, page=0)
        return

    all_nodes = context.bot_data.get('all_nodes', {})
    all_node_ids = list(all_nodes.keys())
    context.user_data['policy_selected_nodes'] = all_node_ids

    await display_countries_for_selection(update, context, page=0)

async def policy_nodes_clear_all_global_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Clears ALL selected nodes and refreshes the view."""
    query = update.callback_query
    await query.answer()

    context.user_data['policy_selected_nodes'] = []

    await display_countries_for_selection(update, context, page=0)

async def policy_nodes_select_all_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Selects all nodes for the current country view."""
    query = update.callback_query
    _, country_code, page_str = query.data.split('|')

    country_info = context.bot_data['countries'][country_code]
    all_node_ids_in_country = set(country_info['nodes'])

    selected_nodes = set(context.user_data.get('policy_selected_nodes', []))
    selected_nodes.update(all_node_ids_in_country)
    context.user_data['policy_selected_nodes'] = list(selected_nodes)

    await display_nodes_for_selection(update, context, country_code, page=int(page_str))

async def policy_nodes_clear_all_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Clears all selected nodes for the current country view."""
    query = update.callback_query
    _, country_code, page_str = query.data.split('|')

    country_info = context.bot_data['countries'][country_code]
    all_node_ids_in_country = set(country_info['nodes'])

    selected_nodes = set(context.user_data.get('policy_selected_nodes', []))
    selected_nodes.difference_update(all_node_ids_in_country)
    context.user_data['policy_selected_nodes'] = list(selected_nodes)

    await display_nodes_for_selection(update, context, country_code, page=int(page_str))

async def go_to_settings_from_alert_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles the 'Go to Settings' button from an alert message, sending the menu as a new message."""
    query = update.callback_query

    try:
        if query:
            await query.answer()
    except error.BadRequest as e:
        if "Query is too old" in str(e):
            logger.info("Ignoring 'Query is too old' error from an alert button.")
            pass
        else:
            logger.error("A BadRequest error occurred in go_to_settings_from_alert_callback", exc_info=True)

    await show_settings_menu(update, context, force_new_message=True)

async def policy_edit_nodes_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts the node selection process for ANY policy type."""
    query = update.callback_query
    await query.answer()

    policy_type = context.user_data.get('editing_policy_type')
    policy_index = context.user_data.get('edit_policy_index')

    if not all([policy_type, policy_index is not None]):
        await query.edit_message_text("Error: Session expired. Please start over."); return

    monitoring_type = query.data.split('|')[1]
    context.user_data['monitoring_type'] = monitoring_type

    config = load_config()

    if policy_type == 'lb':
        policy = config['load_balancer_policies'][policy_index]
        context.user_data['policy_selected_nodes'] = policy.get('monitoring_nodes', [])
    else:
        policy = config['failover_policies'][policy_index]
        if monitoring_type == 'primary':
            context.user_data['policy_selected_nodes'] = policy.get('primary_monitoring_nodes', [])
        else:
            context.user_data['policy_selected_nodes'] = policy.get('backup_monitoring_nodes', [])

    await display_countries_for_selection(update, context, page=0)

async def policy_country_page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles pagination for the country list."""
    query = update.callback_query
    page = int(query.data.split('|')[1])
    await display_countries_for_selection(update, context, page=page)

async def policy_select_country_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles country selection and shows nodes for it."""
    query = update.callback_query
    _, country_code, page_str = query.data.split('|')
    await display_nodes_for_selection(update, context, country_code, page=int(page_str))

async def policy_nodes_page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles pagination for the node list."""
    query = update.callback_query
    _, country_code, page_str = query.data.split('|')
    await display_nodes_for_selection(update, context, country_code, page=int(page_str))

async def policy_toggle_node_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Toggles the selection of a monitoring node."""
    query = update.callback_query
    _, country_code, page_str, node_id = query.data.split('|')

    selected_nodes = context.user_data.get('policy_selected_nodes', [])
    if node_id in selected_nodes:
        selected_nodes.remove(node_id)
    else:
        selected_nodes.append(node_id)
    context.user_data['policy_selected_nodes'] = selected_nodes

    await display_nodes_for_selection(update, context, country_code, page=int(page_str))

async def policy_confirm_nodes_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    lang = get_user_lang(context)
    await query.answer()

    selected_nodes = context.user_data.get('policy_selected_nodes', [])
    policy_type = context.user_data.get('editing_policy_type')

    if policy_type == 'group':
        if not selected_nodes:
            await query.answer("Please select at least one location.", show_alert=True)
            return

        context.user_data['awaiting_threshold'] = True
        group_name_text = get_text('messages.monitoring_type_group', lang, group_name=escape_html(context.user_data.get('new_group_name', '')))
        text_to_send = get_text('messages.nodes_updated_message', lang,
                                  count=len(selected_nodes),
                                  monitoring_type=group_name_text)
        await send_or_edit(update, context, text_to_send)
        return

    policy_index = context.user_data.get('edit_policy_index')
    monitoring_type = context.user_data.get('monitoring_type')

    if not all([policy_type, policy_index is not None, monitoring_type]):
        await send_or_edit(update, context, get_text('messages.session_expired_error', lang))
        return

    if not selected_nodes:
        await query.edit_message_text(get_text('messages.threshold_invalid_message', lang))
        return
    context.user_data['awaiting_threshold'] = True

    type_text_key = f'messages.monitoring_type_{monitoring_type}'
    type_text = get_text(type_text_key, lang)

    text_to_send = get_text('messages.nodes_updated_message', lang,
                              count=len(selected_nodes),
                              monitoring_type=type_text)
    await send_or_edit(update, context, text_to_send)

async def policy_records_page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    page = int(query.data.split('|')[1])
    await display_records_for_selection(update, context, page=page)

async def policy_select_record_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    _, short_name, page_str = query.data.split('|')
    page = int(page_str)

    selected_records_key = 'policy_selected_records'

    selected_records = context.user_data.get(selected_records_key, [])

    if short_name in selected_records:
        selected_records.remove(short_name)
    else:
        selected_records.append(short_name)

    context.user_data[selected_records_key] = selected_records

    await display_records_for_selection(update, context, page=page)

async def policy_confirm_records_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Finalizes record selection for all scenarios."""
    query = update.callback_query
    context.user_data['last_callback_query'] = query
    await query.answer()
    lang = get_user_lang(context)

    selected_short_names = context.user_data.get('policy_selected_records', [])
    if not selected_short_names:
        await query.answer(get_text('errors.select_at_least_one_record', lang), show_alert=True)
        return

    selection_purpose = context.user_data.pop('record_selection_purpose', 'policy_records')

    if selection_purpose == 'pool_items':
        new_items = []
        zone_name = context.user_data.get('new_policy_data', {}).get('zone_name')
        if not zone_name:
            await query.edit_message_text(get_text('messages.session_expired_error', lang))
            return

        for short_name in selected_short_names:
            full_name = zone_name if short_name == '@' else f"{short_name}.{zone_name}"
            new_items.append({
                "type": "hostname",
                "value": full_name,
                "weight": 1,
                "enabled": True
            })

        context.user_data['new_policy_data']['ips'] = new_items

        for key in ['policy_all_records', 'policy_selected_records', 'current_selection_zone']:
            context.user_data.pop(key, None)

        context.user_data['add_policy_step'] = 'rotation_interval_hours'
        await send_or_edit(update, context, get_text('prompts.enter_lb_interval', lang))
        return

    elif selection_purpose == 'primary_ip':
        if len(selected_short_names) > 1:
            await query.answer(get_text('errors.select_only_one_primary', lang), show_alert=True)
            context.user_data['record_selection_purpose'] = 'primary_ip'
            return

        all_records = context.user_data.get('policy_all_records', [])
        zone_name = context.user_data.get('new_policy_data', {}).get('zone_name')
        primary_ip_record = next((r for r in all_records if get_short_name(r['name'], zone_name) == selected_short_names[0]), None)

        if not primary_ip_record:
            await query.edit_message_text(get_text('messages.session_expired_error', lang))
            return

        context.user_data['new_policy_data']['primary_ip'] = primary_ip_record['content']

        for key in ['policy_all_records', 'policy_selected_records', 'current_selection_zone']:
            context.user_data.pop(key, None)

        context.user_data['add_policy_step'] = 'backup_ips'
        await send_or_edit(update, context, get_text('prompts.enter_backup_ip', lang))
        return

    elif context.user_data.get('wizard_step') == 'select_records':
        context.user_data['wizard_data']['record_names'] = selected_short_names
        for key in ['policy_all_records', 'policy_selected_records', 'current_selection_zone', 'add_policy_type', 'new_policy_data']:
            context.user_data.pop(key, None)
        await wizard_final_step_ask_monitoring(update, context)
        return

    elif selection_purpose == 'policy_records':
        is_editing = context.user_data.get('is_editing_policy_records', False)

        policy_type = context.user_data.get('editing_policy_type') if is_editing else context.user_data.get('add_policy_type')
        config = load_config()

        if is_editing:
            policy_index = context.user_data.get('edit_policy_index')
            if not all([policy_type, policy_index is not None]):
                await send_or_edit(update, context, get_text('messages.session_expired_error', lang)); return
            policy_list_key = 'load_balancer_policies' if policy_type == 'lb' else 'failover_policies'

            try:
                edited = config[policy_list_key][policy_index]
                if edited.get('policy_id') != context.user_data.get('edit_policy_id'):
                    await send_or_edit(update, context, get_text('messages.session_expired_error', lang))
                    return
                edited['record_names'] = selected_short_names
                edited.pop('dns_retry', None)
                edited.pop('record_ids', None)
                save_config(config)

                current_policy = config[policy_list_key][policy_index]
                account_nickname = current_policy.get('account_nickname')
            except IndexError:
                await send_or_edit(update, context, get_text('messages.session_expired_error', lang)); return

            policy_type_display = "LB" if policy_type == 'lb' else "Failover"
            await send_or_edit(update, context, get_text('messages.policy_records_updated', lang, policy_type=policy_type_display))

            if policy_type == 'failover' and current_policy.get('enabled', True) and not current_policy.get('maintenance_mode'):
                await check_one_policy(context, current_policy)

            for key in ['is_editing_policy_records', 'policy_all_records', 'policy_selected_records', 'current_selection_zone']:
                context.user_data.pop(key, None)
            if policy_type == 'lb':
                await lb_policy_view_callback(update, context)
            else:
                await failover_policy_view_callback(update, context)
            return

        else:
            data = context.user_data['new_policy_data']
            data['record_names'] = selected_short_names

            for key in ['policy_all_records', 'policy_selected_records', 'current_selection_zone']:
                context.user_data.pop(key, None)

            if policy_type in ['lb', 'failover']:
                context.user_data['add_policy_step'] = 'select_group'
                await policy_add_step_ask_group(update, context)
            else:
                await query.edit_message_text(get_text('errors.unsupported_policy_type', lang))
            return

async def policy_set_failback_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    choice = query.data.split('|')[1]
    auto_failback_enabled = (choice == 'true')

    context.user_data['new_policy_data']['auto_failback'] = auto_failback_enabled

    if auto_failback_enabled:
        context.user_data['add_policy_step'] = 'failback_minutes'
        await send_or_edit(update, context, get_text('prompts.enter_failback_minutes', lang))
    else:
        context.user_data['new_policy_data']['failback_minutes'] = 5
        await start_node_selection_for_new_failover(update, context, 'primary')

async def failover_policy_toggle_failback_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        config = load_config()
        policy_index = policy_position(config, 'failover', query.data.split('|')[1])
        if config is None: raise IndexError

        is_failback_enabled = config['failover_policies'][policy_index].get('auto_failback', True)

        config['failover_policies'][policy_index]['auto_failback'] = not is_failback_enabled
        reset_policy_health_status(context, config['failover_policies'][policy_index]['policy_id'])
        save_config(config)

        policy_name = config['failover_policies'][policy_index].get('policy_name', 'N/A')
        new_status_key = 'status_enabled' if not is_failback_enabled else 'status_disabled'
        new_status_text = get_text(new_status_key, lang)

        await query.answer(
            text=get_text('messages.failback_status_changed', lang, name=policy_name, status=new_status_text),
            show_alert=True
        )

        await failover_policy_view_callback(update, context)

    except (IndexError, ValueError):
        await query.edit_message_text(get_text('messages.error_generic_request', lang))

async def failover_policy_toggle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        config = load_config()
        policy_index = policy_position(config, 'failover', query.data.split('|')[1])
        if config is None: raise IndexError

        is_enabled = config['failover_policies'][policy_index].get('enabled', True)

        config['failover_policies'][policy_index]['enabled'] = not is_enabled
        reset_policy_health_status(context, config['failover_policies'][policy_index]['policy_id'])
        save_config(config)

        policy_name = config['failover_policies'][policy_index].get('policy_name', 'N/A')
        new_status_key = 'status_enabled' if not is_enabled else 'status_disabled'
        new_status_text = get_text(new_status_key, lang)

        await query.answer(
            text=get_text('messages.policy_status_changed', lang, name=policy_name, status=new_status_text),
            show_alert=True
        )

        await failover_policy_view_callback(update, context)

    except (IndexError, ValueError):
        await query.edit_message_text(get_text('messages.error_generic_request', lang))

async def sync_now_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Run a single health-validated synchronization."""
    query = update.callback_query
    if not is_admin(update):
        await query.answer(get_text('messages.not_a_super_admin', get_user_lang(context)), show_alert=True)
        return
    await query.answer()

    try:
        await query.edit_message_text(get_text('messages.manual_check_in_progress', get_user_lang(context)))
        await health_check_job(context, scheduled=False)
        await status_command(update, context)

    except Exception as e:
        logger.error(f"An error occurred during sync_now_callback: {e}", exc_info=True)
        try:
            await query.edit_message_text(f"❌ An error occurred during the process.")
        except Exception:
            pass
        return

async def start_node_selection_for_new_failover(update: Update, context: ContextTypes.DEFAULT_TYPE, monitoring_type: str):
    """Transitions a new failover policy creation to the node selection stage."""
    lang = get_user_lang(context)

    if 'edit_policy_index' not in context.user_data:
        config = load_config()
        config['failover_policies'].append(context.user_data['new_policy_data'])
        save_config(config)
        new_policy_index = len(config['failover_policies']) - 1
        context.user_data['edit_policy_index'] = new_policy_index
        context.user_data['edit_policy_id'] = config['failover_policies'][new_policy_index]['policy_id']

        for key in ['add_policy_step', 'new_policy_data', 'add_policy_type']:
            context.user_data.pop(key, None)

    context.user_data['editing_policy_type'] = 'failover'
    context.user_data['monitoring_type'] = monitoring_type
    context.user_data['policy_selected_nodes'] = []

    if monitoring_type == 'primary':
        msg = get_text('messages.start_primary_monitoring_setup', lang)
    else:
        msg = get_text('messages.start_backup_monitoring_setup', lang)

    await send_or_edit(update, context, msg)
    await asyncio.sleep(2)

    await display_countries_for_selection(update, context, page=0)

async def _handle_state_wizard_steps(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles all text inputs during the wizard setup process."""
    lang = get_user_lang(context)
    text = update.message.text.strip()
    wizard_step = context.user_data.get('wizard_step')

    start_time = context.user_data.get('wizard_start_time')
    if not start_time or (datetime.now() - start_time) > timedelta(minutes=10):
        for key in ['wizard_data', 'wizard_step', 'wizard_start_time', 'last_callback_query']:
            context.user_data.pop(key, None)
        await update.message.reply_text(get_text('messages.wizard_expired', lang, default="Wizard has expired due to inactivity. Please start over with /wizard."))
        return

    if wizard_step == 'ask_name':
        context.user_data['wizard_data']['policy_name'] = text
        await wizard_step3_ask_ips(update, context)

    elif wizard_step == 'ask_primary_ip':
        if not is_valid_ip(text):
            error_msg = await update.message.reply_text(f"❌ {get_text('messages.invalid_ip', lang)}")
            await asyncio.sleep(4)
            try: await error_msg.delete(); await update.message.delete()
            except Exception: pass
            return
        context.user_data['wizard_data']['primary_ip'] = text
        await wizard_step4_ask_backup_ips(update, context)

    elif wizard_step == 'ask_backup_ips':
        ips = [ip.strip() for ip in text.split(',') if ip.strip() and is_valid_ip(ip.strip())]
        if not ips:
            error_msg = await update.message.reply_text(f"❌ {get_text('messages.invalid_ip', lang)}")
            await asyncio.sleep(4)
            try: await error_msg.delete(); await update.message.delete()
            except Exception: pass
            return
        context.user_data['wizard_data']['backup_ips'] = ips
        await wizard_step5_ask_port(update, context)

    elif wizard_step == 'ask_lb_ips':
        new_items_data = []
        entries = [entry.strip() for entry in text.split(',') if entry.strip()]
        for entry in entries:
            value, weight = entry.strip(), 1
            if ':' in entry:
                parts = entry.split(':', 1)
                value, weight_str = parts[0].strip(), parts[1].strip()
                if not (weight_str.isdigit() and int(weight_str) >= 1):
                    error_msg = await update.message.reply_text(f"❌ {get_text('messages.invalid_weight_positive', lang, ip=value)}")
                    await asyncio.sleep(4); await error_msg.delete(); await update.message.delete()
                    return
                weight = int(weight_str)

            item_type = "ip" if is_valid_ip(value) else "hostname"

            if item_type == "hostname" and '.' not in value:
                error_msg = await update.message.reply_text(f"❌ {get_text('errors.invalid_hostname', lang, value=value, default=f'Invalid hostname: {value}')}")
                await asyncio.sleep(4); await error_msg.delete(); await update.message.delete()
                return

            new_items_data.append({
                "type": item_type,
                "value": value,
                "weight": weight,
                "enabled": True
            })

        if not new_items_data: return
        context.user_data['wizard_data']['ips'] = new_items_data
        await wizard_step5_ask_port(update, context)

    elif wizard_step == 'ask_port':
        if not (text.isdigit() and 1 <= int(text) <= 65535):
            error_msg = await update.message.reply_text(f"❌ {get_text('messages.invalid_port', lang)}")
            await asyncio.sleep(4)
            try: await error_msg.delete(); await update.message.delete()
            except Exception: pass
            return
        context.user_data['wizard_data']['check_port'] = int(text)
        await wizard_step6_ask_account(update, context)

async def _handle_state_aliases(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles text input for setting or removing zone and record aliases."""
    lang = get_user_lang(context)
    text = update.message.text.strip()

    try:
        await update.message.delete()
    except Exception:
        pass

    if 'awaiting_record_alias' in context.user_data:
        alias_data = context.user_data.pop('awaiting_record_alias')
        try:
            if alias_data.get('prompt_message_id'):
                await context.bot.delete_message(chat_id=update.effective_chat.id, message_id=alias_data['prompt_message_id'])
        except Exception:
            pass

        config = load_config()
        zone_id = context.user_data.get('selected_zone_id')
        config.setdefault('record_aliases', {}).setdefault(zone_id, {})
        alias_key = f"{alias_data['record_type']}:{alias_data['record_name']}"

        if text == '-':
            config['record_aliases'][zone_id].pop(alias_key, None)
            temp_msg_text = get_text('messages.record_alias_removed_success', lang, record_name=escape_html(alias_data['record_name']))
        else:
            config['record_aliases'][zone_id][alias_key] = text
            temp_msg_text = get_text('messages.record_alias_set_success', lang, record_name=escape_html(alias_data['record_name']), alias=escape_html(text))

        save_config(config)
        temp_msg = await context.bot.send_message(update.effective_chat.id, temp_msg_text, parse_mode="HTML")
        await asyncio.sleep(2)
        try: await temp_msg.delete()
        except Exception: pass
        context.user_data.pop('all_records', None)
        await display_records_list(update, context)

    elif 'awaiting_zone_alias' in context.user_data:
        message_id_to_edit = context.user_data.pop('last_menu_message_id', None)
        alias_data = context.user_data.pop('awaiting_zone_alias')
        zone_id, zone_name = alias_data['zone_id'], alias_data['zone_name']

        config = load_config()
        config.setdefault('zone_aliases', {})

        if text == '-':
            config['zone_aliases'].pop(zone_id, None)
            temp_msg_text = get_text('messages.alias_removed_success', lang, zone_name=escape_html(zone_name))
        else:
            config['zone_aliases'][zone_id] = text
            temp_msg_text = get_text('messages.alias_set_success', lang, zone_name=escape_html(zone_name), alias=escape_html(text))

        save_config(config)
        temp_msg = await context.bot.send_message(update.effective_chat.id, temp_msg_text, parse_mode="HTML")
        await asyncio.sleep(3)
        try: await temp_msg.delete()
        except Exception: pass

        if message_id_to_edit:
            dummy_update = context.application.create_dummy_update(update, message_id_to_edit)
            await display_zones_list(dummy_update, context)

async def _handle_state_notification_recipient(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles adding new recipient IDs to a notification group."""
    lang = get_user_lang(context)
    text = update.message.text.strip()
    recipient_key = context.user_data.get('current_recipient_key')

    if not recipient_key:
        await update.message.reply_text(get_text('messages.session_expired_try_again', lang))
        return

    try:
        await update.message.delete()
        if context.user_data.get('last_menu_message_id'):
            await context.bot.delete_message(chat_id=update.effective_chat.id, message_id=context.user_data.pop('last_menu_message_id'))
    except error.BadRequest:
        pass

    new_member_ids = set()
    parts = [p.strip() for p in text.split(',') if p.strip()]
    for part in parts:
        try:
            new_member_ids.add(int(part))
        except ValueError:
            await update.message.reply_text(get_text('messages.invalid_recipient_id', lang, part=escape_html(part)), parse_mode="HTML")
            return

    if not new_member_ids:
        await update.message.reply_text(get_text('messages.no_valid_ids_entered', lang))
        return

    config = load_config()
    recipients_map = config.setdefault("notifications", {}).setdefault("recipients", {})
    current_members = set(recipients_map.get(recipient_key, []))
    current_members.update(new_member_ids)
    recipients_map[recipient_key] = sorted(list(current_members))
    save_config(config)

    context.user_data.pop('state', None)

    dummy_update = context.application.create_dummy_update(update, update.message.message_id, callback_data=f"notification_edit_recipients|{recipient_key}")
    await notification_edit_recipients_callback(dummy_update, context)

async def _handle_state_lb_ip_management(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles all text inputs for managing Load Balancer IP addresses/hostnames and weights."""
    lang = get_user_lang(context)
    state = context.user_data.get('state')
    text = update.message.text.strip()
    config = None
    try:
        await update.message.delete()
        if context.user_data.get('last_callback_query'):
            await context.user_data.pop('last_callback_query').message.delete()
    except Exception: pass

    try:
        policy_index = context.user_data['edit_policy_index']
        config = load_config()
        policy = config['load_balancer_policies'][policy_index]

        if state in ['awaiting_lb_new_ip', 'awaiting_lb_ip_address']:
            edit_index = context.user_data.get('lb_ip_action_index')

            if state == 'awaiting_lb_ip_address' and ',' in text:
                raise ValueError(get_text('errors.edit_one_item_at_a_time', lang, default="Please provide only one IP or Hostname when editing."))

            new_items_data = []
            entries = [entry.strip() for entry in text.split(',') if entry.strip()]
            for entry in entries:
                value, weight = entry.strip(), 1
                if ':' in entry:
                    parts = entry.split(':', 1)
                    value, weight_str = parts[0].strip(), parts[1].strip()
                    if not (weight_str.isdigit() and int(weight_str) >= 1): raise ValueError(get_text('messages.invalid_weight_positive', lang, ip=value))
                    weight = int(weight_str)

                item_type = "ip" if is_valid_ip(value) else "hostname"
                new_items_data.append({"type": item_type, "value": value, "weight": weight})

            if not new_items_data:
                raise ValueError(get_text('errors.no_valid_items_provided', lang, default="No valid items provided."))

            if edit_index is not None:
                old_item = policy['ips'][edit_index]
                newly_parsed_item = new_items_data[0]
                newly_parsed_item['enabled'] = old_item.get('enabled', True)
                if ':' not in text:
                    newly_parsed_item['weight'] = old_item.get('weight', 1)
                policy['ips'][edit_index] = newly_parsed_item
            else:
                for item in new_items_data:
                    item['enabled'] = True
                policy.setdefault('ips', []).extend(new_items_data)

        elif state == 'awaiting_lb_ip_weight':
            ip_index = context.user_data.get('lb_ip_action_index')
            if ip_index is None: raise KeyError(get_text('errors.cannot_edit_weight_no_index', lang, default="Cannot edit weight, index not found."))
            if not text.isdigit() or int(text) < 1: raise ValueError(get_text('errors.invalid_weight_input', lang, weight=text))
            policy['ips'][ip_index]['weight'] = int(text)

    except (IndexError, KeyError) as e:
        logger.error(f"Session error in LB IP management: {e}", exc_info=True)
        await context.bot.send_message(chat_id=update.effective_chat.id, text=get_text('messages.session_expired_error', lang))
        config = None
    except ValueError as e:
        logger.warning(f"Invalid user input in LB IP management: {e}")
        error_msg = await context.bot.send_message(chat_id=update.effective_chat.id, text=f"❌ {e}")
        await asyncio.sleep(4)
        try: await error_msg.delete()
        except Exception: pass
        config = None
    finally:
        if config:
            save_config(config)

        context.user_data.pop('state', None)
        context.user_data.pop('lb_ip_action_index', None)

        dummy_update = await _create_dummy_update_from_text(update, "lb_ip_list_menu")
        await lb_ip_list_menu(dummy_update, context, config_data=config)

async def _handle_state_admin_management(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles text input for adding a new bot admin."""
    lang = get_user_lang(context)
    text = update.message.text.strip()

    message_id_to_edit = context.user_data.pop('last_menu_message_id', None)
    context.user_data.pop('awaiting_admin_id_to_add', None)

    if not is_super_admin(update):
        await update.message.reply_text(get_text('messages.not_a_super_admin', lang))
        return

    try:
        await update.message.delete()
    except Exception:
        pass

    try:
        admin_id = int(text)
        config = load_config()
        config.setdefault("admins", [])
        if admin_id in config["admins"] or admin_id in SUPER_ADMIN_IDS:
            temp_msg_text = get_text('messages.admin_already_exists', lang)
        else:
            config["admins"].append(admin_id)
            save_config(config)
            temp_msg_text = get_text('messages.admin_added_success', lang, user_id=admin_id)
    except ValueError:
        if message_id_to_edit:
            error_text = f"{get_text('prompts.add_admin_prompt', lang)}\n\n❌ {get_text('messages.invalid_id_numeric', lang)}"
            await context.bot.edit_message_text(chat_id=update.effective_chat.id, message_id=message_id_to_edit, text=error_text)
            context.user_data.update({'awaiting_admin_id_to_add': True, 'last_menu_message_id': message_id_to_edit})
        else:
            await update.message.reply_text(get_text('messages.invalid_id_numeric', lang))
        return

    temp_msg = await context.bot.send_message(update.effective_chat.id, temp_msg_text, parse_mode="HTML")
    await asyncio.sleep(3)
    try: await temp_msg.delete()
    except Exception: pass

    if message_id_to_edit:
        dummy_update = context.application.create_dummy_update(update, message_id_to_edit)
        await user_management_menu_callback(dummy_update, context)

async def _handle_state_monitor_management(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles text input for adding and editing standalone monitors."""
    lang = get_user_lang(context)
    text = update.message.text.strip()

    try:
        await update.message.delete()
    except Exception:
        pass

    if 'monitor_add_step' in context.user_data:
        monitor_add_step = context.user_data['monitor_add_step']

        async def edit_previous_prompt(new_text, new_markup):
            if context.user_data.get('last_callback_query'):
                try:
                    await context.user_data['last_callback_query'].message.edit_text(new_text, reply_markup=new_markup, parse_mode="HTML")
                except Exception:
                    await context.bot.send_message(chat_id=update.effective_chat.id, text=new_text, reply_markup=new_markup, parse_mode="HTML")

        if monitor_add_step == 'ask_name':
            context.user_data['new_monitor_data']['monitor_name'] = text
            context.user_data['monitor_add_step'] = 'ask_ip'
            text_to_send = get_text('messages.wizard_name_saved', lang) + get_text('messages.monitor_ask_ip', lang)
            buttons = [[InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="monitors_menu")]]
            await edit_previous_prompt(text_to_send, InlineKeyboardMarkup(buttons))

        elif monitor_add_step == 'ask_ip':
            try:
                context.user_data['new_monitor_data']['ip'] = cidr_validate_address(text, load_config() or {})
            except (ValueError, TypeError):
                buttons = [[InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="monitors_menu")]]
                await edit_previous_prompt(get_text('messages.cidr_invalid', lang), InlineKeyboardMarkup(buttons))
                return
            context.user_data['monitor_add_step'] = 'ask_port'
            text_to_send = get_text('messages.monitor_ip_saved', lang) + get_text('messages.monitor_ask_port', lang)
            buttons = [[InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="monitors_menu")]]
            await edit_previous_prompt(text_to_send, InlineKeyboardMarkup(buttons))

        elif monitor_add_step == 'ask_port':
            if not text.isdigit() or not (1 <= int(text) <= 65535):
                error_text = get_text('messages.monitor_ask_port', lang) + f"\n\n<b>❌ {get_text('messages.monitor_invalid_port', lang)}</b>"
                buttons = [[InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="monitors_menu")]]
                await edit_previous_prompt(error_text, InlineKeyboardMarkup(buttons))
            else:
                context.user_data['new_monitor_data']['check_port'] = int(text)
                context.user_data['monitor_add_step'] = 'select_group'
                await monitor_step_ask_group(update, context)

    elif 'monitor_edit_step' in context.user_data:
        field = context.user_data.pop('monitor_edit_step')
        monitor_index = context.user_data.get('edit_monitor_index')
        if monitor_index is None:
            await update.message.reply_text(get_text('messages.session_expired_error', lang))
            return

        new_value = text.strip()

        if field == 'check_port':
            if not new_value.isdigit() or not (1 <= int(new_value) <= 65535):
                error_text = get_text('messages.monitor_ask_port_edit', lang) + f"\n\n<b>❌ {get_text('messages.monitor_invalid_port', lang)}</b>"
                buttons = [[InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"monitor_edit|{monitor_index}")]]
                if context.user_data.get('last_callback_query'):
                    await context.user_data['last_callback_query'].message.edit_text(error_text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")
                context.user_data['monitor_edit_step'] = field
                return
            value_to_save = int(new_value)
        elif field == 'ip':
            try:
                value_to_save = cidr_validate_address(new_value, load_config() or {}, monitor_index)
            except (ValueError, TypeError):
                context.user_data['monitor_edit_step'] = field
                await update.message.reply_text(get_text('messages.cidr_invalid', lang), parse_mode='HTML')
                return
        else:
            value_to_save = new_value

        config = load_config()
        old_ip = None
        try:
            if field == 'ip': old_ip = config['standalone_monitors'][monitor_index].get('ip')
            config['standalone_monitors'][monitor_index][field] = value_to_save
            save_config(config)
        except (IndexError, KeyError):
            await context.bot.send_message(chat_id=update.effective_chat.id, text=get_text('messages.internal_error', lang))
            return

        if field == 'ip' and old_ip and old_ip != value_to_save:
            buttons = [
                [InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=f"monitor_purge_logs|{old_ip}")],
                [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"monitor_edit|{monitor_index}")]
            ]
            text_to_send = get_text('messages.monitor_ask_purge_logs', lang, old_ip=escape_html(old_ip))
            if context.user_data.get('last_callback_query'):
                await context.user_data['last_callback_query'].message.edit_text(text_to_send, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")
        else:
            temp_msg = await context.bot.send_message(chat_id=update.effective_chat.id, text=get_text('messages.value_updated_success', lang))
            await asyncio.sleep(2)
            await temp_msg.delete()

            if context.user_data.get('last_callback_query'):
                await context.user_data.pop('last_callback_query').message.delete()
            callback_data_for_menu = f"monitor_edit|{monitor_index}"
            dummy_update = context.application.create_dummy_update(update, update.message.message_id, callback_data=callback_data_for_menu)
            await monitor_edit_menu_callback(dummy_update, context)

async def _handle_state_record_management(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles all text inputs related to adding, editing, and bulk-modifying DNS records."""
    lang = get_user_lang(context)
    text = update.message.text.strip()

    if "add_step" in context.user_data:
        step = context.user_data["add_step"]
        zone_name = context.user_data.get('selected_zone_name', 'your_domain.com')
        if step == "name":
            new_name = zone_name if text.strip() == "@" else f"{text.strip()}.{zone_name}"
            all_records = context.user_data.get('all_records', [])
            existing_record = next((r for r in all_records if r['name'].lower() == new_name.lower()), None)
            if existing_record:
                context.user_data.pop("add_step", None)
                buttons = [[InlineKeyboardButton(get_text('buttons.try_another_name', lang), callback_data="add_retry_name")],
                           [InlineKeyboardButton(get_text('buttons.edit_value', lang), callback_data=f"edit|{existing_record['id']}")],
                           [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="back_to_records_list")]]
                await send_or_edit(update, context, get_text('messages.subdomain_exists', lang), InlineKeyboardMarkup(buttons))
            else:
                context.user_data["new_name"] = new_name
                context.user_data["add_step"] = "content"
                prompt_text_key = 'prompts.enter_ip' if context.user_data.get("new_type") in ['A', 'AAAA'] else 'prompts.enter_content'
                await send_or_edit(update, context, get_text(prompt_text_key, lang, name=escape_html(text.strip())), parse_mode="HTML")
        elif step == "content":
            context.user_data["new_content"] = text
            context.user_data.pop("add_step")
            kb = [[InlineKeyboardButton("DNS Only", callback_data="add_proxied|false")], [InlineKeyboardButton("Proxied", callback_data="add_proxied|true")]]
            await send_or_edit(update, context, get_text('prompts.choose_proxy', lang), InlineKeyboardMarkup(kb))

    elif "edit" in context.user_data:
        data = context.user_data.pop("edit")
        record_id = data["id"]
        context.user_data["confirm"] = {"id": record_id, "type": data["type"], "name": data["name"], "old": data["old"], "new": text}
        context.user_data['last_text_update'] = update
        kb = [[InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data="confirm_change")],
              [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"select|{record_id}")]]
        safe_old, safe_new = escape_html(data['old']), escape_html(text)
        try:
            await update.message.delete()
            if context.user_data.get('last_callback_query'):
                 await context.user_data.pop('last_callback_query').message.delete()
        except Exception: pass
        await context.bot.send_message(chat_id=update.effective_chat.id, text=f"🔄 <code>{safe_old}</code> ➡️ <code>{safe_new}</code>", reply_markup=InlineKeyboardMarkup(kb), parse_mode="HTML")

    elif 'change_type_data' in context.user_data:
        data = context.user_data.pop('change_type_data')
        rid = data['rid']
        new_type = data['new_type']
        new_content = text

        record = context.user_data.get("records", {}).get(rid)
        if not record:
            await send_or_edit(update, context, get_text('messages.internal_error', lang))
            return

        proxied = record.get('proxied', False)
        if new_type not in ['A', 'AAAA', 'CNAME']:
            proxied = False

        token = get_current_token(context)
        zone_id = context.user_data.get('selected_zone_id')
        provider = get_current_provider(context)
        updated_record = dict(record)
        updated_record["type"] = new_type
        updated_record["content"] = new_content
        updated_record["proxied"] = proxied

        res = await update_provider_record(provider, token, zone_id, updated_record, new_content)

        if res.get("success"):
            temp_msg = await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=get_text('messages.record_updated_successfully', lang, record_name=escape_html(record['name'])),
                parse_mode="HTML"
            )

            context.user_data.pop('all_records', None)
            context.user_data.pop('records_list_cache', None)

            await asyncio.sleep(2)
            try: await temp_msg.delete()
            except Exception: pass

            context.user_data['selected_record_id_for_view'] = rid

            all_records = await get_provider_dns_records(get_current_provider(context), token, zone_id)
            if all_records is not None:
                context.user_data['all_records'] = all_records
                context.user_data["records"] = {r['id']: r for r in all_records}

            await select_callback(update, context, force_new_message=True)
        else:
            error_msg = res.get('errors', [{}])[0].get('message', 'Unknown error')
            await send_or_edit(update, context, get_text('messages.error_updating_record', lang, error=error_msg))

    elif context.user_data.get('is_bulk_ip_change'):
        selected_ids = context.user_data.get('selected_records', [])
        context.user_data.pop('is_bulk_ip_change')
        context.user_data['bulk_ip_confirm_details'] = {'new_ip': text, 'record_ids': selected_ids}
        kb = [[InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data="bulk_change_ip_execute")],
              [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="bulk_cancel")]]
        await send_or_edit(update, context, get_text('messages.bulk_confirm_change_ip', lang, count=len(selected_ids), new_ip=text), InlineKeyboardMarkup(kb))

async def _handle_state_awaiting_clone_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles user input for a new policy clone name."""
    lang = get_user_lang(context)
    text = update.message.text.strip()

    try:
        if 'clone_start_message_id' in context.user_data:
            await context.bot.delete_message(chat_id=update.effective_chat.id, message_id=context.user_data.pop('clone_start_message_id'))
        await update.message.delete()
    except Exception:
        pass

    try:
        new_name = text
        clone_info = context.user_data.pop('clone_info')
        policy_type = clone_info['type']
        policy_index = clone_info['index']

        config = load_config()

        all_names = [p.get('policy_name') for p in config.get('failover_policies', [])] + \
                    [p.get('policy_name') for p in config.get('load_balancer_policies', [])]

        if new_name in all_names:
            back_callback = f"{policy_type}_policy_view|{policy_index}"
            buttons = [[InlineKeyboardButton(get_text('buttons.cancel', lang), callback_data=back_callback)]]
            error_text = f"{get_text('prompts.enter_clone_name', lang)}\n\n<b>{get_text('messages.clone_name_exists', lang)}</b>"
            error_msg = await update.effective_chat.send_message(error_text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

            context.user_data['clone_info'] = clone_info
            context.user_data['state'] = 'awaiting_clone_name'
            context.user_data['clone_start_message_id'] = error_msg.message_id
            return

        policy_list_key = "load_balancer_policies" if policy_type == 'lb' else "failover_policies"
        original_policy = config[policy_list_key][policy_position(config, policy_type, policy_index)]
        cloned_policy = copy.deepcopy(original_policy)

        original_name = cloned_policy.get('policy_name', 'N/A')
        cloned_policy['policy_name'] = new_name
        cloned_policy['enabled'] = False
        for key in ('policy_id', 'pending_primary_change', 'dns_retry'):
            cloned_policy.pop(key, None)

        config[policy_list_key].append(cloned_policy)
        save_config(config)

        context.user_data.pop('state', None)

        success_text = get_text('messages.clone_success', lang, original_name=escape_html(original_name), new_name=escape_html(new_name))
        back_callback = "settings_lb_policies" if policy_type == 'lb' else "settings_failover_policies"
        buttons = [[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=back_callback)]]

        await update.effective_chat.send_message(success_text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

    except (IndexError, KeyError):
        await update.message.reply_text(get_text('messages.session_expired_error', lang))

async def _handle_state_add_policy_steps(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles all text inputs for the multi-step process of adding a new policy."""
    lang = get_user_lang(context)
    text = update.message.text.strip()

    step = context.user_data['add_policy_step']
    data = context.user_data['new_policy_data']
    policy_type = context.user_data.get('add_policy_type')

    if policy_type == 'failover':
        if step == 'name':
            data['policy_name'] = text
            context.user_data['add_policy_step'] = 'account_nickname'
            buttons = get_dns_accounts_for_buttons('failover_policy_set_account')
            await send_or_edit(update, context, get_text('prompts.choose_cf_account', lang), InlineKeyboardMarkup(buttons))

        elif step == 'primary_ip':
            if not is_valid_ip(text):
                await send_or_edit(update, context, get_text('messages.invalid_ip', lang))
                return
            data['primary_ip'] = text
            context.user_data['add_policy_step'] = 'backup_ips'
            await send_or_edit(update, context, get_text('prompts.enter_backup_ip', lang))

        elif step == 'backup_ips':
            ips = [ip.strip() for ip in text.split(',') if ip.strip() and is_valid_ip(ip.strip())]
            if not ips:
                await send_or_edit(update, context, get_text('messages.invalid_ip', lang))
                return
            data['backup_ips'] = ips
            context.user_data['add_policy_step'] = 'check_port'
            await send_or_edit(update, context, get_text('prompts.enter_check_port', lang))

        elif step == 'check_port':
            if not text.isdigit() or not (1 <= int(text) <= 65535):
                await send_or_edit(update, context, get_text('messages.invalid_port', lang))
                return
            data['check_port'] = int(text)
            context.user_data['add_policy_step'] = 'failover_minutes'
            await send_or_edit(update, context, get_text('prompts.enter_failover_minutes', lang))

        elif step == 'failover_minutes':
            if not text.replace('.', '', 1).isdigit() or float(text) <= 0:
                await send_or_edit(update, context, get_text('messages.invalid_number', lang))
                return
            data['failover_minutes'] = float(text)
            context.user_data['add_policy_step'] = 'record_names'
            text_to_send = get_text('prompts.continue_to_record_selection', lang)
            buttons = [[InlineKeyboardButton(get_text('buttons.select_records', lang), callback_data="add_policy_failover_select_records")]]
            await send_or_edit(update, context, text_to_send, reply_markup=InlineKeyboardMarkup(buttons))

    elif policy_type == 'lb':
        if step == 'name':
            data['policy_name'] = text
            context.user_data['add_policy_step'] = 'account_nickname'
            buttons = get_dns_accounts_for_buttons('lb_policy_set_account')
            await send_or_edit(update, context, get_text('prompts.choose_cf_account', lang), InlineKeyboardMarkup(buttons))

        elif step == 'ips':
            new_items_data = []
            ip_entries = [entry.strip() for entry in text.split(',') if entry.strip()]
            for entry in ip_entries:
                value, weight = (entry.strip(), 1)
                if ':' in entry:
                    parts = entry.split(':', 1)
                    value, weight_str = parts[0].strip(), parts[1].strip()
                    if not weight_str.isdigit() or int(weight_str) < 1:
                        await send_or_edit(update, context, get_text('messages.invalid_weight_positive', lang, ip=value)); return
                    weight = int(weight_str)

                item_type = "ip" if is_valid_ip(value) else "hostname"
                if item_type == "hostname" and '.' not in value:
                    await send_or_edit(update, context, get_text('errors.invalid_hostname', lang, value=value, default=f'Invalid hostname: {value}')); return

                new_items_data.append({"type": item_type, "value": value, "weight": weight, "enabled": True})

            if not new_items_data:
                await send_or_edit(update, context, get_text('messages.bulk_no_selection', lang)); return

            data['ips'] = new_items_data
            context.user_data['add_policy_step'] = 'rotation_interval_hours'
            await send_or_edit(update, context, get_text('prompts.enter_lb_interval', lang))

        elif step == 'rotation_interval_hours':
            parts = [p.strip() for p in text.split(',')]
            try:
                if len(parts) == 1 and float(parts[0]) > 0: data.update({'rotation_min_hours': float(parts[0]), 'rotation_max_hours': float(parts[0])})
                elif len(parts) == 2 and float(parts[0]) > 0 and float(parts[1]) >= float(parts[0]): data.update({'rotation_min_hours': float(parts[0]), 'rotation_max_hours': float(parts[1])})
                else: raise ValueError()
            except (ValueError, IndexError): await send_or_edit(update, context, get_text('messages.invalid_number_range', lang)); return
            context.user_data['add_policy_step'] = 'check_port'
            await send_or_edit(update, context, get_text('prompts.enter_check_port', lang))

        elif step == 'check_port':
            if not text.isdigit() or not (1 <= int(text) <= 65535):
                await send_or_edit(update, context, get_text('messages.invalid_port', lang))
                return
            data['check_port'] = int(text)

            context.user_data['add_policy_step'] = 'record_names'

            text_to_send = get_text('prompts.continue_to_record_selection', lang, default="Great! Now, press the button below to select the records this policy will apply to.")
            buttons = [[InlineKeyboardButton(get_text('buttons.select_records', lang, default="Select Records"), callback_data="add_policy_lb_select_records")]]

            await send_or_edit(update, context, text_to_send, reply_markup=InlineKeyboardMarkup(buttons))

async def _handle_state_edit_policy_field(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles text input for editing a specific field of a policy."""
    lang = get_user_lang(context)
    text = update.message.text.strip()

    field = context.user_data.pop('edit_policy_field')
    policy_type = context.user_data.get('editing_policy_type')
    policy_index = context.user_data.get('edit_policy_index')

    if (policy_index is None or not policy_type or context.user_data.get('edit_field_policy_id')
            != context.user_data.get('edit_policy_id')):
        await send_or_edit(update, context, get_text('messages.session_expired_error', lang))
        return

    try:
        value_to_save = None

        if field == 'ips' and policy_type == 'lb':
            new_ips_data = []
            ip_entries = [entry.strip() for entry in text.split(',') if entry.strip()]
            for entry in ip_entries:
                ip, weight = entry.strip(), 1
                if ':' in entry:
                    parts = entry.split(':', 1)
                    ip, weight_str = parts[0].strip(), parts[1].strip()
                    if not weight_str.isdigit() or int(weight_str) < 1:
                        raise ValueError(get_text('messages.invalid_weight_positive', lang, ip=ip))
                    weight = int(weight_str)
                if not is_valid_ip(ip):
                    raise ValueError(get_text('messages.invalid_ip', lang))
                new_ips_data.append({"ip": ip, "weight": weight})
            if not new_ips_data:
                raise ValueError(get_text('messages.bulk_no_selection', lang))
            value_to_save = new_ips_data

        elif field == 'rotation_interval_range':
            parts = [p.strip() for p in text.split(',') if p.strip()]
            min_h, max_h = 0, 0
            if len(parts) == 1 and float(parts[0]) > 0:
                min_h = max_h = float(parts[0])
            elif len(parts) == 2 and float(parts[0]) > 0 and float(parts[1]) >= float(parts[0]):
                min_h, max_h = float(parts[0]), float(parts[1])
            else:
                raise ValueError(get_text('messages.invalid_number_range', lang))

            config = load_config()
            policy = config['load_balancer_policies'][policy_index]
            if policy.get('policy_id') != context.user_data.get('edit_policy_id'):
                await send_or_edit(update, context, get_text('messages.session_expired_error', lang))
                return
            policy_name = policy.get('policy_name')
            policy.update({'rotation_min_hours': min_h, 'rotation_max_hours': max_h})
            save_config(config)

            if policy_name and 'health_status' in context.bot_data and policy['policy_id'] in context.bot_data['health_status']:
                context.bot_data['health_status'][policy['policy_id']].pop('lb_next_rotation_time', None)
                logger.info(f"Reset 'lb_next_rotation_time' for policy '{policy_name}' due to interval change.")

            await send_or_edit(update, context, get_text('messages.policy_field_updated', lang, field=get_text('field_names.rotation_interval_hours', lang)))
            await lb_policy_view_callback(update, context, force_new_message=True)
            return

        elif field == 'backup_ips':
            ips = [ip.strip() for ip in text.split(',') if ip.strip()]
            if not ips or not all(is_valid_ip(ip) for ip in ips):
                raise ValueError(get_text('messages.invalid_ip', lang))
            value_to_save = ips

        elif field == 'primary_ip':
             if not is_valid_ip(text):
                 raise ValueError(get_text('messages.invalid_ip', lang))
             value_to_save = text

        elif field == 'check_port':
            if not text.isdigit() or not (1 <= int(text) <= 65535):
                raise ValueError(get_text('messages.invalid_port', lang))
            value_to_save = int(text)

        elif field in ['failover_minutes', 'failback_minutes']:
             if not text.replace('.', '', 1).isdigit() or float(text) <= 0:
                 raise ValueError(get_text('messages.invalid_number', lang))
             value_to_save = float(text)

        else:
            value_to_save = text

        config = load_config()
        policy_list_key = 'load_balancer_policies' if policy_type == 'lb' else 'failover_policies'
        policy_to_update = config[policy_list_key][policy_index]
        if policy_to_update.get('policy_id') != context.user_data.get('edit_policy_id'):
            await send_or_edit(update, context, get_text('messages.session_expired_error', lang))
            return
        old_value = policy_to_update.get(field)
        if field == 'policy_name' and old_value != value_to_save:
            if any(p.get('policy_name') == value_to_save for key in ('failover_policies', 'load_balancer_policies')
                   for p in config.get(key, [])):
                raise ValueError(get_text('messages.clone_name_exists', lang))
            recipients = config.get('notifications', {}).get('recipients', {})
            old_key = f'__policy__{old_value}'
            if old_key in recipients:
                recipients[f'__policy__{value_to_save}'] = recipients.pop(old_key)
        policy_to_update[field] = value_to_save

        if field in ('check_port', 'backup_ips', 'primary_ip') and old_value != value_to_save:
            reset_policy_health_status(context, policy_to_update['policy_id'])
        if policy_type == 'failover' and field == 'primary_ip' and old_value != value_to_save:
            policy_to_update.pop('dns_retry', None)
            existing_pending = policy_to_update.get('pending_primary_change') or {}
            policy_to_update['pending_primary_change'] = {
                "from_ip": existing_pending.get('from_ip', old_value),
                "to_ip": value_to_save,
                "revision": secrets.token_hex(8),
                "changed_at": datetime.now().isoformat(),
                "requires_failback": False,
            }
        save_config(config)

        if policy_type == 'failover' and field == 'primary_ip' and old_value != value_to_save:
            policy_name = policy_to_update.get('policy_name', 'Unnamed')
            logger.info(
                f"Primary IP for policy '{policy_name}' changed from '{old_value}' "
                f"to '{value_to_save}'. DNS sync is pending until the next valid health check."
            )

        field_name = get_text(f'field_names.{field}', lang)
        await send_or_edit(update, context, get_text('messages.policy_field_updated', lang, field=field_name))

        view_callback = lb_policy_view_callback if policy_type == 'lb' else failover_policy_view_callback
        await view_callback(update, context, force_new_message=True)

    except (ValueError, IndexError) as e:
        context.user_data['edit_policy_field'] = field
        await send_or_edit(update, context, f"❌ {e}")
        return

async def _handle_state_group_add_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles the input for a new monitoring group name."""
    lang = get_user_lang(context)
    text = update.message.text.strip()

    group_name = text
    config = load_config()
    if group_name in config.get("monitoring_groups", {}):
        error_text = get_text('messages.group_add_prompt_name', lang) + f"\n\n<b>❌ {get_text('messages.group_name_exists', lang)}</b>"
        if context.user_data.get('last_callback_query'):
            await context.user_data['last_callback_query'].message.edit_text(error_text, parse_mode="HTML")
        return

    context.user_data.update({'new_group_name': group_name, 'editing_policy_type': 'group', 'policy_selected_nodes': []})
    context.user_data.pop('group_add_step')
    try: await update.message.delete()
    except Exception: pass
    if context.user_data.get('last_callback_query'): await context.user_data.pop('last_callback_query').message.delete()
    await display_countries_for_selection(update, context, page=0)

async def _handle_state_awaiting_threshold(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles the input for the monitoring threshold value."""
    lang = get_user_lang(context)
    text = update.message.text.strip()

    if not text.isdigit() or int(text) < 1:
        await send_or_edit(update, context, get_text('messages.threshold_invalid_message', lang))
        return

    threshold = int(text)
    selected_nodes = context.user_data.get('policy_selected_nodes', [])

    if not selected_nodes:
        await send_or_edit(update, context, "No monitoring locations were selected. The process has been cancelled.")
        for key in ['awaiting_threshold', 'editing_policy_type', 'edit_policy_index', 'monitoring_type', 'policy_selected_nodes', 'is_wizard_manual_setup', 'new_group_name']:
            context.user_data.pop(key, None)
        return

    if threshold > len(selected_nodes):
        error_text = get_text('messages.nodes_updated_message', lang, count=len(selected_nodes), monitoring_type='selected') + \
                     f"\n\n<b>❌ {get_text('messages.threshold_too_high_message', lang, threshold=threshold, count=len(selected_nodes))}</b>"
        await send_or_edit(update, context, error_text, parse_mode="HTML")
        context.user_data['awaiting_threshold'] = True
        return

    context.user_data.pop('awaiting_threshold')
    config = load_config()

    if context.user_data.get('editing_policy_type') == 'group':
        group_name = context.user_data.pop('new_group_name')
        config.setdefault("monitoring_groups", {})[group_name] = {"nodes": selected_nodes, "threshold": threshold}
        save_config(config)

        for key in ['editing_policy_type', 'policy_selected_nodes', 'last_callback_query']:
            context.user_data.pop(key, None)

        success_text = get_text('messages.group_created_success', lang, group_name=escape_html(group_name))
        buttons = [[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="groups_menu")]]
        await send_or_edit(update, context, success_text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

    else:
        is_wizard_flow = context.user_data.pop('is_wizard_manual_setup', False)
        policy_type = context.user_data.get('editing_policy_type')
        policy_index = context.user_data.get('edit_policy_index')
        monitoring_type = context.user_data.get('monitoring_type')

        policy = find_policy(config, context.user_data.get('edit_policy_id'))
        if not policy:
            await send_or_edit(update, context, get_text('messages.session_expired_error', lang))
            return
        group = f"manual_{secrets.token_hex(4)}"
        config.setdefault('monitoring_groups', {})[group] = {'nodes': selected_nodes, 'threshold': threshold}
        if policy_type == 'lb':
            policy['monitoring_group'] = group
            policy.pop('monitoring_nodes', None)
            policy.pop('threshold', None)
        else:
            for role in (('primary', 'backup') if is_wizard_flow else (monitoring_type,)):
                policy[role + '_monitoring_group'] = group
                policy.pop(role + '_monitoring_nodes', None)
                policy.pop(role + '_threshold', None)
        policy_index = policy['policy_id']
        save_config(config)

        for key in ['editing_policy_type', 'edit_policy_index', 'monitoring_type', 'policy_selected_nodes']:
            context.user_data.pop(key, None)

        if is_wizard_flow:
            policy_data = context.user_data.pop('wizard_data', {})
            text_msg = get_text('messages.wizard_rule_created', lang,
                            type_display="Failover" if policy_type == 'failover' else "Load Balancer",
                            policy_name=escape_html(policy_data.get('policy_name', 'N/A')))
            buttons = [[InlineKeyboardButton(get_text('buttons.settings', lang), callback_data="go_to_settings")]]
            await send_or_edit(update, context, text_msg, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")
        else:
            type_text = get_text(f'messages.monitoring_type_{monitoring_type}', lang)
            success_text = get_text('messages.threshold_updated_message', lang, monitoring_type=type_text, threshold=threshold)
            back_callback = f"lb_policy_edit|{policy_index}" if policy_type == 'lb' else f"failover_policy_edit|{policy_index}"
            buttons = [[InlineKeyboardButton(get_text('buttons.back_to_edit_menu_button', lang), callback_data=back_callback)]]
            await send_or_edit(update, context, success_text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

async def _handle_state_searching(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles text input for searching records by name or IP."""
    text = update.message.text.strip()

    if context.user_data.get('is_searching'):
        context.user_data.pop('is_searching')
        context.user_data.pop('search_ip_query', None)
        context.user_data['search_query'] = text

        if not context.user_data.get('selected_zone_id'):
            context.user_data['pending_global_search'] = True
            await display_account_list(update, context, force_new_message=True)
            return

        context.user_data['records_in_view'] = [
            r for r in context.user_data.get('all_records', [])
            if text.lower() in str(r.get('name', '')).lower()
        ]
        await display_records_list(update, context)

    elif context.user_data.get('is_searching_ip'):
        context.user_data.pop('is_searching_ip')
        context.user_data.pop('search_query', None)
        context.user_data['search_ip_query'] = text

        if not context.user_data.get('selected_zone_id'):
            context.user_data['pending_global_search'] = True
            await display_account_list(update, context, force_new_message=True)
            return

        context.user_data['records_in_view'] = [
            r for r in context.user_data.get('all_records', [])
            if str(r.get('content', '')).strip() == text
        ]
        await display_records_list(update, context)

async def _handle_state_change_record_type(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles the final step of changing a record's type."""
    lang = get_user_lang(context)
    text = update.message.text.strip()

    data = context.user_data.pop('change_type_data')
    rid = data['rid']
    new_type = data['new_type']
    new_content = text

    record = context.user_data.get("records", {}).get(rid)
    if not record:
        await send_or_edit(update, context, get_text('messages.internal_error', lang))
        return

    proxied = record.get('proxied', False)
    if new_type not in ['A', 'AAAA', 'CNAME']:
        proxied = False

    token = get_current_token(context)
    zone_id = context.user_data.get('selected_zone_id')
    provider = get_current_provider(context)
    updated_record = dict(record)
    updated_record["type"] = new_type
    updated_record["content"] = new_content
    updated_record["proxied"] = proxied

    res = await update_provider_record(provider, token, zone_id, updated_record, new_content)

    if res.get("success"):
        temp_msg = await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=get_text('messages.record_updated_successfully', lang, record_name=escape_html(record['name'])),
            parse_mode="HTML"
        )

        context.user_data.pop('all_records', None)
        context.user_data.pop('records_list_cache', None)

        await asyncio.sleep(2)
        try: await temp_msg.delete()
        except Exception: pass

        context.user_data['selected_record_id_for_view'] = rid

        all_records = await get_provider_dns_records(get_current_provider(context), token, zone_id)
        if all_records is not None:
            context.user_data['all_records'] = all_records
            context.user_data["records"] = {r['id']: r for r in all_records}

        await select_callback(update, context, force_new_message=True)
    else:
        error_msg = res.get('errors', [{}])[0].get('message', 'Unknown error')
        await send_or_edit(update, context, get_text('messages.error_updating_record', lang, error=error_msg))

async def _handle_state_edit_record_value(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles the input for editing a record's value."""
    lang = get_user_lang(context)
    text = update.message.text.strip()

    data = context.user_data.pop("edit")
    record_id = data["id"]
    context.user_data["confirm"] = {"id": record_id, "type": data["type"], "name": data["name"], "old": data["old"], "new": text}
    context.user_data['last_text_update'] = update
    kb = [[InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data="confirm_change")],
          [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"select|{record_id}")]]
    safe_old, safe_new = escape_html(data['old']), escape_html(text)
    try:
        await update.message.delete()
        if context.user_data.get('last_callback_query'):
             await context.user_data.pop('last_callback_query').message.delete()
    except Exception: pass
    await context.bot.send_message(chat_id=update.effective_chat.id, text=f"🔄 <code>{safe_old}</code> ➡️ <code>{safe_new}</code>", reply_markup=InlineKeyboardMarkup(kb), parse_mode="HTML")

async def _create_dummy_update_from_text(update: Update, callback_data: str):
    """Creates a dummy Update object with a CallbackQuery from a text message."""
    async def dummy_answer(*args, **kwargs): return True
    message_obj = update.message if hasattr(update, 'message') and update.message else update.callback_query.message

    dummy_query = type('obj', (object,), {
        'data': callback_data, 'answer': dummy_answer,
        'message': message_obj, 'is_dummy': True
    })
    return type('obj', (object,), {
        'callback_query': dummy_query, 'effective_user': update.effective_user,
        'effective_chat': update.effective_chat
    })

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Handles all non-command text messages by dispatching to the appropriate state handler.
    """
    if not is_admin(update):
        return

    state = context.user_data.get('state')

    if state == 'awaiting_cidr_setting':
        await _handle_state_cidr_setting(update, context)
        return

    elif 'add_policy_step' in context.user_data:
        await _handle_state_add_policy_steps(update, context)
        return

    elif 'edit_policy_field' in context.user_data:
        await _handle_state_edit_policy_field(update, context)
        return

    elif state in ['awaiting_lb_ip_address', 'awaiting_lb_ip_weight', 'awaiting_lb_new_ip']:
        await _handle_state_lb_ip_management(update, context)
        return

    elif 'wizard_step' in context.user_data:
        await _handle_state_wizard_steps(update, context)
        return

    elif 'monitor_add_step' in context.user_data or 'monitor_edit_step' in context.user_data:
        await _handle_state_monitor_management(update, context)
        return

    elif context.user_data.get('awaiting_threshold'):
        await _handle_state_awaiting_threshold(update, context)
        return

    elif context.user_data.get('group_add_step') == 'ask_name':
        await _handle_state_group_add_name(update, context)
        return

    elif state == 'awaiting_clone_name':
        await _handle_state_awaiting_clone_name(update, context)
        return

    elif state == 'awaiting_notification_recipient':
        await _handle_state_notification_recipient(update, context)
        return

    elif state == 'awaiting_hcloud_search':
        await _handle_state_hcloud_search(update, context)
        return

    elif state == 'awaiting_hcloud_create_server':
        await _handle_state_hcloud_create_server(update, context)
        return

    elif state == 'awaiting_hcloud_create_server_name':
        await _handle_state_hcloud_create_server_name(update, context)
        return

    elif state == 'awaiting_hcloud_rename_server':
        await _handle_state_hcloud_rename_server(update, context)
        return

    elif 'awaiting_record_alias' in context.user_data or 'awaiting_zone_alias' in context.user_data:
        await _handle_state_aliases(update, context)
        return

    elif context.user_data.get('awaiting_admin_id_to_add'):
        await _handle_state_admin_management(update, context)
        return

    elif 'add_step' in context.user_data or context.user_data.get('is_bulk_ip_change'):
        await _handle_state_record_management(update, context)
        return

    elif 'change_type_data' in context.user_data:
        await _handle_state_change_record_type(update, context)
        return

    elif parse_health_interval_input(update.message.text.strip()) is not None and context.user_data.get('last_health_interval_prompt'):
        await _handle_state_health_interval(update, context)
        return

    elif "edit" in context.user_data:
        await _handle_state_edit_record_value(update, context)
        return

    elif context.user_data.get('is_searching') or context.user_data.get('is_searching_ip'):
        await _handle_state_searching(update, context)
        return

    else:
        logger.warning(
            f"User {update.effective_user.id} sent text '{update.message.text.strip()}' but no active state was found to handle it."
        )

async def zones_page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles pagination for the zones list."""
    query = update.callback_query
    await query.answer()
    page = int(query.data.split('|')[1])
    await display_zones_list(update, context, page=page)

async def select_account_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    provider, nickname = parse_provider_account_callback(query.data)

    preserve_keys = ['language']
    if context.user_data.get('search_query') or context.user_data.get('search_ip_query') or context.user_data.get('pending_global_search'):
        preserve_keys.extend(['search_query', 'search_ip_query', 'pending_global_search'])

    clear_state(context, preserve=preserve_keys)
    context.user_data['selected_provider'] = provider
    context.user_data['selected_account_nickname'] = nickname
    await display_zones_list(update, context, page=0)

async def back_to_accounts_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    clear_state(context, preserve=[])
    await display_account_list(update, context)

async def refresh_list_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop('records_list_cache', None)
    context.user_data.pop('all_records', None)
    context.user_data.pop('records_in_view', None)
    context.user_data.pop('search_query', None)
    context.user_data.pop('search_ip_query', None)
    await display_records_list(update, context)

async def select_zone_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    zone_id = query.data.split('|')[1]
    all_zones = context.user_data.get('all_zones', {})
    zone = all_zones.get(zone_id)
    if not zone:
        await query.edit_message_text("Error: Zone not found."); return

    preserve_keys = ['language', 'selected_provider', 'selected_account_nickname', 'all_zones']
    if context.user_data.get('search_query') or context.user_data.get('search_ip_query') or context.user_data.get('pending_global_search'):
        preserve_keys.extend(['search_query', 'search_ip_query', 'pending_global_search'])

    clear_state(context, preserve=preserve_keys)
    context.user_data['selected_zone_id'] = zone_id
    context.user_data['selected_zone_name'] = zone['name']
    await display_records_list(update, context)

async def back_to_zones_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    clear_state(context, preserve=['language', 'selected_provider', 'selected_account_nickname'])
    await display_zones_list(update, context, page=0)

async def back_to_records_list_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    current_page = context.user_data.get('current_page', 0)
    preserve_keys = ['language', 'selected_provider', 'selected_account_nickname', 'all_zones', 'selected_zone_id', 'selected_zone_name', 'all_records', 'records']
    clear_state(context, preserve=preserve_keys)
    await display_records_list(update, context, page=current_page)

async def list_page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE): await display_records_list(update, context, page=int(update.callback_query.data.split('|')[1]))

async def select_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, force_new_message: bool = False):
    lang = get_user_lang(context)
    query = update.callback_query

    rid = None
    if query and not getattr(query, 'is_dummy', False):
        rid = query.data.split('|')[1]
    elif 'selected_record_id_for_view' in context.user_data:
        rid = context.user_data.pop('selected_record_id_for_view')

    if not rid:
        await send_or_edit(update, context, get_text('messages.session_expired_error', lang), force_new_message=force_new_message)
        return

    if "records" not in context.user_data:
        token = get_current_token(context)
        zone_id = context.user_data.get('selected_zone_id')
        if token and zone_id:
            all_records = await get_provider_dns_records(get_current_provider(context), token, zone_id)
            if all_records is not None:
                context.user_data['all_records'] = all_records
                context.user_data["records"] = {r['id']: r for r in all_records}

    record = context.user_data.get("records", {}).get(rid)
    if not record:
        await send_or_edit(update, context, get_text('messages.no_records_found', lang), force_new_message=force_new_message)
        return

    proxy_text = get_text('messages.proxy_status_active', lang) if record.get('proxied') else get_text('messages.proxy_status_inactive', lang)

    config = load_config()
    zone_id = context.user_data.get('selected_zone_id')
    alias_key = f"{record['type']}:{record['name']}"
    alias = config.get('record_aliases', {}).get(zone_id, {}).get(alias_key)

    if alias:
        text = get_text('messages.record_details_with_alias', lang,
                        alias=escape_html(alias),
                        type=record['type'],
                        name=escape_html(record['name']),
                        content=escape_html(record['content']),
                        proxy_status=proxy_text)
    else:
        text = get_text('messages.record_details', lang,
                        type=record['type'],
                        name=escape_html(record['name']),
                        content=escape_html(record['content']),
                        proxy_status=proxy_text)

    kb = [
        [InlineKeyboardButton(get_text('buttons.edit_value', lang), callback_data=f"edit|{rid}")],
        [InlineKeyboardButton(get_text('buttons.set_record_alias', lang), callback_data=f"set_record_alias_start|{rid}")],
        [InlineKeyboardButton(get_text('buttons.change_type', lang), callback_data=f"change_type|{rid}")],
        [InlineKeyboardButton(get_text('buttons.move_record', lang), callback_data=f"move_record_start|{rid}")],
        [InlineKeyboardButton(get_text('buttons.toggle_proxy', lang), callback_data=f"toggle_proxy|{rid}")],
        [InlineKeyboardButton(get_text('buttons.delete', lang), callback_data=f"delete|{rid}")],
        [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="back_to_records_list")]
    ]

    await send_or_edit(update, context, text, InlineKeyboardMarkup(kb), force_new_message=force_new_message)

async def move_record_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts the record move/copy process."""
    query = update.callback_query
    await query.answer()

    rid = query.data.split('|')[1]
    context.user_data['move_record_rid'] = rid

    provider = get_current_provider(context)
    accounts = ARVAN_ACCOUNTS if provider == 'arvan' else CF_ACCOUNTS
    if len(accounts) > 1:
        lang = get_user_lang(context)
        buttons = [[InlineKeyboardButton(nickname, callback_data=f"move_select_dest_account|{nickname}")] for nickname in accounts.keys()]
        buttons.append([InlineKeyboardButton(get_text('buttons.cancel', lang), callback_data=f"select|{rid}")])
        text = get_text('prompts.choose_destination_account', lang)
        await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))
    elif len(accounts) == 1:
        single_account_nickname = list(accounts.keys())[0]
        await display_destination_zones(update, context, single_account_nickname)
    else:
        await send_or_edit(update, context, get_text('messages.error_no_token', get_user_lang(context)))

async def move_select_dest_account_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles the selection of the destination account."""
    query = update.callback_query
    await query.answer()

    dest_account_nickname = query.data.split('|')[1]
    context.user_data['move_dest_account_nickname'] = dest_account_nickname
    await display_destination_zones(update, context, dest_account_nickname)

async def display_destination_zones(update: Update, context: ContextTypes.DEFAULT_TYPE, account_nickname: str):
    """Fetches and displays the list of destination zones for the user to choose from."""
    lang = get_user_lang(context)

    provider = get_current_provider(context)
    token = get_account_token(provider, account_nickname)
    if not token:
        await send_or_edit(update, context, get_text('messages.error_no_token', lang)); return

    await send_or_edit(update, context, get_text('messages.fetching_zones', lang))

    all_zones = await get_provider_zones(provider, token)

    context.user_data['all_zones_for_move'] = all_zones

    source_zone_id = context.user_data.get('selected_zone_id')
    destination_zones = [zone for zone in all_zones if zone['id'] != source_zone_id]

    if not destination_zones:
        await send_or_edit(update, context, "No other zones found in this account to move the record to.")
        return

    buttons = [[InlineKeyboardButton(zone['name'], callback_data=f"move_select_dest_zone|{zone['id']}")] for zone in destination_zones]

    rid = context.user_data.get('move_record_rid')
    if rid:
        buttons.append([InlineKeyboardButton(get_text('buttons.cancel', lang), callback_data=f"select|{rid}")])

    text = get_text('prompts.choose_destination_zone', lang)
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def move_select_dest_zone_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles the selection of the destination zone and performs the copy action."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        dest_zone_id = query.data.split('|')[1]
        rid = context.user_data['move_record_rid']
        record = context.user_data.get("records", {}).get(rid)
        if not record: raise ValueError("Source record not found")
    except (IndexError, ValueError, KeyError):
        await send_or_edit(update, context, get_text('messages.internal_error', lang)); return

    await send_or_edit(update, context, get_text('messages.move_record_in_progress', lang))

    provider = get_current_provider(context)
    accounts = ARVAN_ACCOUNTS if provider == 'arvan' else CF_ACCOUNTS
    dest_token = None
    dest_account_nickname = context.user_data.get('move_dest_account_nickname')
    if dest_account_nickname:
        dest_token = get_account_token(provider, dest_account_nickname)
    elif len(accounts) == 1:
        dest_token = list(accounts.values())[0]

    if not dest_token:
        await send_or_edit(update, context, get_text('messages.error_no_token', lang)); return

    source_zone_name = context.user_data.get('selected_zone_name')
    short_name = get_short_name(record['name'], source_zone_name)

    all_zones_in_dest_account = context.user_data.get('all_zones_for_move', [])
    dest_zone = next((z for z in all_zones_in_dest_account if z['id'] == dest_zone_id), None)
    if not dest_zone:
        await send_or_edit(update, context, "Error: Destination zone not found in cache."); return
    dest_zone_name = dest_zone['name']

    new_record_name = dest_zone_name if short_name == '@' else f"{short_name}.{dest_zone_name}"

    res = await create_provider_record(
        provider=provider,
        token=dest_token,
        zone_identifier=dest_zone_id,
        rtype=record['type'],
        name=new_record_name,
        content=record['content'],
        proxied=record.get('proxied', False)
    )

    if res.get("success"):
        await send_or_edit(update, context, get_text('messages.move_record_success', lang, dest_zone_name=dest_zone_name))
        await asyncio.sleep(1)

        buttons = [
            [InlineKeyboardButton(get_text('buttons.action_delete_source', lang), callback_data=f"move_delete_source|{rid}")],
            [InlineKeyboardButton(get_text('buttons.action_copy_only', lang), callback_data="move_copy_complete")]
        ]
        text = get_text('messages.move_record_ask_delete', lang, source_zone_name=source_zone_name)
        await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))
    else:
        error_msg = res.get('errors', [{}])[0].get('message', 'Unknown error')
        await send_or_edit(update, context, get_text('messages.error_creating_record', lang, error=error_msg))

async def move_delete_source_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Deletes the original record after a successful copy."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        rid = query.data.split('|')[1]
        token = get_current_token(context)
        zone_id = context.user_data.get('selected_zone_id')
    except (IndexError, KeyError):
        await send_or_edit(update, context, get_text('messages.internal_error', lang)); return

    res = await delete_provider_record(get_current_provider(context), token, zone_id, rid)

    if res.get("success"):
        await send_or_edit(update, context, get_text('messages.move_record_source_deleted', lang))
    else:
        await send_or_edit(update, context, get_text('messages.error_deleting_record', lang))

    for key in ['move_record_rid', 'move_dest_account_nickname']: context.user_data.pop(key, None)
    context.user_data.pop('all_records', None)
    await asyncio.sleep(2)
    await display_records_list(update, context)

async def move_copy_complete_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Finalizes the process when the user chooses to only copy."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    await send_or_edit(update, context, get_text('messages.move_record_copy_complete', lang))

    for key in ['move_record_rid', 'move_dest_account_nickname']: context.user_data.pop(key, None)
    context.user_data.pop('all_records', None)
    await asyncio.sleep(2)
    await display_records_list(update, context)

async def change_record_type_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays a list of all possible DNS record types for the user to choose from."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        rid = query.data.split('|')[1]
        record = context.user_data.get("records", {}).get(rid)
        if not record: raise ValueError("Record not found")
    except (IndexError, ValueError):
        await send_or_edit(update, context, get_text('messages.internal_error', lang)); return

    buttons = [InlineKeyboardButton(t, callback_data=f"change_type_select|{rid}|{t}") for t in DNS_RECORD_TYPES]
    buttons_in_rows = chunk_list(buttons, 3)
    buttons_in_rows.append([InlineKeyboardButton(get_text('buttons.cancel', lang), callback_data=f"select|{rid}")])

    text = get_text('prompts.choose_new_record_type', lang, record_name=escape_html(record['name']))
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons_in_rows))

async def change_record_type_select_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles the user's selection of a new record type and prompts for the new content."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        _, rid, new_type = query.data.split('|')
        record = context.user_data.get("records", {}).get(rid)
        if not record: raise ValueError("Record not found")
    except (IndexError, ValueError):
        await send_or_edit(update, context, get_text('messages.internal_error', lang)); return

    context.user_data['change_type_data'] = {
        "rid": rid,
        "new_type": new_type
    }

    prompt_key = 'prompts.enter_new_content_for_record'
    if new_type in ['A', 'AAAA']:
        prompt_key = 'prompts.enter_new_ip_for_record'
    elif new_type == 'CNAME':
        prompt_key = 'prompts.enter_new_cname_for_record'

    text = get_text(prompt_key, lang, record_name=escape_html(record['name']))
    await send_or_edit(update, context, text)

async def edit_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(context)
    rid = update.callback_query.data.split('|')[1]
    record = context.user_data.get("records", {}).get(rid)
    if not record:
        await update.callback_query.message.reply_text(get_text('messages.internal_error', lang)); return
    context.user_data["edit"] = {"id": record["id"], "type": record["type"], "name": record["name"], "old": record["content"]}
    zone_name = context.user_data.get('selected_zone_name', '')
    record_short_name = get_short_name(record['name'], zone_name)
    prompt_key = 'prompts.enter_ip' if record['type'] in ['A', 'AAAA'] else 'prompts.enter_content'

    safe_short_name = escape_html(record_short_name)
    prompt_text = get_text(prompt_key, lang, name=f"<code>{safe_short_name}</code>")
    await update.callback_query.message.reply_text(prompt_text, parse_mode="HTML")

async def toggle_proxy_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(context)
    rid = update.callback_query.data.split('|')[1]
    record = context.user_data.get("records", {}).get(rid)
    current_status = get_text('messages.proxy_status_active', lang) if record.get('proxied') else get_text('messages.proxy_status_inactive', lang)
    new_status = get_text('messages.proxy_status_inactive', lang) if record.get('proxied') else get_text('messages.proxy_status_active', lang)
    kb = [[InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=f"toggle_proxy_confirm|{rid}")],
          [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"select|{rid}")]]
    safe_record_name = escape_html(record['name'])
    text = get_text('messages.confirm_proxy_toggle', lang, record_name=f"<code>{safe_record_name}</code>", current_status=current_status, new_status=new_status)
    await update.callback_query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(kb), parse_mode="HTML")

async def toggle_proxy_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(context)
    token = get_current_token(context)
    if not token: return
    rid = update.callback_query.data.split('|')[1]
    record = context.user_data.get("records", {}).get(rid)
    if not record:
        await send_or_edit(update, context, get_text('messages.session_expired_error', lang))
        return
    new_proxied_status = not record.get('proxied', False)
    provider = get_current_provider(context)
    zone_id = context.user_data['selected_zone_id']
    updated_record = dict(record)
    updated_record["proxied"] = new_proxied_status
    res = await set_provider_record_proxy(provider, token, zone_id, updated_record, new_proxied_status)
    if res.get("success"):
        await update.callback_query.answer(get_text('messages.proxy_toggled_successfully', lang, record_name=record['name']), show_alert=True)
        context.user_data.pop('all_records', None)
        context.user_data.pop('records_list_cache', None)
        context.user_data.pop('records', None)
        context.user_data['selected_record_id_for_view'] = rid
        await select_callback(update, context)
    else:
        error_msg = res.get('errors', [{}])[0].get('message', get_text('messages.error_toggling_proxy', lang))
        await update.callback_query.answer(error_msg, show_alert=True)

async def delete_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(context)
    rid = update.callback_query.data.split('|')[1]
    record = context.user_data.get("records", {}).get(rid)
    kb = [[InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=f"delete_confirm|{rid}")],
          [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"select|{rid}")]]
    safe_record_name = escape_html(record['name'])
    await update.callback_query.edit_message_text(
        get_text('messages.confirm_delete_record', lang, record_name=f"<code>{safe_record_name}</code>"),
        reply_markup=InlineKeyboardMarkup(kb), parse_mode="HTML"
    )

async def delete_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(context)
    token = get_current_token(context)
    if not token: return
    rid = update.callback_query.data.split('|')[1]
    record = context.user_data.get("records", {}).get(rid, {})
    res = await delete_provider_record(get_current_provider(context), token, context.user_data['selected_zone_id'], rid)
    if res.get("success"):
        safe_name = escape_html(record.get('name', 'N/A'))
        await update.callback_query.edit_message_text(
            get_text('messages.record_deleted_successfully', lang, record_name=f"<code>{safe_name}</code>"),
            parse_mode="HTML"
        )
        context.user_data.pop('all_records', None)
        await asyncio.sleep(1)
        await display_records_list(update, context)
    else:
        await update.callback_query.edit_message_text(get_text('messages.error_deleting_record', lang))

async def confirm_change_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(context)
    token = get_current_token(context)
    if not token: return
    query = update.callback_query
    info = context.user_data.pop("confirm", {})

    record_id = info.get("id")
    if not record_id:
        await query.edit_message_text(get_text('messages.session_expired_error', lang))
        return

    original_record = context.user_data.get("records", {}).get(record_id, {})
    proxied_status = original_record.get("proxied", False)

    provider = get_current_provider(context)
    zone_id = context.user_data['selected_zone_id']
    updated_record = dict(original_record) if original_record else {
        "id": record_id,
        "type": info["type"],
        "name": info["name"],
        "content": info["new"],
        "proxied": proxied_status,
    }
    updated_record["type"] = info["type"]
    updated_record["name"] = info["name"]
    updated_record["content"] = info["new"]
    updated_record["proxied"] = proxied_status
    res = await update_provider_record(provider, token, zone_id, updated_record, info["new"])

    if res.get("success"):
        safe_name = escape_html(info['name'])
        await query.edit_message_text(
            get_text('messages.record_updated_successfully', lang, record_name=f"<code>{safe_name}</code>"),
            parse_mode="HTML"
        )

        context.user_data.pop('all_records', None)
        context.user_data.pop('records_list_cache', None)
        context.user_data.pop('records', None)

        await asyncio.sleep(1)

        original_update = context.user_data.pop('last_text_update', update)
        context.user_data['selected_record_id_for_view'] = record_id

        await select_callback(original_update, context, force_new_message=True)

    else:
        error_msg = res.get('errors', [{}])[0].get('message', 'Unknown error')
        await query.edit_message_text(get_text('messages.error_updating_record', lang, error=error_msg))

async def add_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update): return
    lang = get_user_lang(context)
    query = update.callback_query
    message_source = query.message if query else update.message
    zone_id = context.user_data.get('selected_zone_id')
    if not zone_id:
        msg = get_text('messages.no_zone_selected', lang)
        if query: await query.answer(msg, show_alert=True)
        else: await message_source.reply_text(msg)
        return
    clear_state(context, preserve=['language', 'selected_provider', 'selected_account_nickname', 'all_zones', 'selected_zone_id', 'selected_zone_name', 'all_records', 'records'])
    buttons = [InlineKeyboardButton(t, callback_data=f"add_type|{t}") for t in DNS_RECORD_TYPES]
    buttons_3col = chunk_list(buttons, 3)
    buttons_3col.append([InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="back_to_records_list")])
    reply_markup = InlineKeyboardMarkup(buttons_3col)
    text = get_text('prompts.choose_record_type', lang)
    if query: await query.edit_message_text(text, reply_markup=reply_markup)
    else: await message_source.reply_text(text, reply_markup=reply_markup)

async def add_type_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["new_type"] = update.callback_query.data.split('|')[1]
    context.user_data["add_step"] = "name"
    await update.callback_query.edit_message_text(get_text('prompts.enter_subdomain', get_user_lang(context)))

async def add_proxied_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(context)
    token = get_current_token(context)
    if not token: return
    proxied = update.callback_query.data.split('|')[1].lower() == "true"
    rtype, name, content = context.user_data.pop("new_type"), context.user_data.pop("new_name"), context.user_data.pop("new_content")
    res = await create_provider_record(get_current_provider(context), token, context.user_data['selected_zone_id'], rtype, name, content, proxied)
    if res.get("success"):
        safe_name = escape_html(name)
        await update.callback_query.edit_message_text(
            get_text('messages.record_added_successfully', lang, rtype=rtype, name=f"<code>{safe_name}</code>"),
            parse_mode="HTML"
        )
        context.user_data.pop('all_records', None)
        await asyncio.sleep(1)
        await display_records_list(update, context)
    else:
        error_msg = res.get('errors', [{}])[0].get('message', 'Unknown error')
        await update.callback_query.edit_message_text(get_text('messages.error_creating_record', lang, error=error_msg))

async def add_retry_name_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(context)
    context.user_data["add_step"] = "name"
    await update.callback_query.edit_message_text(get_text('prompts.enter_subdomain', lang))

async def search_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(context)
    query = update.callback_query
    buttons = [[InlineKeyboardButton(get_text('buttons.search_by_name', lang), callback_data="search_by_name")],
               [InlineKeyboardButton(get_text('buttons.search_by_ip', lang), callback_data="search_by_ip")],
               [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="back_to_records_list")]]
    await query.edit_message_text(get_text('messages.search_menu', lang), reply_markup=InlineKeyboardMarkup(buttons))

async def search_by_name_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(context)
    query = update.callback_query
    clear_state(context, preserve=['language', 'selected_provider', 'selected_account_nickname', 'all_zones', 'selected_zone_id', 'selected_zone_name', 'all_records', 'records'])
    context.user_data['is_searching'] = True
    text = get_text('prompts.enter_search_query', lang)
    kb = InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.cancel_search', lang), callback_data="back_to_records_list")]])
    await query.edit_message_text(text, reply_markup=kb)

async def search_by_ip_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(context)
    query = update.callback_query
    clear_state(context, preserve=['language', 'selected_provider', 'selected_account_nickname', 'all_zones', 'selected_zone_id', 'selected_zone_name', 'all_records', 'records'])
    context.user_data['is_searching_ip'] = True
    text = get_text('prompts.enter_search_query_ip', lang)
    kb = InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.cancel_search', lang), callback_data="back_to_records_list")]])
    await query.edit_message_text(text, reply_markup=kb)

async def bulk_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    current_view = context.user_data.get('records_in_view')
    preserve_keys = ['language', 'selected_provider', 'selected_account_nickname', 'all_zones', 'selected_zone_id', 'selected_zone_name', 'all_records', 'records']
    if current_view is not None:
        preserve_keys.extend(['records_in_view', 'search_query', 'search_ip_query'])
    clear_state(context, preserve=preserve_keys)
    context.user_data['is_bulk_mode'] = True
    context.user_data['selected_records'] = []
    await display_records_list(update, context)

async def bulk_cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    current_page = context.user_data.get('current_page', 0)
    preserve_keys = ['language', 'selected_provider', 'selected_account_nickname', 'all_zones', 'selected_zone_id', 'selected_zone_name', 'all_records', 'records']
    if context.user_data.get('records_in_view') is not None:
        preserve_keys.extend(['records_in_view', 'search_query', 'search_ip_query'])
    clear_state(context, preserve=preserve_keys)
    await display_records_list(update, context, page=current_page)

async def bulk_select_all_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    page = int(query.data.split('|')[1])
    selected_records = context.user_data.get('selected_records', [])
    records_in_view = context.user_data.get('records_in_view', context.user_data.get('all_records', []))
    all_ids_in_view = {r['id'] for r in records_in_view}
    current_selected_set = set(selected_records)
    if all_ids_in_view.issubset(current_selected_set):
        current_selected_set.difference_update(all_ids_in_view)
    else:
        current_selected_set.update(all_ids_in_view)
    context.user_data['selected_records'] = list(current_selected_set)
    await display_records_list(update, context, page=page)

async def bulk_select_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rid, page = update.callback_query.data.split('|')[1], int(update.callback_query.data.split('|')[2])
    selected = context.user_data.get('selected_records', [])
    if rid in selected: selected.remove(rid)
    else: selected.append(rid)
    context.user_data['selected_records'] = selected
    await display_records_list(update, context, page=page)

async def bulk_delete_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(context)
    selected_ids = context.user_data.get('selected_records', [])
    if not selected_ids:
        await update.callback_query.answer(get_text('messages.bulk_no_selection', lang), show_alert=True); return
    kb = [[InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data="bulk_delete_execute")],
          [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="bulk_start")]]
    await update.callback_query.edit_message_text(get_text('messages.bulk_confirm_delete', lang, count=len(selected_ids)),
            reply_markup=InlineKeyboardMarkup(kb))

async def bulk_delete_execute_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(context)
    token = get_current_token(context)
    if not token: return
    selected_ids = context.user_data.get('selected_records', [])
    query = update.callback_query
    await query.edit_message_text(get_text('messages.bulk_delete_progress', lang, count=len(selected_ids)))
    success, fail = 0, 0
    zone_id = context.user_data['selected_zone_id']
    for rid in selected_ids:
        res = await delete_provider_record(get_current_provider(context), token, zone_id, rid)
        if res.get("success"): success += 1
        else: fail += 1
        await asyncio.sleep(0.3)
    msg = get_text('messages.bulk_delete_report', lang, success=success, fail=fail)
    kb = [[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="back_to_records_list")]]
    await query.edit_message_text(msg, reply_markup=InlineKeyboardMarkup(kb), parse_mode="HTML")
    clear_state(context, preserve=['language', 'selected_provider', 'selected_account_nickname', 'all_zones', 'selected_zone_id', 'selected_zone_name'])

async def bulk_change_ip_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(context)
    selected_ids = context.user_data.get('selected_records', [])
    if not selected_ids:
        await update.callback_query.answer(get_text('messages.bulk_no_selection', lang), show_alert=True); return
    context.user_data['is_bulk_ip_change'] = True
    await update.callback_query.edit_message_text(get_text('messages.bulk_change_ip_prompt', lang, count=len(selected_ids)))

async def bulk_change_ip_execute_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(context)
    token = get_current_token(context)
    if not token: return
    query = update.callback_query
    details = context.user_data.pop('bulk_ip_confirm_details', {})
    if not details:
        await query.edit_message_text(get_text('messages.internal_error', lang)); return
    new_ip, record_ids = details['new_ip'], details['record_ids']
    safe_new_ip = escape_html(new_ip)
    await query.edit_message_text(get_text('messages.bulk_change_ip_progress', lang, count=len(record_ids), new_ip=f"<code>{safe_new_ip}</code>"),
                                  parse_mode="HTML")

    success, fail, skipped = 0, 0, 0
    all_records_map, zone_id = context.user_data.get("records", {}), context.user_data['selected_zone_id']
    for rid in record_ids:
        record = all_records_map.get(rid)
        if not record: fail += 1; continue
        if record['type'] in ['A', 'AAAA']:
            provider = get_current_provider(context)
            updated_record = dict(record)
            updated_record["content"] = new_ip
            res = await update_provider_record(provider, token, zone_id, updated_record, new_ip)
            if res.get("success"): success += 1
            else: fail += 1
        else: skipped += 1
        await asyncio.sleep(0.3)
    msg = get_text('messages.bulk_change_ip_report', lang, success=success, skipped=skipped, fail=fail)
    kb = [[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="back_to_records_list")]]
    await query.edit_message_text(msg, reply_markup=InlineKeyboardMarkup(kb), parse_mode="HTML")
    clear_state(context, preserve=['language', 'selected_provider', 'selected_account_nickname', 'all_zones', 'selected_zone_id', 'selected_zone_name'])

async def set_lang_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang_code = update.callback_query.data.split('|')[1]
    context.user_data['language'] = lang_code
    await update.callback_query.edit_message_text(get_text('messages.language_changed', lang_code))
    await asyncio.sleep(1)
    await list_records_command(update, context)

async def send_policy_edit_menu(context: ContextTypes.DEFAULT_TYPE, chat_id: int, policy_index: int):
    """Builds and sends the policy edit menu as a new message."""
    user_data = await context.application.persistence.get_user_data()
    lang = user_data.get(chat_id, {}).get('language', 'fa')

    config = load_config()
    policy = config['failover_policies'][policy_index]
    lb_config = policy.get('load_balancer', {})
    is_lb_enabled = lb_config.get('enabled', False)

    lb_button_key = 'buttons.manage_load_balancer_on' if is_lb_enabled else 'buttons.manage_load_balancer_off'
    lb_button_text = get_text(lb_button_key, lang)

    buttons = [
        [
            InlineKeyboardButton(get_text('buttons.edit_policy_name', lang), callback_data=f"policy_edit_field|policy_name"),
            InlineKeyboardButton(get_text('buttons.edit_policy_port', lang), callback_data=f"policy_edit_field|check_port")
        ],
        [
            InlineKeyboardButton(get_text('buttons.edit_policy_primary_ip', lang), callback_data=f"policy_edit_field|primary_ip"),
            InlineKeyboardButton(get_text('buttons.edit_policy_backup_ip', lang), callback_data=f"policy_edit_field|backup_ips")
        ],
        [
            InlineKeyboardButton(get_text('buttons.edit_failover_minutes', lang), callback_data=f"policy_edit_field|failover_minutes"),
            InlineKeyboardButton(get_text('buttons.edit_failback_minutes', lang), callback_data=f"policy_edit_field|failback_minutes")
        ],
        [InlineKeyboardButton(get_text('buttons.edit_policy_records', lang), callback_data=f"policy_edit_field|record_names")],
        [InlineKeyboardButton(get_text('buttons.edit_primary_monitoring', lang), callback_data="policy_edit_nodes|primary")],
        [InlineKeyboardButton(get_text('buttons.edit_backup_monitoring', lang), callback_data="policy_edit_nodes|backup")],
        [InlineKeyboardButton(lb_button_text, callback_data=f"lb_menu|{policy_index}")],
        [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=f"policy_view|{policy_index}")]
    ]

    text = get_text('messages.edit_policy_menu', lang)
    reply_markup = InlineKeyboardMarkup(buttons)

    await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)

async def send_lb_menu(context: ContextTypes.DEFAULT_TYPE, chat_id: int, policy_index: int):
    """Builds and sends the Load Balancer menu as a new message."""
    user_data = await context.application.persistence.get_user_data()
    lang = user_data.get(chat_id, {}).get('language', 'fa')

    config = load_config()
    policy = config['failover_policies'][policy_index]
    lb_config = policy.get('load_balancer', {})

    is_enabled = lb_config.get('enabled', False)
    status_text = get_text('buttons.lb_status_enabled', lang) if is_enabled else get_text('buttons.lb_status_disabled', lang)

    buttons = [
        [InlineKeyboardButton(status_text, callback_data=f"lb_toggle_enabled|{policy_index}")],
        [InlineKeyboardButton(get_text('buttons.lb_ips', lang), callback_data=f"lb_edit_field|ips")],
        [InlineKeyboardButton(get_text('buttons.lb_interval', lang), callback_data=f"lb_edit_field|interval")],
        [InlineKeyboardButton(get_text('buttons.back_to_edit_menu_button', lang), callback_data=f"policy_edit|{policy_index}")]
    ]

    header = get_text('messages.lb_menu_header', lang, name=policy.get('policy_name', 'N/A'))
    reply_markup = InlineKeyboardMarkup(buttons)

    await context.bot.send_message(chat_id=chat_id, text=header, reply_markup=reply_markup)

async def lb_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays the Load Balancer management menu for a policy."""
    query = update.callback_query
    lang = get_user_lang(context)

    if query and query.message:
        await query.answer()

    try:
        policy_index = int(query.data.split('|')[1])
        context.user_data['edit_policy_index'] = policy_index
    except (IndexError, ValueError):
        if query: await query.edit_message_text("Error: Policy not found."); return

    config = load_config()
    policy = config['failover_policies'][policy_index]
    lb_config = policy.get('load_balancer', {})

    is_enabled = lb_config.get('enabled', False)
    status_text = get_text('buttons.lb_status_enabled', lang) if is_enabled else get_text('buttons.lb_status_disabled', lang)

    buttons = [
        [InlineKeyboardButton(status_text, callback_data=f"lb_toggle_enabled|{policy_index}")],
        [InlineKeyboardButton(get_text('buttons.lb_ips', lang), callback_data=f"lb_edit_field|ips")],
        [InlineKeyboardButton(get_text('buttons.lb_interval', lang), callback_data=f"lb_edit_field|interval")],
        [InlineKeyboardButton(get_text('buttons.back_to_edit_menu_button', lang), callback_data=f"policy_edit|{policy_index}")]
    ]

    header = get_text('messages.lb_menu_header', lang, name=policy.get('policy_name', 'N/A'))
    reply_markup = InlineKeyboardMarkup(buttons)

    try:
        if query and query.message:
            await query.edit_message_text(header, reply_markup=reply_markup)
        else:
            await context.bot.send_message(chat_id=update.effective_chat.id, text=header, reply_markup=reply_markup)
    except Exception as e:
        if "Message is not modified" not in str(e):
            logger.error(f"An error occurred in lb_menu_callback: {e}")

async def lb_toggle_enabled_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Toggles the enabled status of the Load Balancer for a policy."""
    query = update.callback_query
    lang = get_user_lang(context)

    policy_index = int(query.data.split('|')[1])
    config = load_config()
    policy = config['failover_policies'][policy_index]

    if 'load_balancer' not in policy:
        policy['load_balancer'] = {'enabled': False, 'ips': [], 'rotation_interval_hours': 6}

    is_enabled = policy['load_balancer'].get('enabled', False)
    policy['load_balancer']['enabled'] = not is_enabled
    save_config(config)

    status_key = "ON" if not is_enabled else "OFF"
    await query.answer(get_text('messages.lb_status_changed', lang, status=status_key), show_alert=True)

    await lb_menu_callback(update, context)

async def lb_edit_field_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts the process of editing a Load Balancer field (IPs or interval)."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    field = query.data.split('|')[1]
    if field == 'ips':
        context.user_data['awaiting_lb_ips'] = True
        await query.edit_message_text(get_text('prompts.enter_lb_ips', lang))
    elif field == 'interval':
        context.user_data['awaiting_lb_interval'] = True
        await query.edit_message_text(get_text('prompts.enter_lb_interval', lang))

async def hcloud_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, force_new_message: bool = False):
    if not is_admin(update): 
        lang = get_user_lang(context)
        if update.callback_query:
            await update.callback_query.answer(get_text('messages.not_a_super_admin', lang), show_alert=True)
        return
    query = update.callback_query
    if query:
        try: await query.answer()
        except Exception: pass
    lang = get_user_lang(context)

    if not HETZNER_CLOUD_ACCOUNTS:
        text = get_text('messages.hcloud_no_accounts', lang)
        buttons = [[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="back_to_settings_main")]]
        await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons), force_new_message=force_new_message)
        return

    buttons = []
    for nickname in sorted(HETZNER_CLOUD_ACCOUNTS.keys()):
        buttons.append([InlineKeyboardButton(f"🟧 {nickname}", callback_data=f"hcloud_account|{nickname}")])
    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="back_to_settings_main")])
    await send_or_edit(update, context, get_text('messages.hcloud_select_account', lang), InlineKeyboardMarkup(buttons), force_new_message=force_new_message)

async def hcloud_account_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update): return
    query = update.callback_query
    await query.answer()
    account = query.data.split('|', 1)[1]
    context.user_data['hcloud_account'] = account
    await hcloud_servers_callback(update, context)

async def hcloud_servers_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update): return
    query = update.callback_query
    if query:
        try: await query.answer()
        except Exception: pass
    lang = get_user_lang(context)
    token, account = hcloud_account_token(context)
    if not token:
        await hcloud_menu_callback(update, context)
        return

    parts = hcloud_route_data(update, context).split('|')
    page = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    try:
        servers = await hcloud_get_servers(token, raise_on_error=True)
    except RuntimeError as exc:
        await hcloud_list_error(update, context, exc, 'hcloud_menu')
        return
    servers = hcloud_filter(context, 'hcloud_servers', servers)

    page_items, page, total_pages = hcloud_paginate(servers, page)
    buttons = []
    lines = [get_text('messages.hcloud_servers_header', lang, account=escape_html(account))]
    if total_pages > 1:
        lines.append(get_text('messages.hcloud_page_indicator', lang, page=page + 1, total=total_pages))
    for server in page_items:
        sid = str(server.get('id'))
        name = server.get('name', sid)
        status = server.get('status', '-')
        ipv4 = (((server.get('public_net') or {}).get('ipv4') or {}).get('ip')) or '-'
        emoji = '🟢' if status == 'running' else ('🔴' if status == 'off' else '🟡')
        lock = ' 🔒' if hcloud_server_delete_protected(server) else ''
        lines.append(get_text('messages.hcloud_server_line', lang, emoji=emoji, name=escape_html(name), status=escape_html(status), ip=escape_html(ipv4)) + lock)
        buttons.append([InlineKeyboardButton(f"{emoji} {name}{lock} · {ipv4}", callback_data=f"hcloud_server|{sid}")])
    buttons += hcloud_list_toolbar(context, 'hcloud_servers', page, total_pages, lang)
    buttons.append([InlineKeyboardButton(get_text('buttons.hcloud_create_server', lang), callback_data="hcloud_create_server_start")])
    buttons.append([InlineKeyboardButton(get_text('buttons.hcloud_floating_ips', lang), callback_data="hcloud_fips"), InlineKeyboardButton(get_text('buttons.hcloud_primary_ips', lang), callback_data="hcloud_primary_ips")])
    buttons.append([InlineKeyboardButton(get_text('buttons.hcloud_snapshots', lang), callback_data="hcloud_snapshots"), InlineKeyboardButton(get_text('buttons.hcloud_firewalls', lang), callback_data="hcloud_firewalls")])
    buttons.append([InlineKeyboardButton(get_text('buttons.hcloud_unused_ips', lang), callback_data='hcloud_unused_ips')])
    buttons.append([InlineKeyboardButton(get_text('buttons.hcloud_usage', lang), callback_data="hcloud_usage")])
    buttons.append([InlineKeyboardButton(get_text('buttons.refresh', lang), callback_data=f"hcloud_servers|{page}")])
    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_accounts', lang), callback_data="hcloud_menu")])
    await send_or_edit(update, context, "\n".join(lines), InlineKeyboardMarkup(buttons))

async def hcloud_server_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update): return
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    token, account = hcloud_account_token(context)
    server_id = query.data.split('|', 1)[1]
    server = await hcloud_get_server(token, server_id)
    if not server:
        await send_or_edit(update, context, get_text('errors.hcloud_server_not_found', lang), InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="hcloud_servers")]]))
        return

    name = server.get('name', server_id)
    status = server.get('status', '-')
    server_type = ((server.get('server_type') or {}).get('name')) or '-'
    primary_ips = await hcloud_get_primary_ips(token)
    assigned_primary = [p for p in primary_ips if p.get('assignee_type', 'server') == 'server' and str(p.get('assignee_id')) == str(server_id)]
    datacenter, location = hcloud_server_location_info(server, assigned_primary)
    image = ((server.get('image') or {}).get('description')) or ((server.get('image') or {}).get('name')) or '-'
    created = server.get('created', '-')
    config = load_config() or {}
    pricing_result = await hcloud_get_pricing(token)
    pricing = pricing_result.get('pricing') or {}
    price = hcloud_server_type_price(server, pricing)
    month_cost = hcloud_money(hcloud_server_month_cost_estimate(server, pricing), pricing.get('currency') or 'EUR')
    protection_icon = '🔒' if hcloud_server_delete_protected(server) else '🔓'
    protection_text = get_text('messages.hcloud_server_protection_line', lang, delete_status=(get_text('messages.status_enabled', lang) if hcloud_server_delete_protected(server) else get_text('messages.status_disabled', lang)), rebuild_status=(get_text('messages.status_enabled', lang) if hcloud_server_rebuild_protected(server) else get_text('messages.status_disabled', lang)))
    if assigned_primary:
        primary_ip_text = "\n".join([f"• <code>{escape_html(p.get('ip', '-'))}</code> · <code>{escape_html(p.get('type', '-'))}</code>" for p in assigned_primary])
    else:
        primary_ip_text = get_text('messages.hcloud_no_primary_ip_on_server', lang)
    traffic = await hcloud_estimate_server_traffic(token, server_id, server=server)
    traffic_text = get_text('messages.hcloud_traffic_unavailable', lang)
    if traffic.get('total') is not None:
        alert_settings = config.get('hcloud_traffic_alerts') or {}
        quota_bytes = hcloud_actual_traffic(server, pricing).get('included')
        quota_tb = quota_bytes / (1024 ** 4) if quota_bytes is not None else 0
        pct = hcloud_traffic_percent(traffic.get('out'), quota_tb)
        base_traffic = get_text('messages.hcloud_traffic_line', lang, incoming=hcloud_human_gb(traffic.get('in')), outgoing=hcloud_human_gb(traffic.get('out')), total=hcloud_human_gb(traffic.get('total')))
        traffic_text = base_traffic
        if pct is not None:
            traffic_text += "\n" + get_text('messages.hcloud_traffic_percent_line', lang, percent=f"{pct:.1f}%", quota=f"{float(quota_tb):g} TB")

    text = get_text('messages.hcloud_server_details', lang,
                    name=escape_html(name), server_id=escape_html(server_id), status=escape_html(status),
                    server_type=escape_html(server_type), datacenter=escape_html(datacenter), location=escape_html(location),
                    image=escape_html(image), created=escape_html(created), ips=hcloud_public_ips(server),
                    price=escape_html(price), month_cost=escape_html(month_cost), traffic=traffic_text, primary_ips=primary_ip_text, protection=protection_icon + " " + protection_text)
    buttons = [[InlineKeyboardButton(get_text('buttons.hcloud_recovery', lang), callback_data=f'hcloud_recovery|{server_id}|0')],
        [InlineKeyboardButton(get_text('buttons.hcloud_poweron', lang), callback_data=f"hcloud_confirm|poweron|{server_id}"), InlineKeyboardButton(get_text('buttons.hcloud_reboot', lang), callback_data=f"hcloud_confirm|reboot|{server_id}")],
        [InlineKeyboardButton(get_text('buttons.hcloud_shutdown', lang), callback_data=f"hcloud_confirm|shutdown|{server_id}"), InlineKeyboardButton(get_text('buttons.hcloud_poweroff', lang), callback_data=f"hcloud_confirm|poweroff|{server_id}")],
        [InlineKeyboardButton(get_text('buttons.hcloud_reset', lang), callback_data=f"hcloud_confirm|reset|{server_id}"), InlineKeyboardButton(get_text('buttons.hcloud_reset_password', lang), callback_data=f"hcloud_confirm|reset_password|{server_id}")],
        [InlineKeyboardButton(get_text('buttons.hcloud_rescue', lang), callback_data=f"hcloud_confirm|enable_rescue|{server_id}"), InlineKeyboardButton(get_text('buttons.hcloud_rescue_reset', lang), callback_data=f"hcloud_confirm|rescue_reset|{server_id}")],
        [InlineKeyboardButton(get_text('buttons.hcloud_rename_server', lang), callback_data=f"hcloud_rename_server_start|{server_id}"), InlineKeyboardButton(get_text('buttons.hcloud_change_primary_ip', lang), callback_data=f"hcloud_server_primary_ips|{server_id}")],
        [InlineKeyboardButton(get_text('buttons.hcloud_snapshot_manager', lang), callback_data=f"hcloud_server_snapshots|{server_id}"), InlineKeyboardButton(get_text('buttons.hcloud_firewall_manager', lang), callback_data=f"hcloud_server_firewalls|{server_id}")],
        [InlineKeyboardButton(get_text('buttons.hcloud_create_snapshot', lang), callback_data=f"hcloud_confirm|snapshot|{server_id}"), InlineKeyboardButton(get_text('buttons.hcloud_rebuild_server', lang), callback_data=f"hcloud_rebuild_select|{server_id}|0")],
        [InlineKeyboardButton(get_text('buttons.hcloud_rescale_server', lang), callback_data=f"hcloud_rescale_select|{server_id}|0"), InlineKeyboardButton(get_text('buttons.hcloud_enable_backups', lang), callback_data=f"hcloud_confirm|enable_backup|{server_id}")],
        [InlineKeyboardButton(get_text('buttons.hcloud_disable_backups', lang), callback_data=f"hcloud_confirm|disable_backup|{server_id}"), InlineKeyboardButton(get_text('buttons.hcloud_protect_on', lang), callback_data=f"hcloud_confirm|protect_on|{server_id}")],
        [InlineKeyboardButton(get_text('buttons.hcloud_protect_off', lang), callback_data=f"hcloud_confirm|protect_off|{server_id}"), InlineKeyboardButton(get_text('buttons.hcloud_delete_server', lang), callback_data=f"hcloud_delete_confirm|{server_id}")],
        [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="hcloud_servers")]
    ]
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

def _hcloud_admin_check(func):
    """Decorator to check if user is admin before executing hcloud callback."""
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        if not is_admin(update):
            lang = get_user_lang(context)
            if update.callback_query:
                try:
                    await update.callback_query.answer(get_text('messages.not_a_super_admin', lang), show_alert=True)
                except Exception:
                    pass
            return
        return await func(update, context, *args, **kwargs)
    return wrapper

def hcloud_confirmation(context, action):
    """Issue a one-use, account-bound callback for a specific resource and operation."""
    token, account = hcloud_account_token(context)
    now = time.time()
    pending = context.user_data.setdefault('hcloud_confirmations', {})
    for key, entry in list(pending.items()):
        if now - entry['created'] > 600:
            pending.pop(key)
    nonce = secrets.token_hex(8)
    pending[nonce] = {'action': action, 'account': account, 'created': now,
                      'token_hash': hcloud_token_hash(token) if token else None}
    return action.split('|', 1)[0] + '|' + nonce

async def hcloud_consume_confirmation(update, context):
    query = update.callback_query
    route, _, nonce = query.data.partition('|')
    token, account = hcloud_account_token(context)
    entry = context.user_data.get('hcloud_confirmations', {}).pop(nonce, None)
    if (not entry or not token or entry['account'] != account or entry['token_hash'] != hcloud_token_hash(token)
            or entry['action'].split('|', 1)[0] != route or time.time() - entry['created'] > 600):
        await query.answer(get_text('messages.hcloud_confirmation_expired', get_user_lang(context)), show_alert=True)
        return None
    await query.answer()
    await hcloud_commit_confirmation(update, context)
    return entry['action']

def create_hcloud_handler(original_handler):
    """Factory to create admin-checked hcloud callback handlers."""
    async def wrapped_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not is_admin(update):
            lang = get_user_lang(context)
            if update.callback_query:
                try:
                    await update.callback_query.answer(get_text('messages.not_a_super_admin', lang), show_alert=True)
                except Exception:
                    pass
            return
        data = update.callback_query.data if update.callback_query else ''
        if data == 'hcloud_menu' or data.startswith(('hcloud_account|', 'hcloud_servers')):
            for name in ('hcloud_confirmations', 'hcloud_ip_delete_pending', 'hcloud_create', 'hcloud_purchase', 'hcloud_restore_pending', 'hcloud_rescale_pending', 'hcloud_search_pending'):
                context.user_data.pop(name, None)
            if str(context.user_data.get('state', '')).startswith('awaiting_hcloud_'):
                context.user_data.pop('state', None)
        if context.user_data.get('state') == 'awaiting_hcloud_search' and not data.startswith('hcloud_search|'):
            context.user_data.pop('state', None)
            context.user_data.pop('hcloud_search_pending', None)
        if not data.startswith(('hcloud_buy_ip|', 'hcloud_create_primary|', 'hcloud_create_fip|', 'hcloud_create_primary_for_server|')):
            context.user_data.pop('hcloud_purchase', None)
        if not data.startswith(('hcloud_restore_apply|', 'hcloud_restore_preview|')):
            context.user_data.pop('hcloud_restore_pending', None)
        return await original_handler(update, context)
    return wrapped_handler

async def hcloud_rename_server_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    server_id = query.data.split('|', 1)[1]
    context.user_data['state'] = 'awaiting_hcloud_rename_server'
    context.user_data['hcloud_rename_server_id'] = server_id
    await send_or_edit(update, context, get_text('prompts.hcloud_rename_server', lang), InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"hcloud_server|{server_id}")]]))

async def _handle_state_hcloud_rename_server(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(context)
    new_name = update.message.text.strip()
    server_id = context.user_data.get('hcloud_rename_server_id')
    if not server_id or not new_name:
        await update.message.reply_text(get_text('errors.invalid_input', lang), parse_mode="HTML")
        return
    token, _ = hcloud_account_token(context)
    res = await hcloud_update_server(token, server_id, name=new_name)
    context.user_data.pop('state', None)
    context.user_data.pop('hcloud_rename_server_id', None)
    if res.get('success'):
        await update.message.reply_text(get_text('messages.hcloud_rename_success', lang, name=escape_html(new_name)), parse_mode="HTML")
    else:
        await update.message.reply_text(get_text('messages.hcloud_rename_failed', lang, error=escape_html(res.get('error', 'Unknown error'))), parse_mode="HTML")

async def hcloud_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    _, action, server_id = query.data.split('|', 2)
    token, _ = hcloud_account_token(context)
    server = await hcloud_get_server(token, server_id)
    server_name = escape_html((server or {}).get('name', server_id))
    action_name = escape_html(hcloud_action_label(action, lang))
    warning_key = 'messages.hcloud_rescue_reset_confirm' if action == 'rescue_reset' else 'messages.hcloud_action_confirm'
    if action in {'poweroff', 'reset', 'reset_password', 'protect_off', 'disable_backup'}:
        warning_key = 'messages.hcloud_danger_action_confirm'
    text = get_text(warning_key, lang, action=action_name, server=server_name)
    buttons = [
        [InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=hcloud_confirmation(context, f"hcloud_action|{action}|{server_id}"))],
        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"hcloud_server|{server_id}")]
    ]
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def hcloud_action_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action_data = await hcloud_consume_confirmation(update, context)
    if not action_data:
        return
    lang = get_user_lang(context)
    _, action, server_id = action_data.split('|', 2)
    token, _ = hcloud_account_token(context)
    res = await hcloud_server_action(token, server_id, action)
    action_name = escape_html(hcloud_action_label(action, lang))
    if res.get('success'):
        root_password = res.get('root_password') or ((res.get('raw') or {}).get('root_password'))
        extra = ""
        if root_password:
            extra = get_text('messages.hcloud_root_password', lang, password=escape_html(root_password))
        if res.get('reset_warning'):
            extra += "\n" + get_text('messages.hcloud_action_warning', lang, warning=escape_html(res.get('reset_warning')))
        text = get_text('messages.hcloud_action_success', lang, action=action_name) + extra
    else:
        text = get_text('messages.hcloud_action_failed', lang, action=action_name, error=escape_html(res.get('error', 'Unknown error')))
    buttons = [[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=f"hcloud_server|{server_id}")]]
    await hcloud_send_result(update, context, res, text, InlineKeyboardMarkup(buttons))

async def hcloud_delete_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    token, _ = hcloud_account_token(context)
    server_id = query.data.split('|', 1)[1]
    server = await hcloud_get_server(token, server_id)
    server_name = escape_html((server or {}).get('name', server_id))
    if server and hcloud_server_delete_protected(server):
        buttons = [
            [InlineKeyboardButton(get_text('buttons.hcloud_disable_server_protection', lang), callback_data=hcloud_confirmation(context, f"hcloud_server_unprotect_delete|{server_id}"))],
            [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"hcloud_server|{server_id}")]
        ]
        await send_or_edit(update, context, get_text('messages.hcloud_delete_server_protected', lang, server=server_name), InlineKeyboardMarkup(buttons))
        return
    text = get_text('messages.hcloud_delete_server_confirm', lang, server=server_name)
    buttons = [
        [InlineKeyboardButton(get_text('buttons.hcloud_delete_server_confirm', lang), callback_data=hcloud_confirmation(context, f"hcloud_delete_server|{server_id}"))],
        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"hcloud_server|{server_id}")]
    ]
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def hcloud_server_unprotect_delete_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action_data = await hcloud_consume_confirmation(update, context)
    if not action_data:
        return
    lang = get_user_lang(context)
    token, _ = hcloud_account_token(context)
    server_id = action_data.split('|', 1)[1]
    res = await hcloud_change_protection(token, server_id, False)
    res = await hcloud_wait_action(token, res)
    if res.get('success'):
        server = await hcloud_get_server(token, server_id)
        server_name = escape_html((server or {}).get('name', server_id))
        buttons = [
            [InlineKeyboardButton(get_text('buttons.hcloud_delete_server_confirm', lang), callback_data=hcloud_confirmation(context, f"hcloud_delete_server|{server_id}"))],
            [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"hcloud_server|{server_id}")]
        ]
        await send_or_edit(update, context, get_text('messages.hcloud_server_unprotect_delete_success', lang, server=server_name), InlineKeyboardMarkup(buttons))
    else:
        await send_or_edit(update, context, get_text('messages.hcloud_server_unprotect_delete_failed', lang, error=escape_html(res.get('error', 'Unknown error'))), InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=f"hcloud_server|{server_id}")]]))

async def hcloud_delete_server_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action_data = await hcloud_consume_confirmation(update, context)
    if not action_data:
        return
    lang = get_user_lang(context)
    token, _ = hcloud_account_token(context)
    server_id = action_data.split('|', 1)[1]

    server = await hcloud_get_server(token, server_id)
    if server and hcloud_server_delete_protected(server):
        server_name = escape_html(server.get('name', server_id))
        buttons = [
            [InlineKeyboardButton(get_text('buttons.hcloud_disable_server_protection', lang), callback_data=hcloud_confirmation(context, f"hcloud_server_unprotect_delete|{server_id}"))],
            [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"hcloud_server|{server_id}")]
        ]
        await send_or_edit(update, context, get_text('messages.hcloud_delete_server_protected', lang, server=server_name), InlineKeyboardMarkup(buttons))
        return

    res = await hcloud_delete_server(token, server_id)
    if res.get('success'):
        text = get_text('messages.hcloud_delete_server_success', lang)
        back = 'hcloud_servers'
    else:
        err = str(res.get('error', 'Unknown error'))
        if 'protect' in err.lower():
            buttons = [
                [InlineKeyboardButton(get_text('buttons.hcloud_disable_server_protection', lang), callback_data=hcloud_confirmation(context, f"hcloud_server_unprotect_delete|{server_id}"))],
                [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"hcloud_server|{server_id}")]
            ]
            await send_or_edit(update, context, get_text('messages.hcloud_delete_server_protected', lang, server=escape_html(server_id)), InlineKeyboardMarkup(buttons))
            return
        text = get_text('messages.hcloud_delete_server_failed', lang, error=escape_html(err))
        back = f'hcloud_server|{server_id}'
    await hcloud_send_result(update, context, res, text, InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=back)]]))

async def hcloud_rebuild_select_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    parts = query.data.split('|')
    server_id = parts[1]
    page = int(parts[2]) if len(parts) > 2 else 0
    token, _ = hcloud_account_token(context)
    images = await hcloud_get_images(token)
    preferred = []
    names_seen = set()
    order = ['ubuntu-24.04', 'ubuntu-22.04', 'debian-12', 'debian-11', 'rocky-9', 'alma-9', 'fedora-40', 'centos-stream-9']
    for wanted in order:
        for img in images:
            if img.get('name') == wanted and wanted not in names_seen:
                preferred.append(img); names_seen.add(wanted)
    for img in images:
        n = img.get('name')
        if n and n not in names_seen and len(preferred) < 30:
            preferred.append(img); names_seen.add(n)
    per_page = 8
    total_pages = max((len(preferred) + per_page - 1) // per_page, 1)
    page = max(0, min(page, total_pages - 1))
    buttons = []
    for img in preferred[page*per_page:(page+1)*per_page]:
        image_id = img.get('name') or img.get('id')
        buttons.append([InlineKeyboardButton(hcloud_short_image_label(img), callback_data=f"hcloud_rebuild_confirm|{server_id}|{image_id}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton('⬅️', callback_data=f"hcloud_rebuild_select|{server_id}|{page-1}"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton('➡️', callback_data=f"hcloud_rebuild_select|{server_id}|{page+1}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"hcloud_server|{server_id}")])
    await send_or_edit(update, context, get_text('messages.hcloud_rebuild_select_image', lang), InlineKeyboardMarkup(buttons))

async def hcloud_rebuild_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    _, server_id, image = query.data.split('|', 2)
    token, _ = hcloud_account_token(context)
    server = await hcloud_get_server(token, server_id)
    server_name = escape_html((server or {}).get('name', server_id))
    text = get_text('messages.hcloud_rebuild_confirm', lang, server=server_name, image=escape_html(image))
    buttons = [
        [InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=hcloud_confirmation(context, f"hcloud_rebuild|{server_id}|{image}"))],
        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"hcloud_server|{server_id}")]
    ]
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def hcloud_rebuild_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action_data = await hcloud_consume_confirmation(update, context)
    if not action_data:
        return
    lang = get_user_lang(context)
    _, server_id, image = action_data.split('|', 2)
    token, _ = hcloud_account_token(context)
    res = await hcloud_rebuild_server(token, server_id, image)
    if res.get('success'):
        root_password = res.get('root_password') or '-'
        text = get_text('messages.hcloud_rebuild_success', lang, password=escape_html(root_password))
    else:
        text = get_text('messages.hcloud_rebuild_failed', lang, error=escape_html(res.get('error', 'Unknown error')))
    await hcloud_send_result(update, context, res, text, InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=f"hcloud_server|{server_id}")]]))

async def hcloud_rescale_select_callback(update, context):
    await hcloud_answer(update)
    lang = get_user_lang(context)
    parts = update.callback_query.data.split('|')
    sid, page = parts[1], int(parts[2]) if len(parts) > 2 else 0
    token, _ = hcloud_account_token(context)
    server = await hcloud_get_server(token, sid)
    if not server:
        await hcloud_list_error(update, context, get_text('errors.hcloud_server_not_found', lang))
        return
    location = hcloud_resource_location(server).get('name')
    types = [st for st in await hcloud_get_server_types(token) if not rescale_issue(server, st, hcloud_server_type_available_in_location(st, location))]
    pricing = (await hcloud_get_pricing(token)).get('pricing') or {}
    items, page, pages = hcloud_paginate(types, page)
    buttons = [[InlineKeyboardButton(hcloud_server_type_button_label(st, location, pricing)[:80], callback_data=f"hcloud_rescale_confirm|{sid}|{st['name']}")] for st in items]
    buttons += hcloud_pagination_buttons(f'hcloud_rescale_select|{sid}', page, pages, lang)
    buttons.append([InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f'hcloud_server|{sid}')])
    text = get_text('messages.hcloud_rescale_select_type', lang) + '\n' + get_text('messages.hcloud_list_count', lang, count=len(types), page=page+1, total=pages)
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def hcloud_rescale_confirm_callback(update, context):
    await hcloud_answer(update)
    lang = get_user_lang(context)
    _, sid, type_name = update.callback_query.data.split('|')
    token, account = hcloud_account_token(context)
    server = await hcloud_get_server(token, sid)
    target = next((st for st in await hcloud_get_server_types(token) if st.get('name') == type_name), None)
    issue = rescale_issue(server, target, hcloud_server_type_available_in_location(target or {}, hcloud_resource_location(server or {}).get('name')))
    if issue:
        await hcloud_list_error(update, context, get_text(f'messages.{issue}', lang), f'hcloud_server|{sid}')
        return
    context.user_data['hcloud_rescale_pending'] = {'account': account, 'server': sid, 'type': type_name, 'created': time.time()}
    buttons = [[InlineKeyboardButton(get_text('buttons.hcloud_rescale_keep_disk', lang), callback_data=hcloud_confirmation(context, f'hcloud_rescale|{sid}|{type_name}|0'))]]
    if target.get('disk', 0) > server.get('disk', 0):
        buttons.append([InlineKeyboardButton(get_text('buttons.hcloud_rescale_upgrade_disk', lang), callback_data=hcloud_confirmation(context, f'hcloud_rescale|{sid}|{type_name}|1'))])
    buttons.append([InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f'hcloud_server|{sid}')])
    await send_or_edit(update, context, get_text('messages.hcloud_rescale_confirm', lang, server_type=escape_html(type_name)), InlineKeyboardMarkup(buttons))

async def hcloud_rescale_callback(update, context):
    action_data = await hcloud_consume_confirmation(update, context)
    if not action_data:
        return
    lang = get_user_lang(context)
    _, sid, type_name, upgrade = action_data.split('|')
    token, account = hcloud_account_token(context)
    pending = context.user_data.get('hcloud_rescale_pending') or {}
    if (pending.get('account'), pending.get('server'), pending.get('type')) != (account, sid, type_name) or time.time() - pending.get('created', 0) > 600:
        return
    context.user_data.pop('hcloud_rescale_pending', None)
    server = await hcloud_get_server(token, sid)
    target = next((st for st in await hcloud_get_server_types(token) if st.get('name') == type_name), None)
    issue = rescale_issue(server, target, hcloud_server_type_available_in_location(target or {}, hcloud_resource_location(server or {}).get('name')))
    if not issue and server.get('status') != 'off':
        issue = 'hcloud_restore_requires_off'
    if issue:
        await hcloud_list_error(update, context, get_text(f'messages.{issue}', lang), f'hcloud_server|{sid}')
        return
    res = await hcloud_change_server_type(token, sid, type_name, upgrade == '1')
    text = get_text('messages.hcloud_rescale_success', lang, server_type=escape_html(type_name)) if res.get('success') else get_text('messages.hcloud_rescale_failed', lang, error=escape_html(res.get('error', 'Unknown error')))
    await hcloud_send_result(update, context, res, text, InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=f'hcloud_server|{sid}')]]), f'hcloud_server|{sid}')

async def hcloud_snapshots_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update): 
        lang = get_user_lang(context)
        if update.callback_query:
            await update.callback_query.answer(get_text('messages.not_a_super_admin', lang), show_alert=True)
        return
    query = update.callback_query
    if query:
        try: await query.answer()
        except Exception: pass
    lang = get_user_lang(context)
    token, account = hcloud_account_token(context)
    page = 0
    if query and query.data.startswith("hcloud_snapshots|"):
        try: page = int(query.data.split('|', 1)[1])
        except Exception: page = 0
    snapshots = await hcloud_get_snapshots(token)
    page_items, page, total_pages = hcloud_paginate(snapshots, page)
    lines = [get_text('messages.hcloud_snapshots_header', lang, account=escape_html(account))]
    if total_pages > 1:
        lines.append(get_text('messages.hcloud_page_indicator', lang, page=page + 1, total=total_pages))
    buttons = []
    if not snapshots:
        lines.append(get_text('messages.hcloud_no_snapshots', lang))
    for img in page_items:
        iid = str(img.get('id'))
        desc = img.get('description') or img.get('name') or iid
        created = img.get('created') or '-'
        created_from = img.get('created_from') or {}
        source = created_from.get('name') or created_from.get('id') or '-'
        size = hcloud_format_gb(img.get('image_size') or img.get('disk_size'))
        protected = ' 🔒' if hcloud_image_delete_protected(img) else ''
        lines.append(get_text('messages.hcloud_snapshot_line', lang, desc=escape_html(str(desc)), source=escape_html(str(source)), created=escape_html(str(created)), size=escape_html(str(size)), protected=protected))
        buttons.append([InlineKeyboardButton(f"📸 {str(desc)[:42]}{protected}", callback_data=f"hcloud_snapshot|{iid}|0")])
    buttons += hcloud_pagination_buttons("hcloud_snapshots", page, total_pages, lang)
    buttons.append([InlineKeyboardButton(get_text('buttons.refresh', lang), callback_data=f"hcloud_snapshots|{page}")])
    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="hcloud_servers")])
    await send_or_edit(update, context, "\n".join(lines), InlineKeyboardMarkup(buttons))

async def hcloud_server_snapshots_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    parts = query.data.split('|')
    server_id = parts[1]
    page = int(parts[2]) if len(parts) > 2 and parts[2] else 0
    token, _ = hcloud_account_token(context)
    server = await hcloud_get_server(token, server_id)
    server_name = (server or {}).get('name', server_id)
    snapshots = await hcloud_get_snapshots(token, server_id)
    page_items, page, total_pages = hcloud_paginate(snapshots, page)
    lines = [get_text('messages.hcloud_server_snapshots_header', lang, server=escape_html(str(server_name)))]
    if total_pages > 1:
        lines.append(get_text('messages.hcloud_page_indicator', lang, page=page + 1, total=total_pages))
    buttons = [[InlineKeyboardButton(get_text('buttons.hcloud_create_snapshot_now', lang), callback_data=hcloud_confirmation(context, f"hcloud_snapshot_create|{server_id}"))]]
    if not snapshots:
        lines.append(get_text('messages.hcloud_no_server_snapshots', lang))
    for img in page_items:
        iid = str(img.get('id'))
        desc = img.get('description') or img.get('name') or iid
        created = img.get('created') or '-'
        size = hcloud_format_gb(img.get('image_size') or img.get('disk_size'))
        protected = ' 🔒' if hcloud_image_delete_protected(img) else ''
        lines.append(get_text('messages.hcloud_server_snapshot_line', lang, desc=escape_html(str(desc)), created=escape_html(str(created)), size=escape_html(str(size)), protected=protected))
        buttons.append([InlineKeyboardButton(f"📸 {str(desc)[:42]}{protected}", callback_data=f"hcloud_snapshot|{iid}|{server_id}")])
    buttons += hcloud_pagination_buttons(f"hcloud_server_snapshots|{server_id}", page, total_pages, lang)
    buttons.append([InlineKeyboardButton(get_text('buttons.refresh', lang), callback_data=f"hcloud_server_snapshots|{server_id}|{page}")])
    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=f"hcloud_server|{server_id}")])
    await send_or_edit(update, context, "\n".join(lines), InlineKeyboardMarkup(buttons))

async def hcloud_snapshot_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    _, image_id, server_id = query.data.split('|', 2)
    token, _ = hcloud_account_token(context)
    img = await hcloud_get_image(token, image_id)
    back = "hcloud_snapshots" if server_id == "0" else f"hcloud_server_snapshots|{server_id}"
    if not img:
        await send_or_edit(update, context, get_text('errors.hcloud_snapshot_not_found', lang), InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=back)]]))
        return
    desc = img.get('description') or img.get('name') or image_id
    created = img.get('created') or '-'
    created_from = img.get('created_from') or {}
    source = created_from.get('name') or created_from.get('id') or '-'
    size = hcloud_format_gb(img.get('image_size') or img.get('disk_size'))
    prot = hcloud_image_delete_protected(img)
    protection = get_text('messages.status_enabled', lang) if prot else get_text('messages.status_disabled', lang)
    text = get_text('messages.hcloud_snapshot_details', lang, desc=escape_html(str(desc)), image_id=escape_html(str(image_id)), source=escape_html(str(source)), created=escape_html(str(created)), size=escape_html(str(size)), protection=escape_html(protection))
    buttons = [[InlineKeyboardButton(get_text('buttons.hcloud_clone_image', lang), callback_data=f'hcloud_clone_image|{image_id}')]]
    if server_id != '0':
        buttons.append([InlineKeyboardButton(get_text('buttons.hcloud_restore_image', lang), callback_data=f'hcloud_restore_preview|{server_id}|{image_id}')])
    if prot:
        buttons.append([InlineKeyboardButton(get_text('buttons.hcloud_disable_snapshot_protection', lang), callback_data=hcloud_confirmation(context, f"hcloud_snapshot_protect|{image_id}|{server_id}|0"))])
    else:
        buttons.append([InlineKeyboardButton(get_text('buttons.hcloud_enable_snapshot_protection', lang), callback_data=hcloud_confirmation(context, f"hcloud_snapshot_protect|{image_id}|{server_id}|1"))])
    buttons.append([InlineKeyboardButton(get_text('buttons.hcloud_delete_snapshot', lang), callback_data=f"hcloud_snapshot_delete_confirm|{image_id}|{server_id}")])
    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=back)])
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def hcloud_snapshot_create_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action_data = await hcloud_consume_confirmation(update, context)
    if not action_data:
        return
    lang = get_user_lang(context)
    server_id = action_data.split('|', 1)[1]
    token, _ = hcloud_account_token(context)
    res = await hcloud_create_server_snapshot(token, server_id)
    if res.get('success'):
        text = get_text('messages.hcloud_snapshot_create_success', lang)
    else:
        text = get_text('messages.hcloud_snapshot_create_failed', lang, error=escape_html(res.get('error', 'Unknown error')))
    await hcloud_send_result(update, context, res, text, InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=f"hcloud_server_snapshots|{server_id}")]]))

async def hcloud_snapshot_delete_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    _, image_id, server_id = query.data.split('|', 2)
    back = "hcloud_snapshots" if server_id == "0" else f"hcloud_server_snapshots|{server_id}"
    buttons = [
        [InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=hcloud_confirmation(context, f"hcloud_snapshot_delete|{image_id}|{server_id}"))],
        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=back)]
    ]
    await send_or_edit(update, context, get_text('messages.hcloud_snapshot_delete_confirm', lang), InlineKeyboardMarkup(buttons))

async def hcloud_snapshot_delete_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action_data = await hcloud_consume_confirmation(update, context)
    if not action_data:
        return
    lang = get_user_lang(context)
    _, image_id, server_id = action_data.split('|', 2)
    token, _ = hcloud_account_token(context)
    back = "hcloud_snapshots" if server_id == "0" else f"hcloud_server_snapshots|{server_id}"

    image = await hcloud_get_image(token, image_id)
    if image and hcloud_image_delete_protected(image):
        buttons = [
            [InlineKeyboardButton(get_text('buttons.hcloud_disable_snapshot_protection', lang), callback_data=hcloud_confirmation(context, f"hcloud_snapshot_unprotect|{image_id}|{server_id}"))],
            [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=back)]
        ]
        await send_or_edit(update, context, get_text('messages.hcloud_snapshot_delete_protected', lang), InlineKeyboardMarkup(buttons))
        return

    res = await hcloud_delete_image(token, image_id)
    if res.get('success'):
        text = get_text('messages.hcloud_snapshot_delete_success', lang)
    else:
        err = str(res.get('error', 'Unknown error'))
        if 'protect' in err.lower():
            buttons = [
                [InlineKeyboardButton(get_text('buttons.hcloud_disable_snapshot_protection', lang), callback_data=hcloud_confirmation(context, f"hcloud_snapshot_unprotect|{image_id}|{server_id}"))],
                [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=back)]
            ]
            await send_or_edit(update, context, get_text('messages.hcloud_snapshot_delete_protected', lang), InlineKeyboardMarkup(buttons))
            return
        text = get_text('messages.hcloud_snapshot_delete_failed', lang, error=escape_html(err))
    await send_or_edit(update, context, text, InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=back)]]))

async def hcloud_snapshot_unprotect_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action_data = await hcloud_consume_confirmation(update, context)
    if not action_data:
        return
    lang = get_user_lang(context)
    _, image_id, server_id = action_data.split('|', 2)
    token, _ = hcloud_account_token(context)
    back = "hcloud_snapshots" if server_id == "0" else f"hcloud_server_snapshots|{server_id}"

    res = await hcloud_change_image_protection(token, image_id, False)
    res = await hcloud_wait_action(token, res)
    if res.get('success'):
        buttons = [
            [InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=hcloud_confirmation(context, f"hcloud_snapshot_delete|{image_id}|{server_id}"))],
            [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=back)]
        ]
        text = get_text('messages.hcloud_snapshot_unprotect_success', lang)
    else:
        buttons = [[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=back)]]
        text = get_text('messages.hcloud_snapshot_unprotect_failed', lang, error=escape_html(res.get('error', 'Unknown error')))
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def hcloud_snapshot_protect_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action_data = await hcloud_consume_confirmation(update, context)
    if not action_data:
        return
    lang = get_user_lang(context)
    _, image_id, server_id, enabled = action_data.split('|', 3)
    token, _ = hcloud_account_token(context)
    res = await hcloud_change_image_protection(token, image_id, enabled == '1')
    if res.get('success'):
        text = get_text('messages.hcloud_snapshot_protection_success', lang, status=(get_text('messages.status_enabled', lang) if enabled == '1' else get_text('messages.status_disabled', lang)))
    else:
        text = get_text('messages.hcloud_snapshot_protection_failed', lang, error=escape_html(res.get('error', 'Unknown error')))
    await hcloud_send_result(update, context, res, text, InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=f"hcloud_snapshot|{image_id}|{server_id}")]]))

async def hcloud_firewalls_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update): 
        lang = get_user_lang(context)
        if update.callback_query:
            await update.callback_query.answer(get_text('messages.not_a_super_admin', lang), show_alert=True)
        return
    query = update.callback_query
    if query:
        try: await query.answer()
        except Exception: pass
    lang = get_user_lang(context)
    token, account = hcloud_account_token(context)
    page = 0
    if query and query.data.startswith("hcloud_firewalls|"):
        try: page = int(query.data.split('|', 1)[1])
        except Exception: page = 0
    firewalls = await hcloud_get_firewalls(token)
    page_items, page, total_pages = hcloud_paginate(firewalls, page)
    lines = [get_text('messages.hcloud_firewalls_header', lang, account=escape_html(account))]
    if total_pages > 1:
        lines.append(get_text('messages.hcloud_page_indicator', lang, page=page + 1, total=total_pages))
    buttons = []
    if not firewalls:
        lines.append(get_text('messages.hcloud_no_firewalls', lang))
    for fw in page_items:
        fid = str(fw.get('id'))
        name = fw.get('name') or fid
        applied_count = len(fw.get('applied_to', []) or [])
        rules_count = len(fw.get('rules', []) or [])
        lines.append(get_text('messages.hcloud_firewall_line', lang, name=escape_html(str(name)), applied=applied_count, rules=rules_count))
        buttons.append([InlineKeyboardButton(f"🛡 {name}", callback_data=f"hcloud_firewall|{fid}")])
    buttons += hcloud_pagination_buttons("hcloud_firewalls", page, total_pages, lang)
    buttons.append([InlineKeyboardButton(get_text('buttons.refresh', lang), callback_data=f"hcloud_firewalls|{page}")])
    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="hcloud_servers")])
    await send_or_edit(update, context, "\n".join(lines), InlineKeyboardMarkup(buttons))

async def hcloud_firewall_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    firewall_id = query.data.split('|', 1)[1]
    token, _ = hcloud_account_token(context)
    fw = await hcloud_get_firewall(token, firewall_id)
    if not fw:
        await send_or_edit(update, context, get_text('errors.hcloud_firewall_not_found', lang), InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="hcloud_firewalls")]]))
        return
    name = fw.get('name') or firewall_id
    applied = fw.get('applied_to', []) or []
    applied_names = []
    for item in applied[:20]:
        if item.get('type') == 'server':
            srv = item.get('server') or {}
            applied_names.append(str(srv.get('name') or srv.get('id') or '-'))
    applied_text = ', '.join(applied_names) if applied_names else '-'
    rules = escape_html(hcloud_firewall_rules_summary(fw))
    text = get_text('messages.hcloud_firewall_details', lang, name=escape_html(str(name)), applied=escape_html(applied_text), rules=rules)
    buttons = [
        [InlineKeyboardButton(get_text('buttons.hcloud_attach_firewall', lang), callback_data=f"hcloud_firewall_attach_select|{firewall_id}")],
        [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="hcloud_firewalls")]
    ]
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def hcloud_server_firewalls_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    server_id = query.data.split('|', 1)[1]
    token, _ = hcloud_account_token(context)
    server = await hcloud_get_server(token, server_id)
    server_name = (server or {}).get('name', server_id)
    firewalls = await hcloud_get_firewalls(token)
    attached = [fw for fw in firewalls if hcloud_firewall_applies_to_server(fw, server_id)]
    lines = [get_text('messages.hcloud_server_firewalls_header', lang, server=escape_html(str(server_name)))]
    buttons = [[InlineKeyboardButton(get_text('buttons.hcloud_attach_firewall', lang), callback_data=f"hcloud_server_firewall_attach_select|{server_id}")]]
    if not attached:
        lines.append(get_text('messages.hcloud_no_server_firewalls', lang))
    for fw in attached:
        fid = str(fw.get('id'))
        name = fw.get('name') or fid
        lines.append(get_text('messages.hcloud_server_firewall_line', lang, name=escape_html(str(name)), rules=len(fw.get('rules', []) or [])))
        buttons.append([InlineKeyboardButton(f"🧹 Detach {name}", callback_data=f"hcloud_server_firewall_detach_confirm|{server_id}|{fid}")])
    buttons.append([InlineKeyboardButton(get_text('buttons.refresh', lang), callback_data=f"hcloud_server_firewalls|{server_id}")])
    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=f"hcloud_server|{server_id}")])
    await send_or_edit(update, context, "\n".join(lines), InlineKeyboardMarkup(buttons))

async def hcloud_server_firewall_attach_select_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await hcloud_answer(update)
    lang = get_user_lang(context)
    parts = hcloud_route_data(update, context).split('|')
    server_id = parts[1]
    page = int(parts[2]) if len(parts) > 2 else 0
    route = f'hcloud_server_firewall_attach_select|{server_id}'
    token, _ = hcloud_account_token(context)
    firewalls = await hcloud_get_firewalls(token)
    available = [fw for fw in firewalls if not hcloud_firewall_applies_to_server(fw, server_id)]
    buttons = []
    available = hcloud_filter(context, route, available)
    page_items, page, pages = hcloud_paginate(available, page)
    for fw in page_items:
        fid = str(fw.get('id'))
        name = fw.get('name') or fid
        buttons.append([InlineKeyboardButton(f"🛡 {name}", callback_data=f"hcloud_server_firewall_attach_confirm|{server_id}|{fid}")])
    buttons += hcloud_list_toolbar(context, route, page, pages, lang)
    buttons.append([InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"hcloud_server_firewalls|{server_id}")])
    text = get_text('messages.hcloud_select_firewall_to_attach', lang) if available else get_text('messages.hcloud_no_firewalls_to_attach', lang)
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def hcloud_firewall_attach_select_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await hcloud_answer(update)
    lang = get_user_lang(context)
    parts = hcloud_route_data(update, context).split('|')
    firewall_id = parts[1]
    page = int(parts[2]) if len(parts) > 2 else 0
    route = f'hcloud_firewall_attach_select|{firewall_id}'
    token, _ = hcloud_account_token(context)
    servers = await hcloud_get_servers(token)
    fw = await hcloud_get_firewall(token, firewall_id)
    buttons = []
    servers = hcloud_filter(context, route, [server for server in servers if not fw or not hcloud_firewall_applies_to_server(fw, str(server.get('id')))])
    page_items, page, pages = hcloud_paginate(servers, page)
    for server in page_items:
        sid = str(server.get('id'))
        if fw and hcloud_firewall_applies_to_server(fw, sid):
            continue
        name = server.get('name') or sid
        ipv4 = (((server.get('public_net') or {}).get('ipv4') or {}).get('ip')) or '-'
        buttons.append([InlineKeyboardButton(f"{name} · {ipv4}", callback_data=f"hcloud_server_firewall_attach_confirm|{sid}|{firewall_id}")])
    buttons += hcloud_list_toolbar(context, route, page, pages, lang)
    buttons.append([InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"hcloud_firewall|{firewall_id}")])
    await send_or_edit(update, context, get_text('messages.hcloud_select_server_for_firewall', lang), InlineKeyboardMarkup(buttons))

async def hcloud_server_firewall_attach_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    _, server_id, firewall_id = query.data.split('|', 2)
    buttons = [
        [InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=hcloud_confirmation(context, f"hcloud_server_firewall_attach|{server_id}|{firewall_id}"))],
        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"hcloud_server_firewalls|{server_id}")]
    ]
    await send_or_edit(update, context, get_text('messages.hcloud_firewall_attach_confirm', lang), InlineKeyboardMarkup(buttons))

async def hcloud_server_firewall_attach_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action_data = await hcloud_consume_confirmation(update, context)
    if not action_data:
        return
    lang = get_user_lang(context)
    _, server_id, firewall_id = action_data.split('|', 2)
    token, _ = hcloud_account_token(context)
    res = await hcloud_apply_firewall_to_server(token, firewall_id, server_id)
    if res.get('success'):
        text = get_text('messages.hcloud_firewall_attach_success', lang)
    else:
        text = get_text('messages.hcloud_firewall_action_failed', lang, error=escape_html(res.get('error', 'Unknown error')))
    await hcloud_send_result(update, context, res, text, InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=f"hcloud_server_firewalls|{server_id}")]]))

async def hcloud_server_firewall_detach_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    _, server_id, firewall_id = query.data.split('|', 2)
    buttons = [
        [InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=hcloud_confirmation(context, f"hcloud_server_firewall_detach|{server_id}|{firewall_id}"))],
        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"hcloud_server_firewalls|{server_id}")]
    ]
    await send_or_edit(update, context, get_text('messages.hcloud_firewall_detach_confirm', lang), InlineKeyboardMarkup(buttons))

async def hcloud_server_firewall_detach_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action_data = await hcloud_consume_confirmation(update, context)
    if not action_data:
        return
    lang = get_user_lang(context)
    _, server_id, firewall_id = action_data.split('|', 2)
    token, _ = hcloud_account_token(context)
    res = await hcloud_remove_firewall_from_server(token, firewall_id, server_id)
    if res.get('success'):
        text = get_text('messages.hcloud_firewall_detach_success', lang)
    else:
        text = get_text('messages.hcloud_firewall_action_failed', lang, error=escape_html(res.get('error', 'Unknown error')))
    await hcloud_send_result(update, context, res, text, InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=f"hcloud_server_firewalls|{server_id}")]]))

async def hcloud_fips_callback(update, context):
    await hcloud_ip_list_page(update, context, 'floating')

async def hcloud_fip_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    floating_ip_id = query.data.split('|', 1)[1]
    token, _ = hcloud_account_token(context)
    fips = await hcloud_get_floating_ips(token)
    fip = next((x for x in fips if str(x.get('id')) == str(floating_ip_id)), None)
    if not fip:
        await send_or_edit(update, context, get_text('errors.hcloud_fip_not_found', lang), InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="hcloud_fips")]]))
        return
    ip = fip.get('ip', '-')
    desc = fip.get('description') or '-'
    server = fip.get('server') or {}
    server = server if isinstance(server, dict) else {'id': server}
    assigned = server.get('name') or server.get('id') or '-'
    text = get_text('messages.hcloud_fip_details', lang, ip=escape_html(ip), desc=escape_html(desc), assigned=escape_html(str(assigned)))
    buttons = [
        [InlineKeyboardButton(get_text('buttons.hcloud_assign_fip', lang), callback_data=f"hcloud_fip_assign_select|{floating_ip_id}")],
        [InlineKeyboardButton(get_text('buttons.hcloud_unassign_fip', lang), callback_data=f"hcloud_fip_unassign_confirm|{floating_ip_id}")],
        [InlineKeyboardButton(get_text('buttons.hcloud_delete_ip', lang), callback_data=f"hcloud_fip_delete_confirm|{floating_ip_id}")],
        [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="hcloud_fips")]
    ]
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def hcloud_fip_assign_select_callback(update, context):
    await hcloud_ip_target_page(update, context, 'floating')

async def hcloud_fip_assign_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    _, floating_ip_id, server_id = query.data.split('|', 2)
    if not await hcloud_validate_assignment(update, context, 'floating', floating_ip_id, server_id):
        return
    buttons = [
        [InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=hcloud_confirmation(context, f"hcloud_fip_assign|{floating_ip_id}|{server_id}"))],
        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"hcloud_fip|{floating_ip_id}")]
    ]
    await send_or_edit(update, context, get_text('messages.hcloud_fip_assign_confirm', lang), InlineKeyboardMarkup(buttons))

async def hcloud_fip_assign_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action_data = await hcloud_consume_confirmation(update, context)
    if not action_data:
        return
    lang = get_user_lang(context)
    _, floating_ip_id, server_id = action_data.split('|', 2)
    if not await hcloud_validate_assignment(update, context, 'floating', floating_ip_id, server_id):
        return
    token, _ = hcloud_account_token(context)
    res = await hcloud_floating_ip_action(token, floating_ip_id, 'assign', server_id)
    if res.get('success'):
        text = get_text('messages.hcloud_fip_assign_success', lang)
    else:
        text = get_text('messages.hcloud_fip_action_failed', lang, error=escape_html(res.get('error', 'Unknown error')))
    await hcloud_send_result(update, context, res, text, InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="hcloud_fips")]]))

async def hcloud_fip_unassign_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    floating_ip_id = query.data.split('|', 1)[1]
    buttons = [
        [InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=hcloud_confirmation(context, f"hcloud_fip_unassign|{floating_ip_id}"))],
        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"hcloud_fip|{floating_ip_id}")]
    ]
    await send_or_edit(update, context, get_text('messages.hcloud_fip_unassign_confirm', lang), InlineKeyboardMarkup(buttons))

async def hcloud_fip_unassign_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action_data = await hcloud_consume_confirmation(update, context)
    if not action_data:
        return
    lang = get_user_lang(context)
    floating_ip_id = action_data.split('|', 1)[1]
    token, _ = hcloud_account_token(context)
    res = await hcloud_floating_ip_action(token, floating_ip_id, 'unassign')
    if res.get('success'):
        text = get_text('messages.hcloud_fip_unassign_success', lang)
    else:
        text = get_text('messages.hcloud_fip_action_failed', lang, error=escape_html(res.get('error', 'Unknown error')))
    await hcloud_send_result(update, context, res, text, InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="hcloud_fips")]]))

async def hcloud_primary_ips_callback(update, context):
    await hcloud_ip_list_page(update, context, 'primary')

async def hcloud_primary_ip_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    primary_ip_id = query.data.split('|', 1)[1]
    token, _ = hcloud_account_token(context)
    primary_ips = await hcloud_get_primary_ips(token)
    item = next((x for x in primary_ips if str(x.get('id')) == str(primary_ip_id)), None)
    if not item:
        await send_or_edit(update, context, get_text('errors.hcloud_primary_ip_not_found', lang), InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="hcloud_primary_ips")]]))
        return
    dc = hcloud_location_text(hcloud_resource_location(item))
    servers = await hcloud_get_servers(token)
    assignee = hcloud_primary_ip_assignee_label(item, servers)
    protected = hcloud_primary_ip_delete_protected(item)
    protection = get_text('messages.status_enabled', lang) if protected else get_text('messages.status_disabled', lang)
    text = get_text('messages.hcloud_primary_ip_details', lang,
                    ip=escape_html(item.get('ip', '-')), ip_type=escape_html(item.get('type', '-')),
                    name=escape_html(item.get('name') or '-'), datacenter=escape_html(dc),
                    assignee=escape_html(str(assignee)), auto_delete=escape_html(str(item.get('auto_delete', '-'))),
                    protection=escape_html(protection))
    buttons = []
    if item.get('assignee_id') and item.get('assignee_type', 'server') == 'server':
        buttons.append([InlineKeyboardButton(get_text('buttons.hcloud_unassign_primary_ip', lang), callback_data=f"hcloud_primary_unassign_confirm|{primary_ip_id}")])
    buttons.append([InlineKeyboardButton(get_text('buttons.hcloud_assign_primary_ip', lang), callback_data=f"hcloud_primary_assign_select|{primary_ip_id}")])
    if protected:
        buttons.append([InlineKeyboardButton(get_text('buttons.hcloud_disable_primary_protection', lang), callback_data=hcloud_confirmation(context, f"hcloud_primary_protect|{primary_ip_id}|0"))])
    else:
        buttons.append([InlineKeyboardButton(get_text('buttons.hcloud_enable_primary_protection', lang), callback_data=hcloud_confirmation(context, f"hcloud_primary_protect|{primary_ip_id}|1"))])
    buttons.append([InlineKeyboardButton(get_text('buttons.hcloud_delete_ip', lang), callback_data=f"hcloud_primary_delete_confirm|{primary_ip_id}")])
    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="hcloud_primary_ips")])
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def hcloud_server_primary_ips_callback(update, context):
    await hcloud_answer(update)
    lang = get_user_lang(context)
    parts = hcloud_route_data(update, context).split('|')
    server_id, page = parts[1], int(parts[2]) if len(parts) > 2 else 0
    route = f'hcloud_server_primary_ips|{server_id}'
    token, _ = hcloud_account_token(context)
    server = await hcloud_get_server(token, server_id)
    if not server:
        await hcloud_list_error(update, context, get_text('errors.hcloud_server_not_found', lang))
        return
    try:
        primary_ips = await hcloud_get_primary_ips(token, True)
    except RuntimeError as exc:
        await hcloud_list_error(update, context, exc)
        return
    assigned = [ip for ip in primary_ips if ip.get('assignee_type', 'server') == 'server' and str(ip.get('assignee_id')) == server_id]
    available = hcloud_filter(context, route, [ip for ip in primary_ips if not hcloud_primary_assignment_issue(ip, server)])
    items, page, pages = hcloud_paginate(available, page)
    lines = [get_text('messages.hcloud_server_primary_header', lang, server=escape_html(server.get('name', server_id)))]
    buttons = []
    for ip in assigned:
        lines.append(f"• <code>{escape_html(ip.get('ip', '-'))}</code>")
        buttons.append([InlineKeyboardButton(f"Detach {ip.get('ip', '-')}", callback_data=f"hcloud_primary_unassign_confirm|{ip['id']}|{server_id}")])
    for ip in items:
        lines.append(f"• <code>{escape_html(ip.get('ip', '-'))}</code> · {ip.get('type')}")
        buttons.append([InlineKeyboardButton(f"Assign {ip.get('ip', '-')}", callback_data=f"hcloud_primary_assign_confirm|{ip['id']}|{server_id}")])
    if not available:
        lines.append(get_text('messages.hcloud_no_compatible_primary_ips', lang))
    lines.append(get_text('messages.hcloud_list_count', lang, count=len(available), page=page+1, total=pages))
    buttons += hcloud_list_toolbar(context, route, page, pages, lang)
    buttons.append([InlineKeyboardButton(get_text('buttons.hcloud_create_primary_for_server', lang), callback_data=f'hcloud_create_primary_for_server_start|{server_id}')])
    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=f'hcloud_server|{server_id}')])
    await send_or_edit(update, context, '\n'.join(lines), InlineKeyboardMarkup(buttons))

async def hcloud_primary_assign_select_callback(update, context):
    await hcloud_ip_target_page(update, context, 'primary')

async def hcloud_primary_assign_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    _, primary_ip_id, server_id = query.data.split('|', 2)
    if not await hcloud_validate_assignment(update, context, 'primary', primary_ip_id, server_id):
        return
    buttons = [
        [InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=hcloud_confirmation(context, f"hcloud_primary_assign|{primary_ip_id}|{server_id}"))],
        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"hcloud_server_primary_ips|{server_id}")]
    ]
    await send_or_edit(update, context, get_text('messages.hcloud_primary_assign_confirm', lang), InlineKeyboardMarkup(buttons))

async def hcloud_primary_assign_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action_data = await hcloud_consume_confirmation(update, context)
    if not action_data:
        return
    lang = get_user_lang(context)
    _, primary_ip_id, server_id = action_data.split('|', 2)
    if not await hcloud_validate_assignment(update, context, 'primary', primary_ip_id, server_id):
        return
    token, _ = hcloud_account_token(context)
    res = await hcloud_primary_ip_action(token, primary_ip_id, 'assign', server_id)
    if res.get('success'):
        text = get_text('messages.hcloud_primary_assign_success', lang)
    else:
        text = get_text('messages.hcloud_primary_action_failed', lang, error=escape_html(res.get('error', 'Unknown error')))
    await hcloud_send_result(update, context, res, text, InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=f"hcloud_server_primary_ips|{server_id}")]]))

async def hcloud_primary_unassign_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    parts = query.data.split('|')
    primary_ip_id = parts[1]
    server_id = parts[2] if len(parts) > 2 else None
    cancel_callback = f"hcloud_server_primary_ips|{server_id}" if server_id else f"hcloud_primary_ip|{primary_ip_id}"
    buttons = [
        [InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=hcloud_confirmation(context, f"hcloud_primary_unassign|{primary_ip_id}|{server_id or ''}"))],
        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=cancel_callback)]
    ]
    await send_or_edit(update, context, get_text('messages.hcloud_primary_unassign_confirm', lang), InlineKeyboardMarkup(buttons))

async def hcloud_primary_unassign_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action_data = await hcloud_consume_confirmation(update, context)
    if not action_data:
        return
    lang = get_user_lang(context)
    parts = action_data.split('|')
    primary_ip_id = parts[1]
    server_id = parts[2] if len(parts) > 2 and parts[2] else None
    token, _ = hcloud_account_token(context)
    res = await hcloud_primary_ip_action(token, primary_ip_id, 'unassign')
    if res.get('success'):
        text = get_text('messages.hcloud_primary_unassign_success', lang)
    else:
        text = get_text('messages.hcloud_primary_action_failed', lang, error=escape_html(res.get('error', 'Unknown error')))
    back_callback = f"hcloud_server_primary_ips|{server_id}" if server_id else "hcloud_primary_ips"
    await hcloud_send_result(update, context, res, text, InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=back_callback)]]))

async def hcloud_primary_protect_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action_data = await hcloud_consume_confirmation(update, context)
    if not action_data:
        return
    lang = get_user_lang(context)
    _, primary_ip_id, enabled = action_data.split('|', 2)
    token, _ = hcloud_account_token(context)
    res = await hcloud_change_primary_ip_protection(token, primary_ip_id, enabled == '1')
    if res.get('success'):
        text = get_text('messages.hcloud_primary_protection_success', lang, status=(get_text('messages.status_enabled', lang) if enabled == '1' else get_text('messages.status_disabled', lang)))
    else:
        text = get_text('messages.hcloud_primary_protection_failed', lang, error=escape_html(res.get('error', 'Unknown error')))
    await hcloud_send_result(update, context, res, text, InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=f"hcloud_primary_ip|{primary_ip_id}")]]))

async def hcloud_traffic_alert_toggle_callback(update, context):
    await hcloud_answer(update)
    config = load_config()
    if config is None:
        await hcloud_list_error(update, context, 'Configuration could not be loaded')
        return
    name = 'hcloud_outgoing_alerts' if update.callback_query.data == 'hcloud_outgoing_alert_toggle' else 'hcloud_traffic_alerts'
    settings = config.setdefault(name, {'enabled': True, 'threshold_percent': 85, 'notified': {}})
    settings['enabled'] = not settings.get('enabled', True)
    save_config(config)
    await hcloud_usage_callback(update, context)


async def hcloud_usage_callback(update, context):
    if not is_admin(update):
        if update.callback_query:
            await update.callback_query.answer(get_text('messages.not_a_super_admin', get_user_lang(context)), show_alert=True)
        return
    await hcloud_answer(update)
    lang = get_user_lang(context)
    token, account = hcloud_account_token(context)
    if not token:
        await hcloud_menu_callback(update, context)
        return
    config = load_config() or {}
    parts = (update.callback_query.data if update.callback_query else '').split('|')
    page = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    try:
        totals, servers, pricing = await hcloud_sync_costs(token, account)
    except (RuntimeError, OSError, ValueError) as exc:
        await hcloud_list_error(update, context, exc)
        return
    currency = totals['currency']
    costs = totals['costs']
    lines = [get_text('messages.hcloud_usage_header', lang, account=escape_html(account), progress=f'{hcloud_month_progress_ratio()*100:.1f}%')]
    partial = get_text('messages.hcloud_usage_partial_marker', lang) if totals['missing'] else ''
    lines.append(get_text('messages.hcloud_usage_costs', lang, servers=hcloud_money(costs.get('servers', 0), currency),
                         floating_ips=hcloud_money(costs.get('floating_ips', 0), currency), primary_ips=hcloud_money(costs.get('primary_ips', 0), currency),
                         total=hcloud_money(totals['total'], currency) + partial))
    lines.append(get_text('messages.hcloud_usage_extras', lang, backups=hcloud_money(costs.get('backups', 0), currency),
                         snapshots=hcloud_money(costs.get('snapshots', 0), currency), volumes=hcloud_money(costs.get('volumes', 0), currency),
                         load_balancers=hcloud_money(costs.get('load_balancers', 0), currency), traffic=hcloud_money(costs.get('traffic', 0), currency)))
    if totals['missing']:
        lines.append(get_text('messages.hcloud_usage_missing_prices', lang, count=totals['missing']))
    lines.append(get_text('messages.hcloud_history_since', lang, since=escape_html(totals['since'][:16]), deleted=totals['deleted']))
    lines.append(get_text('messages.hcloud_usage_note', lang))
    buttons = []
    for name, direction, callback in [('hcloud_traffic_alerts', 'in', 'hcloud_traffic_alert_toggle'), ('hcloud_outgoing_alerts', 'out', 'hcloud_outgoing_alert_toggle')]:
        alert = config.get(name) or {}
        enabled = alert.get('enabled', True)
        status = get_text('messages.status_enabled' if enabled else 'messages.status_disabled', lang)
        threshold = valid_number(alert.get('threshold_percent', 85)) or 85
        lines.append(get_text('messages.hcloud_alert_status', lang, direction=get_text(f'messages.hcloud_direction_{direction}', lang), status=status, threshold=f'{threshold:g}%'))
        label = get_text('buttons.hcloud_toggle_alert', lang, direction=get_text(f'messages.hcloud_direction_{direction}', lang))
        buttons.append([InlineKeyboardButton(label, callback_data=callback)])
    items, page, pages = hcloud_paginate(servers, page, 3)
    for server in items:
        traffic = hcloud_actual_traffic(server, pricing)
        lines.append(get_text('messages.hcloud_usage_server_line', lang, name=escape_html(server.get('name', server['id'])),
                             price=escape_html(hcloud_server_type_price(server, pricing)),
                             traffic=get_text('messages.hcloud_traffic_line', lang, incoming=hcloud_human_gb(traffic['in']), outgoing=hcloud_human_gb(traffic['out']), total=hcloud_human_gb(traffic['total']))))
    buttons += hcloud_pagination_buttons('hcloud_usage', page, pages, lang)
    buttons += [[InlineKeyboardButton(get_text('buttons.hcloud_unused_ips', lang), callback_data='hcloud_unused_ips')],
                [InlineKeyboardButton(get_text('buttons.refresh', lang), callback_data=f'hcloud_usage|{page}')],
                [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data='hcloud_servers')]]
    await send_or_edit(update, context, '\n\n'.join(lines), InlineKeyboardMarkup(buttons))

async def hcloud_create_server_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update): 
        lang = get_user_lang(context)
        if update.callback_query:
            await update.callback_query.answer(get_text('messages.not_a_super_admin', lang), show_alert=True)
        return
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    context.user_data['state'] = 'awaiting_hcloud_create_server_name'
    context.user_data['hcloud_create'] = {'_account': context.user_data.get('hcloud_account')}
    await send_or_edit(update, context, get_text('prompts.hcloud_create_server_name', lang), InlineKeyboardMarkup([[InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="hcloud_servers")]]))

async def _handle_state_hcloud_create_server_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(context)
    name = update.message.text.strip()

    parts = [x.strip() for x in name.split('|')]
    if len(parts) == 4 and all(parts):
        await _handle_state_hcloud_create_server(update, context)
        return
    if not name or len(name) > 64:
        await update.message.reply_text(get_text('errors.invalid_input', lang), parse_mode="HTML")
        return
    context.user_data.setdefault('hcloud_create', {})['name'] = name
    context.user_data['hcloud_create']['_account'] = context.user_data.get('hcloud_account')
    context.user_data.pop('state', None)
    await hcloud_create_location_page(update, context, force_new_message=True)

async def hcloud_create_server_type_page(update: Update, context: ContextTypes.DEFAULT_TYPE, page: int = 0, force_new_message: bool = False):
    lang = get_user_lang(context)
    token, _ = hcloud_account_token(context)
    create_data = context.user_data.setdefault('hcloud_create', {})
    selected_location = create_data.get('location')
    server_types = await hcloud_get_server_types(token)
    server_types = [x for x in server_types if x.get('name') and hcloud_server_type_available_in_location(x, selected_location)
                    and (not create_data.get('fixed_image') or not image_issue({'architecture': create_data.get('image_architecture'), 'disk_size': create_data.get('image_disk')}, x))]
    server_types.sort(key=lambda x: (str((x.get('architecture') or 'x86')), float(x.get('memory') or 0), int(x.get('cores') or 0), str(x.get('name') or '')))
    pricing = (await hcloud_get_pricing(token)).get('pricing') or {}
    per_page = 8
    total_pages = max((len(server_types) + per_page - 1) // per_page, 1)
    page = max(0, min(page, total_pages - 1))
    buttons = []
    for st in server_types[page*per_page:(page+1)*per_page]:
        buttons.append([InlineKeyboardButton(hcloud_server_type_button_label(st, selected_location, pricing)[:80], callback_data=f"hcloud_create_type|{st.get('name')}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"hcloud_create_type_page|{page-1}"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("➡️", callback_data=f"hcloud_create_type_page|{page+1}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton(get_text('buttons.hcloud_change_location', lang), callback_data="hcloud_create_location_retry")])
    buttons.append([InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="hcloud_servers")])
    prompt = get_text('prompts.hcloud_create_select_type', lang)
    if selected_location:
        prompt += "\n\n" + get_text('messages.hcloud_selected_location_line', lang, location=escape_html(selected_location))
    await send_or_edit(update, context, prompt, InlineKeyboardMarkup(buttons), force_new_message=force_new_message)

async def hcloud_create_server_type_page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    page = int(query.data.split('|', 1)[1])
    await hcloud_create_server_type_page(update, context, page)

async def hcloud_create_type_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    server_type = query.data.split('|', 1)[1]
    context.user_data.setdefault('hcloud_create', {})['server_type'] = server_type
    types = await hcloud_get_server_types(hcloud_account_token(context)[0])
    selected = next((st for st in types if st.get('name') == server_type), {})
    context.user_data['hcloud_create']['architecture'] = selected.get('architecture')
    context.user_data['hcloud_create']['disk'] = selected.get('disk')
    context.user_data['hcloud_create'].pop('_review', None)
    if context.user_data['hcloud_create'].get('fixed_image'):
        await hcloud_create_keys_page(update, context)
    else:
        await hcloud_create_image_page(update, context, 0)

async def hcloud_create_image_page(update, context, page=0):
    lang = get_user_lang(context)
    token, _ = hcloud_account_token(context)
    data = context.user_data.get('hcloud_create') or {}
    images = [img for img in await hcloud_get_images(token) if not image_issue(img, {'architecture': data.get('architecture'), 'disk': data.get('disk')})]
    images.sort(key=lambda img: (not str(img.get('name', '')).startswith('ubuntu-'), img.get('name') or ''))
    items, page, pages = hcloud_paginate(images, page, 8)
    buttons = [[InlineKeyboardButton(hcloud_short_image_label(img), callback_data=f"hcloud_create_image|{img['id']}")] for img in items]
    buttons += hcloud_pagination_buttons('hcloud_create_image_page', page, pages, lang)
    buttons.append([InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data='hcloud_servers')])
    await send_or_edit(update, context, get_text('prompts.hcloud_create_select_image', lang), InlineKeyboardMarkup(buttons))

async def hcloud_create_image_page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    page = int(query.data.split('|', 1)[1])
    await hcloud_create_image_page(update, context, page)

async def hcloud_create_image_callback(update, context):
    await hcloud_answer(update)
    data = context.user_data.setdefault('hcloud_create', {})
    data['image'] = update.callback_query.data.split('|', 1)[1]
    data.pop('_review', None)
    await hcloud_create_keys_page(update, context)

async def hcloud_create_location_page(update: Update, context: ContextTypes.DEFAULT_TYPE, force_new_message: bool = False):
    lang = get_user_lang(context)
    token, _ = hcloud_account_token(context)
    locations = await hcloud_get_locations(token)
    buttons = []
    for loc in locations[:30]:
        name = loc.get('name')
        buttons.append([InlineKeyboardButton(hcloud_location_button_label(loc)[:80], callback_data=f"hcloud_create_location|{name}")])
    buttons.append([InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="hcloud_servers")])
    await send_or_edit(update, context, get_text('prompts.hcloud_create_select_location', lang), InlineKeyboardMarkup(buttons), force_new_message=force_new_message)

async def hcloud_create_location_retry_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update): 
        lang = get_user_lang(context)
        if update.callback_query:
            await update.callback_query.answer(get_text('messages.not_a_super_admin', lang), show_alert=True)
        return
    query = update.callback_query
    await query.answer()
    await hcloud_create_location_page(update, context)

async def hcloud_create_location_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    location = query.data.split('|', 1)[1]
    data = context.user_data.setdefault('hcloud_create', {})
    data['location'] = location
    data.pop('_review', None)

    await hcloud_create_server_type_page(update, context, 0)

async def hcloud_create_confirm_callback(update, context):
    await hcloud_answer(update)
    lang = get_user_lang(context)
    token, account = hcloud_account_token(context)
    data = context.user_data.get('hcloud_create') or {}
    review = data.get('_review') or {}
    nonce = update.callback_query.data.split('|')[-1]
    if (not token or review.get('token_hash') != hcloud_token_hash(token) or data.get('_account') != account
            or review.get('nonce') != nonce or time.time() - review.get('created', 0) > 600):
        return
    data.pop('_review', None)
    await hcloud_commit_confirmation(update, context)
    try:
        types, keys, result = await asyncio.gather(hcloud_get_server_types(token),
                                                 hcloud_get_collection(token, '/ssh_keys', 'ssh_keys'), hcloud_get_pricing(token))
        if str(data['image']).isdigit():
            image = await hcloud_get_image(token, data['image'])
        else:
            candidates = await hcloud_get_collection(token, '/images', 'images', {'name': data['image']})
            architecture = next((st.get('architecture') for st in types if st.get('name') == data['server_type']), None)
            image = next((img for img in candidates if img.get('architecture') == architecture), None)
    except RuntimeError as exc:
        await hcloud_list_error(update, context, exc)
        return
    target = next((st for st in types if st.get('name') == data['server_type']), None)
    if not target or not hcloud_server_type_available_in_location(target, data['location']):
        issue = 'hcloud_plan_unavailable'
    else:
        issue = image_issue(image, target)
    if issue or any(not any(str(key['id']) == str(rid) for key in keys) for rid in data.get('ssh_keys') or []):
        await hcloud_list_error(update, context, get_text(f"messages.{issue or 'hcloud_key_unavailable'}", lang))
        return
    pricing = result.get('pricing') or {}
    entry = hcloud_server_price_entry({'server_type': target, 'location': {'name': data['location']}}, pricing)
    if not pricing or hcloud_rate(entry) != review.get('rate'):
        await hcloud_create_review_callback(update, context)
        return
    res = await hcloud_create_server(token, data['name'], data['server_type'], str(image['id']), data['location'], ssh_keys=data.get('ssh_keys') or [])
    if res.get('success'):
        context.user_data.pop('hcloud_create', None)
        server = res.get('server') or {}
        text = get_text('messages.hcloud_create_server_success', lang, name=escape_html(server.get('name', data['name'])), server_id=escape_html(server.get('id', '-')), root_password=escape_html(res.get('root_password') or '-'))
    else:
        text = get_text('messages.hcloud_create_failed', lang, error=escape_html(res.get('error', 'Unknown error')))
    buttons = [[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data='hcloud_servers')]]
    if not res.get('success') and not res.get('uncertain'):
        buttons.insert(0, [InlineKeyboardButton(get_text('buttons.hcloud_try_another_location', lang), callback_data='hcloud_create_location_retry')])
    await hcloud_send_result(update, context, res, text, InlineKeyboardMarkup(buttons))

async def _handle_state_hcloud_create_server(update, context):
    lang = get_user_lang(context)
    parts = [value.strip() for value in update.message.text.strip().split('|')]
    if len(parts) != 4 or not all(parts):
        await update.message.reply_text(get_text('errors.hcloud_create_server_format', lang), parse_mode='HTML')
        return
    name, server_type, image, location = parts
    context.user_data['hcloud_create'] = {'name': name, 'server_type': server_type, 'image': image, 'location': location,
                                         '_account': context.user_data.get('hcloud_account')}
    context.user_data.pop('state', None)
    await hcloud_create_keys_page(update, context)

async def hcloud_create_fip_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update): 
        lang = get_user_lang(context)
        if update.callback_query:
            await update.callback_query.answer(get_text('messages.not_a_super_admin', lang), show_alert=True)
        return
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    token, _ = hcloud_account_token(context)
    locations = await hcloud_get_locations(token)
    buttons = []
    for loc in locations[:20]:
        name = loc.get('name')
        label = hcloud_location_text(loc)
        buttons.append([InlineKeyboardButton(f"IPv4 · {label}", callback_data=f"hcloud_create_fip|ipv4|{name}"), InlineKeyboardButton(f"IPv6 · {label}", callback_data=f"hcloud_create_fip|ipv6|{name}")])
    buttons.append([InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="hcloud_fips")])
    await send_or_edit(update, context, get_text('messages.hcloud_select_fip_location', lang), InlineKeyboardMarkup(buttons))

async def hcloud_create_fip_callback(update, context):
    _, ip_type, location = update.callback_query.data.split('|', 2)
    await hcloud_purchase_preview(update, context, 'floating', ip_type, location)

async def hcloud_create_primary_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        if update.callback_query:
            await update.callback_query.answer(get_text('messages.not_a_super_admin', get_user_lang(context)), show_alert=True)
        return
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    token, _ = hcloud_account_token(context)
    server_id = query.data.split('|', 1)[1] if query.data.startswith('hcloud_create_primary_for_server_start|') else None
    cancel_callback = f'hcloud_server_primary_ips|{server_id}' if server_id else 'hcloud_primary_ips'
    buttons = []
    if server_id:
        server = await hcloud_get_server(token, server_id)
        if not server:
            await send_or_edit(update, context, get_text('errors.hcloud_server_not_found', lang))
            return
        locations = [hcloud_resource_location(server)]
    else:
        server = None
        locations = await hcloud_get_locations(token)
    for loc in locations:
        name = loc.get('name')
        if not name:
            continue
        row = []
        for ip_type in ('ipv4', 'ipv6'):
            if server and hcloud_primary_assignment_issue({'type': ip_type, 'location': loc}, server):
                continue
            callback = (f'hcloud_create_primary_for_server|{server_id}|{ip_type}|{name}' if server_id
                        else f'hcloud_create_primary|{ip_type}|{name}')
            row.append(InlineKeyboardButton(f'{ip_type.upper()} · {hcloud_location_button_label(loc)}', callback_data=callback))
        if row:
            buttons.append(row)
    if buttons:
        text = get_text('messages.hcloud_select_primary_location', lang)
    elif server:
        text = get_text('messages.hcloud_primary_server_must_be_off' if server.get('status') != 'off'
                        else 'messages.hcloud_primary_type_occupied', lang)
    else:
        text = get_text('messages.hcloud_locations_unavailable', lang)
    buttons.append([InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=cancel_callback)])
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def hcloud_create_primary_callback(update, context):
    _, ip_type, location = update.callback_query.data.split('|', 2)
    await hcloud_purchase_preview(update, context, 'primary', ip_type, location)

async def hcloud_create_primary_for_server_callback(update, context):
    _, server_id, ip_type, location = update.callback_query.data.split('|', 3)
    await hcloud_purchase_preview(update, context, 'primary', ip_type, location, server_id)

def build_health_interval_menu(lang: str):
    """Builds the Health Check interval settings text and keyboard."""
    config = load_config() or {}
    current_seconds = get_health_check_interval_seconds(config)
    current_text = format_health_interval(current_seconds, lang)
    text = (
        "⏱ <b>تنظیم زمان Health Check</b>\n\n"
        f"زمان فعلی: <code>{current_text}</code> (<code>{current_seconds}s</code>)\n\n"
        "می‌تونی از دکمه‌های آماده استفاده کنی یا مقدار دلخواه بدی.\n"
        "برای مقدار دلخواه نمونه‌ها: <code>60s</code>، <code>5m</code>، <code>10m</code>"
    ) if lang == "fa" else (
        "⏱ <b>Health Check Interval</b>\n\n"
        f"Current interval: <code>{current_text}</code> (<code>{current_seconds}s</code>)\n\n"
        "Use a preset button or enter a custom value such as <code>60s</code>, <code>5m</code>, <code>10m</code>."
    )
    buttons = [
        [
            InlineKeyboardButton("30 ثانیه", callback_data="health_interval_set|30"),
            InlineKeyboardButton("1 دقیقه", callback_data="health_interval_set|60")
        ],
        [
            InlineKeyboardButton("5 دقیقه", callback_data="health_interval_set|300"),
            InlineKeyboardButton("10 دقیقه", callback_data="health_interval_set|600")
        ],
        [
            InlineKeyboardButton("30 دقیقه", callback_data="health_interval_set|1800"),
            InlineKeyboardButton("1 ساعت", callback_data="health_interval_set|3600")
        ],
        [InlineKeyboardButton("✏️ مقدار دلخواه", callback_data="health_interval_custom_start")],
        [InlineKeyboardButton(get_text('buttons.cidr_settings', lang), callback_data='cidr_settings')],
        [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="back_to_settings_main")]
    ]
    return text, InlineKeyboardMarkup(buttons)

async def health_interval_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays health-check interval settings."""
    query = update.callback_query
    if query:
        await query.answer()
    lang = get_user_lang(context)
    text, markup = build_health_interval_menu(lang)
    await send_or_edit(update, context, text, markup)

async def health_interval_set_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Sets the health-check interval from a preset button."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    try:
        interval_seconds = int(query.data.split('|')[1])
        interval_seconds = max(MIN_HEALTH_CHECK_INTERVAL_SECONDS, min(MAX_HEALTH_CHECK_INTERVAL_SECONDS, interval_seconds))
        config = load_config() or {}
        config.setdefault("settings", {})["health_check_interval_seconds"] = interval_seconds
        config["health_check_interval_seconds"] = interval_seconds
        save_config(config)
        await reschedule_health_check_job(context.application, interval_seconds, first_seconds=15)
        await query.answer(f"✅ Health Check: {format_health_interval(interval_seconds, lang)}", show_alert=True)
    except Exception as e:
        logger.error(f"Failed to set health check interval: {e}", exc_info=True)
        await query.answer("❌ خطا در ذخیره زمان Health Check", show_alert=True)
    await health_interval_menu_callback(update, context)

async def health_interval_custom_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts custom health-check interval input."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    context.user_data['state'] = 'awaiting_health_check_interval'
    context.user_data['awaiting_health_check_interval'] = True
    context.user_data['last_health_interval_prompt'] = True
    if query.message:
        context.user_data['health_interval_prompt_chat_id'] = query.message.chat_id
        context.user_data['health_interval_prompt_message_id'] = query.message.message_id
    buttons = [[InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="health_interval_menu")]]
    text = (
        "⏱ مقدار دلخواه زمان Health Check را بفرست.\n\n"
        "نمونه‌ها:\n"
        "<code>60s</code> یعنی ۶۰ ثانیه\n"
        "<code>5m</code> یعنی ۵ دقیقه\n"
        "<code>1h</code> یعنی ۱ ساعت\n\n"
        "حداقل: <code>30s</code>"
    ) if lang == "fa" else (
        "Send a custom health-check interval. Examples: <code>60s</code>, <code>5m</code>, <code>1h</code>. Minimum: <code>30s</code>."
    )
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

async def _handle_state_health_interval(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles custom health-check interval text input and returns to the previous menu."""
    lang = get_user_lang(context)
    text = update.message.text.strip()
    interval_seconds = parse_health_interval_input(text)
    if interval_seconds is None:
        msg = await update.message.reply_text(
            "❌ مقدار نامعتبره. نمونه درست: 60s یا 5m یا 1h\nحداقل 30 ثانیه و حداکثر 24 ساعت.",
            parse_mode="HTML"
        )
        await asyncio.sleep(4)
        try:
            await msg.delete()
        except Exception:
            pass
        return

    config = load_config() or {}
    config.setdefault("settings", {})["health_check_interval_seconds"] = interval_seconds
    config["health_check_interval_seconds"] = interval_seconds
    save_config(config)
    context.user_data.pop('state', None)
    context.user_data.pop('awaiting_health_check_interval', None)
    context.user_data.pop('last_health_interval_prompt', None)
    await reschedule_health_check_job(context.application, interval_seconds, first_seconds=15)

    try:
        await update.message.delete()
    except Exception:
        pass

    menu_text, menu_markup = build_health_interval_menu(lang)
    chat_id = context.user_data.pop('health_interval_prompt_chat_id', None)
    message_id = context.user_data.pop('health_interval_prompt_message_id', None)
    if chat_id and message_id:
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=menu_text,
                reply_markup=menu_markup,
                parse_mode="HTML"
            )
        except Exception as e:
            logger.warning(f"Could not restore health interval menu by edit: {e}")
            await update.effective_chat.send_message(menu_text, reply_markup=menu_markup, parse_mode="HTML")
    else:
        await update.effective_chat.send_message(menu_text, reply_markup=menu_markup, parse_mode="HTML")

    success_msg = await update.effective_chat.send_message(
        f"✅ زمان Health Check روی {format_health_interval(interval_seconds, lang)} تنظیم شد."
    )
    await asyncio.sleep(3)
    try:
        await success_msg.delete()
    except Exception:
        pass

async def monitor_toggle_enabled_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Enables/disables a standalone monitor without deleting it."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    try:
        parts = query.data.split('|')
        monitor_index = int(parts[1])
        source = parts[2] if len(parts) > 2 else "list"
        config = load_config() or {}
        monitor = config.get('standalone_monitors', [])[monitor_index]
        old_state = bool(monitor.get('enabled', True))
        monitor['enabled'] = not old_state
        monitor_name = monitor.get('monitor_name', 'N/A')
        save_config(config)
        if not monitor['enabled']:
            context.bot_data.get('monitor_status', {}).pop(monitor_name, None)
        status_text = "روشن" if monitor['enabled'] else "خاموش"
        await query.answer(f"✅ مانیتور «{monitor_name}» {status_text} شد.", show_alert=True)
        if source == "edit":
            context.user_data['edit_monitor_index'] = monitor_index
            await monitor_edit_menu_callback(update, context)
        else:
            await monitors_menu_callback(update, context)
    except Exception as e:
        logger.error(f"Failed to toggle standalone monitor: {e}", exc_info=True)
        await query.answer("❌ خطا در تغییر وضعیت مانیتور", show_alert=True)

SETTINGS_BACKUP_VERSION = 1
SETTINGS_BACKUP_TYPE = "cfbot_settings_backup"
SETTINGS_BACKUP_EXCLUDED_KEYS = {
    "runtime_state", "health_status", "monitor_status", "nodes_cache", "temporary_state", "dns_retry", "pending_primary_change"
}
SETTINGS_BACKUP_SENSITIVE_KEYWORDS = ("token", "api_key", "apikey", "secret", "password", "private_key")

def _settings_backup_flavor() -> str:
    """Returns a short label for this build without coupling Arvan and Hetzner releases."""
    return "hetzner" if "HETZNER_CLOUD_ACCOUNTS" in globals() else "arvan"

def _settings_backup_provider_accounts() -> dict:
    """Exports account names only. Tokens stay in .env and are never included."""
    accounts = {
        "cloudflare": sorted(list(globals().get("CF_ACCOUNTS", {}).keys())),
        "arvan": sorted(list(globals().get("ARVAN_ACCOUNTS", {}).keys())),
    }
    if "HETZNER_CLOUD_ACCOUNTS" in globals():
        accounts["hetzner_cloud"] = sorted(list(globals().get("HETZNER_CLOUD_ACCOUNTS", {}).keys()))
    return accounts

def _settings_backup_sanitize(value, parent_key: str = ""):
    """Recursively removes sensitive-looking values from exported settings."""
    key_l = str(parent_key or "").lower()
    if any(word in key_l for word in SETTINGS_BACKUP_SENSITIVE_KEYWORDS):
        return "__REDACTED__"
    if isinstance(value, dict):
        clean = {}
        for k, v in value.items():
            if str(k) in SETTINGS_BACKUP_EXCLUDED_KEYS:
                continue
            clean[k] = _settings_backup_sanitize(v, str(k))
        return clean
    if isinstance(value, list):
        return [_settings_backup_sanitize(v, parent_key) for v in value]
    return value

def _settings_backup_extract_config(raw_config: dict) -> dict:
    raw_config = raw_config or {}
    return {
        k: _settings_backup_sanitize(v, k)
        for k, v in raw_config.items()
        if k not in SETTINGS_BACKUP_EXCLUDED_KEYS
    }

def build_settings_backup_payload() -> dict:
    config = load_config() or {}
    return {
        "backup_type": SETTINGS_BACKUP_TYPE,
        "backup_version": SETTINGS_BACKUP_VERSION,
        "bot_flavor": _settings_backup_flavor(),
        "created_at": datetime.utcnow().replace(microsecond=0).isoformat() + "Z",
        "includes_secrets": False,
        "note": "Provider API keys/tokens are intentionally not exported. Reconfigure them in .env/install script on the target server.",
        "provider_accounts": _settings_backup_provider_accounts(),
        "config": _settings_backup_extract_config(config),
    }

def _settings_import_extract_config(payload: dict) -> tuple[dict | None, str | None, dict]:
    """Returns (config, error, metadata). Supports bot backups and raw config JSON."""
    if not isinstance(payload, dict):
        return None, "فایل JSON معتبر است ولی ساختار تنظیمات داخلش قابل تشخیص نیست.", {}
    metadata = {}
    if payload.get("backup_type") == SETTINGS_BACKUP_TYPE:
        cfg = payload.get("config")
        metadata = {
            "backup_version": payload.get("backup_version"),
            "bot_flavor": payload.get("bot_flavor"),
            "created_at": payload.get("created_at"),
            "provider_accounts": payload.get("provider_accounts", {}),
            "includes_secrets": payload.get("includes_secrets", False),
        }
        if not isinstance(cfg, dict):
            return None, "این فایل بکاپ تنظیمات است ولی بخش config داخلش معتبر نیست.", metadata
        return _settings_remove_redacted_values(cfg), None, metadata

    known_keys = {"failover_policies", "load_balancer_policies", "standalone_monitors", "monitoring_groups", "settings", "health_check_interval_seconds"}
    if any(k in payload for k in known_keys):
        return _settings_remove_redacted_values(payload), None, {"raw_config": True}

    return None, "این فایل، بکاپ تنظیمات ربات نیست. برای Restore رکوردهای DNS باید اول وارد یک دامنه بشی و از دستور Restore همان بخش استفاده کنی.", metadata

def _settings_remove_redacted_values(value):
    """Drops redacted sensitive placeholders so imports never overwrite real local secrets with placeholders."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if v == "__REDACTED__":
                continue
            out[k] = _settings_remove_redacted_values(v)
        return out
    if isinstance(value, list):
        return [_settings_remove_redacted_values(v) for v in value]
    return value

def _settings_list_key(item: dict):
    if not isinstance(item, dict):
        return None
    for key in ("policy_name", "monitor_name", "group_name", "name", "id"):
        val = item.get(key)
        if val not in (None, ""):
            return str(val)
    return None

def _settings_merge_values(current, incoming):
    if isinstance(current, dict) and isinstance(incoming, dict):
        merged = copy.deepcopy(current)
        for k, v in incoming.items():
            if k in SETTINGS_BACKUP_EXCLUDED_KEYS:
                continue
            merged[k] = _settings_merge_values(merged.get(k), v) if k in merged else copy.deepcopy(v)
        return merged
    if isinstance(current, list) and isinstance(incoming, list):
        merged = copy.deepcopy(current)
        index = {}
        for i, item in enumerate(merged):
            key = _settings_list_key(item)
            if key is not None:
                index[key] = i
        for item in incoming:
            key = _settings_list_key(item)
            if key is not None and key in index:
                merged[index[key]] = _settings_merge_values(merged[index[key]], item)
            elif item not in merged:
                merged.append(copy.deepcopy(item))
        return merged
    return copy.deepcopy(incoming)

def _settings_apply_import(current_config: dict, incoming_config: dict, mode: str) -> dict:
    current_config = current_config or {}
    incoming_config = incoming_config or {}
    incoming_config = {k: v for k, v in incoming_config.items() if k not in SETTINGS_BACKUP_EXCLUDED_KEYS}
    if mode == "replace":
        return copy.deepcopy(incoming_config)
    return _settings_merge_values(current_config, incoming_config)

def _settings_count_summary(config: dict) -> dict:
    config = config or {}
    return {
        "failover": len(config.get("failover_policies", []) or []),
        "lb": len(config.get("load_balancer_policies", []) or []),
        "monitors": len(config.get("standalone_monitors", []) or []),
        "groups": len(config.get("monitoring_groups", []) or []),
        "health_interval": get_health_check_interval_seconds(config),
    }

def _settings_provider_warnings(metadata: dict) -> list[str]:
    warnings = []
    backup_accounts = metadata.get("provider_accounts") or {}
    current_accounts = _settings_backup_provider_accounts()
    labels = {
        "cloudflare": "Cloudflare",
        "arvan": "ArvanCloud",
        "hetzner_cloud": "Hetzner Cloud",
    }
    for provider, names in backup_accounts.items():
        if not isinstance(names, list):
            continue
        missing = sorted(set(map(str, names)) - set(map(str, current_accounts.get(provider, []))))
        if missing:
            warnings.append(f"⚠️ اکانت‌های {labels.get(provider, provider)} داخل این سرور پیدا نشدند: <code>{escape_html(', '.join(missing))}</code>")
    return warnings

def build_settings_import_summary(incoming_config: dict, mode: str, metadata: dict | None = None, current_config: dict | None = None) -> str:
    metadata = metadata or {}
    current = _settings_count_summary(current_config or load_config() or {})
    incoming = _settings_count_summary(incoming_config or {})
    mode_text = {"dry_run": "بررسی بدون اعمال", "merge": "ادغام با تنظیمات فعلی", "replace": "جایگزینی تنظیمات فعلی"}.get(mode, mode)
    lines = [
        "📦 <b>خلاصه Import تنظیمات</b>",
        f"حالت: <b>{escape_html(mode_text)}</b>",
        "",
        "<b>فعلی → فایل بکاپ</b>",
        f"Failover: <code>{current['failover']}</code> → <code>{incoming['failover']}</code>",
        f"Load Balancer: <code>{current['lb']}</code> → <code>{incoming['lb']}</code>",
        f"مانیتور مستقل: <code>{current['monitors']}</code> → <code>{incoming['monitors']}</code>",
        f"گروه مانیتورینگ: <code>{current['groups']}</code> → <code>{incoming['groups']}</code>",
        f"Health Check: <code>{format_health_interval(current['health_interval'])}</code> → <code>{format_health_interval(incoming['health_interval'])}</code>",
    ]
    if metadata.get("created_at"):
        lines.append(f"زمان بکاپ: <code>{escape_html(str(metadata.get('created_at')))}</code>")
    if metadata.get("bot_flavor"):
        lines.append(f"نوع فایل: <code>{escape_html(str(metadata.get('bot_flavor')))}</code>")
    warnings = _settings_provider_warnings(metadata)
    if warnings:
        lines.append("")
        lines.extend(warnings)
    if mode == "replace":
        lines.append("\n⚠️ در حالت جایگزینی، تنظیمات فعلی با محتوای فایل بکاپ عوض می‌شود. قبل از اعمال، یک نسخه پشتیبان داخلی ساخته می‌شود.")
    elif mode == "merge":
        lines.append("\nدر حالت ادغام، آیتم‌های هم‌نام بروزرسانی و آیتم‌های جدید اضافه می‌شوند.")
    else:
        lines.append("\nاین فقط بررسی است و چیزی اعمال نشده.")
    return "\n".join(lines)

def _settings_make_pre_import_backup(current_config: dict) -> str | None:
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        ts = datetime.utcnow().strftime("%Y%m%d-%H%M%S")
        path = os.path.join(BACKUP_DIR, f"config_pre_settings_import_{ts}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(current_config or {}, f, ensure_ascii=False, indent=2)
        return path
    except Exception as e:
        logger.error(f"Could not create pre-import config backup: {e}", exc_info=True)
        return None

async def settings_backup_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query:
        await query.answer()
    text = (
        "📦 <b>Export / Import تنظیمات</b>\n\n"
        "از این بخش می‌تونی تنظیمات ربات رو خروجی بگیری یا روی نصب دیگر وارد کنی.\n\n"
        "✅ خروجی شامل policyها، Load Balancer، مانیتورهای مستقل، گروه‌های مانیتورینگ، تنظیم Health Check و تنظیمات عمومی است.\n"
        "🔐 API Key و Tokenها داخل خروجی ذخیره نمی‌شوند و باید روی سرور مقصد از طریق .env یا اسکریپت نصب تنظیم شوند."
    )
    buttons = [
        [InlineKeyboardButton("📤 Export تنظیمات", callback_data="settings_export")],
        [InlineKeyboardButton("🧪 بررسی فایل بدون اعمال", callback_data="settings_import_start|dry_run")],
        [InlineKeyboardButton("📥 Import به‌صورت Merge", callback_data="settings_import_start|merge")],
        [InlineKeyboardButton("♻️ Import به‌صورت Replace", callback_data="settings_import_start|replace")],
        [InlineKeyboardButton(get_text('buttons.back_to_list', get_user_lang(context)), callback_data="back_to_settings_main")],
    ]
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons), parse_mode="HTML")

async def settings_export_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    payload = build_settings_backup_payload()
    ts = datetime.utcnow().strftime("%Y%m%d-%H%M%S")
    filename = f"cfbot_settings_backup_{payload.get('bot_flavor', 'bot')}_{ts}.json"
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    bio = io.BytesIO(raw)
    bio.name = filename
    await query.message.reply_document(
        document=bio,
        filename=filename,
        caption="📦 بکاپ تنظیمات آماده شد.\n🔐 API Key و Tokenها داخل فایل نیستند."
    )

async def settings_import_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    mode = query.data.split('|', 1)[1]
    context.user_data['state'] = 'awaiting_settings_import_file'
    context.user_data['settings_import_mode'] = mode
    mode_text = {"dry_run": "بررسی بدون اعمال", "merge": "Merge", "replace": "Replace"}.get(mode, mode)
    text = (
        f"📥 حالت انتخاب‌شده: <b>{escape_html(mode_text)}</b>\n\n"
        "حالا فایل JSON بکاپ تنظیمات را همینجا ارسال کن.\n\n"
        "نکته: برای Restore رکوردهای DNS از این بخش استفاده نکن؛ این بخش مخصوص تنظیمات ربات است."
    )
    buttons = [[InlineKeyboardButton(get_text('buttons.cancel_action', get_user_lang(context)), callback_data="settings_backup_menu")]]
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons), parse_mode="HTML")

async def settings_import_apply_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    mode = query.data.split('|', 1)[1]
    incoming_config = context.user_data.get('settings_import_pending_config')
    if not isinstance(incoming_config, dict):
        await query.answer("❌ فایل import در حافظه پیدا نشد. دوباره فایل را ارسال کن.", show_alert=True)
        await settings_backup_menu_callback(update, context)
        return
    current_config = load_config() or {}
    backup_path = _settings_make_pre_import_backup(current_config)
    if not backup_path:
        await send_or_edit(update, context, get_text('messages.backup_failed_safe', lang))
        return
    new_config = _settings_apply_import(current_config, incoming_config, mode)
    for key in ('failover_policies', 'load_balancer_policies'):
        for policy in new_config.get(key, []):
            prior = find_policy(current_config, policy.get('policy_id'))
            if not prior or policy_version(prior) != policy_version(policy):
                policy.pop('dns_retry', None)
                policy.pop('pending_primary_change', None)
                policy.pop('policy_id', None)
    save_config(new_config)
    await reschedule_health_check_job(context.application, get_health_check_interval_seconds(new_config), first_seconds=15)
    context.user_data.pop('settings_import_pending_config', None)
    context.user_data.pop('settings_import_pending_metadata', None)
    context.user_data.pop('settings_import_pending_mode', None)
    context.user_data.pop('settings_import_mode', None)
    context.user_data.pop('state', None)
    backup_note = f"\n\nنسخه قبل از import ذخیره شد: <code>{escape_html(backup_path)}</code>" if backup_path else ""
    text = "✅ تنظیمات با موفقیت اعمال شد." + backup_note
    buttons = [[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="back_to_settings_main")]]
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons), parse_mode="HTML")

async def _handle_settings_import_document(update: Update, context: ContextTypes.DEFAULT_TYPE, file_content: bytes | bytearray):
    lang = get_user_lang(context)
    mode = context.user_data.get('settings_import_mode') or 'dry_run'
    try:
        payload = json.loads(file_content)
    except Exception:
        await update.message.reply_text("❌ فایل JSON معتبر نیست.")
        return True
    incoming_config, err, metadata = _settings_import_extract_config(payload)
    if err:
        context.user_data.pop('state', None)
        context.user_data.pop('settings_import_mode', None)
        await update.message.reply_text(err, parse_mode="HTML")
        return True
    summary = build_settings_import_summary(incoming_config, mode, metadata, load_config() or {})
    if mode == 'dry_run':
        context.user_data.pop('state', None)
        context.user_data.pop('settings_import_mode', None)
        buttons = [[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="settings_backup_menu")]]
        await update.message.reply_text(summary, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")
        return True
    context.user_data['settings_import_pending_config'] = incoming_config
    context.user_data['settings_import_pending_metadata'] = metadata
    context.user_data['settings_import_pending_mode'] = mode
    context.user_data.pop('state', None)
    context.user_data.pop('settings_import_mode', None)
    apply_text = "✅ اعمال Merge" if mode == 'merge' else "⚠️ تأیید Replace"
    buttons = [
        [InlineKeyboardButton(apply_text, callback_data=f"settings_import_apply|{mode}")],
        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="settings_backup_menu")],
    ]
    await update.message.reply_text(summary, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")
    return True

async def show_settings_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, force_new_message: bool = False):
    lang = get_user_lang(context)

    buttons = [
        [InlineKeyboardButton(get_text('buttons.standalone_monitoring', lang), callback_data="monitors_menu")],
        [InlineKeyboardButton(get_text('buttons.manage_failover_policies', lang), callback_data="settings_failover_policies")],
        [InlineKeyboardButton(get_text('buttons.manage_lb_policies', lang), callback_data="settings_lb_policies")],
        [InlineKeyboardButton(get_text('buttons.monitoring_groups', lang), callback_data="groups_menu")],
        [InlineKeyboardButton("⏱ تنظیم زمان Health Check", callback_data="health_interval_menu")],
        [InlineKeyboardButton(get_text('buttons.cidr_settings', lang), callback_data='cidr_settings')],
        [InlineKeyboardButton("📦 Export / Import تنظیمات", callback_data="settings_backup_menu")],
        [
            InlineKeyboardButton(get_text('buttons.get_status', lang), callback_data="status_refresh"),
            InlineKeyboardButton(get_text('buttons.reporting_and_stats', lang), callback_data="reporting_menu")
        ],
        [InlineKeyboardButton(get_text('buttons.manage_notifications', lang), callback_data="settings_notifications")],
        [InlineKeyboardButton(get_text('buttons.hetzner_cloud_manager', lang), callback_data="hcloud_menu")],
    ]

    if is_super_admin(update):
        buttons.insert(3, [InlineKeyboardButton(get_text('buttons.user_management', lang), callback_data="user_management_menu")])

    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="back_to_records_list")])

    reply_markup = InlineKeyboardMarkup(buttons)
    text = get_text('messages.settings_menu', lang)
    await send_or_edit(update, context, text, reply_markup)

async def go_to_main_list_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    clear_state(context)

    await display_account_list(update, context, force_new_message=True)
async def go_to_settings_from_startup_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    await show_settings_menu(update, context, force_new_message=True)

async def go_to_settings_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show_settings_menu(update, context)

async def back_to_settings_main_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop('edit_policy_index', None)
    context.user_data.pop('editing_policy_type', None)

    await show_settings_menu(update, context)

async def settings_failover_policies_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, **kwargs):
    query = update.callback_query
    if query: await query.answer()
    lang = get_user_lang(context)
    _clear_add_policy_state(context)

    try:
        if query: await query.answer()
    except error.BadRequest as e:
        if "Query is too old" not in str(e): raise e

    context.user_data.pop('edit_policy_index', None)
    context.user_data.pop('editing_policy_type', None)

    config = load_config()
    policies = config.get("failover_policies", [])
    buttons = []

    if not policies:
        policies_text = get_text('messages.no_policies', lang)
    else:
        policies_text = ""
        for i, policy in enumerate(policies):
            safe_name = escape_html(policy.get('policy_name', 'N/A'))
            safe_ip = escape_html(policy.get('primary_ip', 'N/A'))
            policies_text += f"<b>{i+1}. {safe_name}</b>\n<code>{safe_ip}</code>\n\n"
            buttons.append([InlineKeyboardButton(f"{i+1}. {policy.get('policy_name', 'N/A')}", callback_data=f"failover_policy_view|{policy['policy_id']}")])

    text = get_text('messages.policies_list_menu', lang, policies_text=policies_text)
    buttons.append([InlineKeyboardButton(get_text('buttons.add_policy', lang), callback_data="failover_policy_add_start")])
    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="back_to_settings_main")])

    try:
        if query: await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")
        else: await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")
    except error.BadRequest as e:
        if "Message is not modified" not in str(e): raise e

async def lb_policy_add_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts the process of adding a new Load Balancing policy."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    context.user_data['add_policy_type'] = 'lb'
    context.user_data['new_policy_data'] = {
        'rotation_algorithm': 'round_robin'
    }
    context.user_data['add_policy_step'] = 'name'
    await query.edit_message_text(get_text('prompts.enter_lb_policy_name', lang))

async def _display_lb_record_selection(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Helper function to display the record selection menu for the LB add flow."""
    query = update.callback_query
    lang = get_user_lang(context)

    all_records = context.user_data['lb_add_from_list_records_cache']
    selected = context.user_data['lb_add_from_list_selected']
    zone_name = context.user_data['lb_add_from_list_zone_name']

    buttons = []
    for record in all_records:
        short_name = get_short_name(record['name'], zone_name)
        check_icon = "✅" if record['name'] in selected else "▫️"
        button_text = f"{check_icon} {record.get('type', '')} {short_name}"
        buttons.append([InlineKeyboardButton(button_text, callback_data=f"lb_add_item_list_toggle_record|{record['name']}")])

    buttons.append([InlineKeyboardButton(get_text('buttons.confirm_selection', lang, count=len(selected)), callback_data="lb_add_item_list_confirm")])
    buttons.append([InlineKeyboardButton(get_text('buttons.cancel', lang), callback_data="lb_ip_list_menu")])

    await query.edit_message_text(
        get_text('prompts.select_records_for_lb_pool', lang),
        reply_markup=InlineKeyboardMarkup(buttons)
    )

async def lb_policy_set_account_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles account selection when adding a new LB policy."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    if context.user_data.get('add_policy_type') != 'lb':
        await query.edit_message_text("Error: Invalid context. Please start over."); return

    provider, nickname = parse_provider_account_callback(query.data)
    context.user_data['new_policy_data']['provider'] = provider
    context.user_data['new_policy_data']['account_nickname'] = nickname
    token = get_account_token(provider, nickname)
    if not token:
        await query.edit_message_text("Error: Account token not found."); return

    await query.edit_message_text("Fetching zones/domains, please wait...")
    zones = await get_provider_zones(provider, token)
    if not zones:
        await query.edit_message_text("No zones/domains found for this account."); return

    config = load_config()
    aliases = config.get('zone_aliases', {})

    sorted_zones = sorted(zones, key=lambda z: aliases.get(z['id'], z['name']))

    buttons = []
    for zone in sorted_zones:
        button_text = aliases.get(zone['id'], zone['name'])
        buttons.append([InlineKeyboardButton(button_text, callback_data=f"lb_policy_set_zone|{zone['name']}")])

    context.user_data['add_policy_step'] = 'zone_name'
    await query.edit_message_text(get_text('prompts.choose_zone_for_policy', lang), reply_markup=InlineKeyboardMarkup(buttons))

async def display_lb_ip_management_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays an interactive menu for managing IPs in a Load Balancer pool."""
    query = update.callback_query
    if query:
        await query.answer()

    lang = get_user_lang(context)

    try:
        policy_index = context.user_data.get('edit_policy_index')
        if policy_index is None:
            await send_or_edit(update, context, get_text('messages.session_expired_error', lang))
            return

        config = load_config()
        policy = config['load_balancer_policies'][policy_index]
        policy_name = policy.get('policy_name', 'N/A')
        ips_with_weights = normalize_ip_list(policy.get('ips', []))

    except (IndexError, KeyError):
        await send_or_edit(update, context, get_text('messages.error_policy_not_found', lang))
        return

    message_parts = [get_text('messages.lb_ip_management_header', lang, policy_name=escape_html(policy_name))]
    buttons = []

    if not ips_with_weights:
        message_parts.append(get_text('messages.lb_ip_management_no_ips', lang))
    else:
        sorted_ips = sorted(ips_with_weights, key=lambda x: x['ip'])
        for ip_info in sorted_ips:
            original_index = ips_with_weights.index(ip_info)
            ip = ip_info['ip']
            weight = ip_info['weight']

            message_parts.append(get_text('messages.lb_ip_management_list_item', lang, ip=ip, weight=weight))

            buttons.append([
                InlineKeyboardButton(get_text('buttons.edit_ip_address', lang), callback_data=f"lb_ip_edit_address_start|{original_index}"),
                InlineKeyboardButton(get_text('buttons.edit_ip_weight', lang), callback_data=f"lb_ip_edit_weight_start|{original_index}"),
                InlineKeyboardButton(get_text('buttons.delete_ip', lang, ip=''), callback_data=f"lb_ip_delete_start|{original_index}")
            ])

    buttons.append([InlineKeyboardButton(get_text('buttons.add_new_ip', lang), callback_data="lb_ip_add_start")])
    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_edit_menu_button', lang), callback_data=f"lb_policy_edit|{policy['policy_id']}")])

    await send_or_edit(update, context, "\n".join(message_parts), reply_markup=InlineKeyboardMarkup(buttons))

async def lb_ip_list_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, force_new_message: bool = False, config_data: dict = None):
    """(Step 1) Displays a list of IPs/Hostnames in the pool."""
    query = update.callback_query
    if query and not getattr(query, 'is_dummy', False):
        await query.answer()

    lang = get_user_lang(context)
    try:
        policy_index = context.user_data['edit_policy_index']
        config = config_data if config_data is not None else load_config()
        policy = config['load_balancer_policies'][policy_index]
        policy_name = policy.get('policy_name', 'N/A')
        ip_items = policy.get('ips', [])
    except (IndexError, KeyError):
        await send_or_edit(update, context, get_text('messages.error_policy_not_found', lang), force_new_message=force_new_message)
        return

    message = get_text('messages.lb_ip_management_header', lang, policy_name=escape_html(policy_name))
    buttons = []
    if not ip_items:
        message += "\n" + get_text('messages.lb_ip_management_no_ips', lang)
    else:
        sorted_items = sorted(ip_items, key=lambda x: x.get('value', ''))
        for item in sorted_items:
            original_index = -1
            try:
                original_index = ip_items.index(item)
            except ValueError:
                continue

            status_icon = "✅" if item.get('enabled', True) else "❌"
            type_icon = "🌐" if item.get('type') == 'hostname' else "🔌"
            value = item.get('value', 'N/A')
            weight = item.get('weight', 1)

            button_text = f"{status_icon} {type_icon} {value} (Weight: {weight})"
            buttons.append([InlineKeyboardButton(button_text, callback_data=f"lb_ip_select|{original_index}")])

    buttons.append([InlineKeyboardButton(get_text('buttons.add_new_ip', lang), callback_data="lb_ip_add_start")])
    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_edit_menu_button', lang), callback_data=f"lb_policy_edit|{policy['policy_id']}")])

    await send_or_edit(update, context, message, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML", force_new_message=force_new_message)

async def lb_ip_edit_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, force_new_message: bool = False):
    """(Step 2) Displays the edit menu for a specific selected IP/Hostname."""
    query = update.callback_query
    if query and not getattr(query, 'is_dummy', False):
        await query.answer()

    lang = get_user_lang(context)
    try:
        ip_index = -1
        if query and query.data and "lb_ip_select|" in query.data:
            ip_index = int(query.data.split('|')[1])

        if ip_index == -1: raise KeyError("Could not determine which item to edit.")

        policy_index = context.user_data['edit_policy_index']
        config = load_config()
        item_info = config['load_balancer_policies'][policy_index]['ips'][ip_index]

        context.user_data['lb_ip_action_index'] = ip_index

        is_enabled = item_info.get('enabled', True)
        status_text = "Enabled" if is_enabled else "Disabled"
        toggle_button_text = "❌ Disable" if is_enabled else "✅ Enable"

        value = item_info.get('value', 'N/A')
        weight = item_info.get('weight', 1)
        text = get_text('messages.edit_lb_item_header', lang, value=value, weight=weight, status=status_text)

        buttons = [
            [InlineKeyboardButton(toggle_button_text, callback_data="lb_ip_toggle_enable")],
            [InlineKeyboardButton(get_text('buttons.edit_lb_item_value', lang), callback_data=f"lb_ip_edit_start|address")],
            [InlineKeyboardButton(get_text('buttons.edit_ip_weight', lang), callback_data=f"lb_ip_edit_start|weight")],
            [InlineKeyboardButton(get_text('buttons.delete_this_ip', lang), callback_data=f"lb_ip_delete_prompt|{ip_index}")],
            [InlineKeyboardButton(get_text('buttons.back_to_ip_list', lang), callback_data="lb_ip_list_menu")]
        ]

        await send_or_edit(update, context, text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML", force_new_message=force_new_message)

    except (IndexError, KeyError, ValueError):
        await send_or_edit(update, context, get_text('messages.session_expired_error', lang))

async def lb_ip_add_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Presents options for adding a new item to the pool: manually or from a list."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    context.user_data['lb_selection_is_editing'] = False
    context.user_data.pop('lb_ip_action_index', None)

    buttons = [
        [InlineKeyboardButton(get_text('buttons.lb_add_manual', lang), callback_data="lb_add_item_manual")],
        [InlineKeyboardButton(get_text('buttons.lb_add_from_list', lang), callback_data="lb_add_item_list_start_account")],
        [InlineKeyboardButton(get_text('buttons.cancel', lang), callback_data="lb_ip_list_menu")]
    ]

    await query.edit_message_text(
        get_text('messages.lb_add_item_prompt', lang),
        reply_markup=InlineKeyboardMarkup(buttons)
    )

async def lb_add_item_manual_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles the 'Type Manually' option, prompting the user for text input."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        for key in ['add_step', 'edit_policy_field', 'state', 'lb_ip_action_index']:
            context.user_data.pop(key, None)

        context.user_data['state'] = 'awaiting_lb_new_ip'

        text = get_text('prompts.enter_new_lb_items', lang)
        buttons = [[InlineKeyboardButton(get_text('buttons.cancel', lang), callback_data="lb_ip_list_menu")]]

        context.user_data['last_callback_query'] = query

        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")
    except KeyError:
        await query.edit_message_text(get_text('messages.session_expired_error', lang))

async def lb_add_item_list_start_account_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts the 'Select from Records' flow for both adding and editing."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        policy_index = context.user_data['edit_policy_index']
        context.user_data['lb_add_from_list_policy_index'] = policy_index

        context.user_data['record_selection_purpose'] = 'pool_items'
        context.user_data['policy_selected_records'] = []

    except KeyError:
        logger.error("KeyError for 'edit_policy_index' at the start of lb_add_item_list_start_account_callback.")
        await query.edit_message_text(get_text('messages.session_expired_error', lang))
        return

    context.user_data['lb_selection_mode'] = 'edit'
    context.user_data['lb_add_from_list_flow'] = 'selecting_account'

    buttons = []
    for nickname in CF_ACCOUNTS.keys():
        buttons.append([InlineKeyboardButton(nickname, callback_data=f"lb_add_item_list_select_account|{nickname}")])

    buttons.append([InlineKeyboardButton(get_text('buttons.cancel', lang), callback_data="lb_ip_list_menu")])

    text = get_text('prompts.choose_cf_account', lang)
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons))

async def lb_add_item_list_select_account_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles account selection and shows the list of zones for that account."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        nickname = query.data.split('|')[1]
        token = CF_ACCOUNTS.get(nickname)
        if not token:
            await query.edit_message_text("Error: Account token not found.")
            return

        await query.edit_message_text(get_text('messages.fetching_zones', lang))
        zones = await get_all_zones(token)
        if not zones:
            await query.edit_message_text("No zones found for this account.")
            return

        context.user_data['lb_add_from_list_flow'] = 'selecting_zone'
        context.user_data['lb_add_from_list_token'] = token
        context.user_data['lb_add_from_list_zones_cache'] = zones

        config = load_config()
        aliases = config.get('zone_aliases', {})
        sorted_zones = sorted(zones, key=lambda z: aliases.get(z['id'], z['name']))

        buttons = []
        for zone in sorted_zones:
            button_text = aliases.get(zone['id'], zone['name'])
            buttons.append([InlineKeyboardButton(button_text, callback_data=f"lb_add_item_list_select_zone|{zone['id']}")])

        buttons.append([InlineKeyboardButton(get_text('buttons.cancel', lang), callback_data="lb_ip_list_menu")])

        await query.edit_message_text(get_text('prompts.choose_zone_for_policy', lang), reply_markup=InlineKeyboardMarkup(buttons))

    except (IndexError, KeyError):
        await query.edit_message_text(get_text('messages.session_expired_error', lang))

async def lb_add_item_list_select_zone_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles zone selection and displays the records for that zone."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        zone_id = query.data.split('|')[1]
        token = context.user_data['lb_add_from_list_token']

        zones_cache = context.user_data.get('lb_add_from_list_zones_cache', [])
        zone_name = next((z['name'] for z in zones_cache if z['id'] == zone_id), None)
        if not zone_name:
            raise ValueError("Zone name not found in cache.")

        await query.edit_message_text(get_text('messages.fetching_records', lang))

        all_records_raw = await get_provider_dns_records(context.user_data.get('lb_add_from_list_provider', get_current_provider(context)), token, zone_id)
        selectable_records = [r for r in all_records_raw if str(r.get('type', '')).upper() in ['A', 'AAAA', 'CNAME']]

        if not selectable_records:
            await query.edit_message_text(f"No A, AAAA, or CNAME records found in zone '{zone_name}'.")
            return

        context.user_data['lb_add_from_list_flow'] = 'selecting_records'
        context.user_data['lb_add_from_list_records_cache'] = selectable_records
        context.user_data['lb_add_from_list_selected'] = []
        context.user_data['lb_add_from_list_zone_name'] = zone_name

        await _display_lb_record_selection(update, context)

    except (IndexError, KeyError, ValueError):
        await query.edit_message_text(get_text('messages.session_expired_error', lang))

async def lb_add_item_list_toggle_record_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Toggles the selection of a record."""
    query = update.callback_query
    await query.answer()

    try:
        record_name = query.data.split('|', 1)[1]
        selected = context.user_data.get('lb_add_from_list_selected', [])

        if record_name in selected:
            selected.remove(record_name)
        else:
            selected.append(record_name)

        context.user_data['lb_add_from_list_selected'] = selected

        await _display_lb_record_selection(update, context)

    except (IndexError, KeyError):
        await query.edit_message_text(get_text('messages.session_expired_error', lang))

async def lb_add_item_list_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Confirms record selection and adds/updates them in the config."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        selected_short_names = context.user_data.get('lb_add_from_list_selected', [])
        if not selected_short_names:
            await query.answer(get_text('errors.select_at_least_one_record', lang), show_alert=True)
            return

        policy_index = context.user_data.get('lb_add_from_list_policy_index')
        if policy_index is None:
            policy_index = context.user_data.get('edit_policy_index')
        if policy_index is None:
            raise KeyError("Policy index not found in context.")

        config = load_config()
        policy = config['load_balancer_policies'][policy_index]

        zone_name = policy.get('zone_name')
        if not zone_name:
            raise ValueError("Zone name not found in the policy being edited.")

        is_editing = context.user_data.get('lb_selection_is_editing', False)

        if is_editing:
            edit_index = context.user_data.get('lb_ip_action_index')
            if edit_index is None:
                raise KeyError("Edit mode is active but no edit_index was found.")
            if len(selected_short_names) > 1:
                await query.answer(get_text('errors.edit_one_record_from_list', lang), show_alert=True)
                return

            short_name = selected_short_names[0]
            full_name = zone_name if short_name == '@' else f"{short_name}.{zone_name}"

            old_item = policy['ips'][edit_index]
            new_item = {
                "type": "hostname",
                "value": full_name,
                "weight": old_item.get('weight', 1),
                "enabled": old_item.get('enabled', True)
            }
            policy['ips'][edit_index] = new_item
        else:
            new_items = []
            for short_name in selected_short_names:
                full_name = zone_name if short_name == '@' else f"{short_name}.{zone_name}"
                new_items.append({
                    "type": "hostname",
                    "value": full_name,
                    "weight": 1,
                    "enabled": True
                })
            policy.setdefault('ips', []).extend(new_items)

        save_config(config)

        for key in list(context.user_data.keys()):
            if key.startswith('lb_add_from_list_') or key == 'lb_ip_action_index' or key == 'lb_selection_is_editing':
                del context.user_data[key]

        await query.answer(get_text('messages.pool_updated_successfully', lang), show_alert=True)
        await lb_ip_list_menu(update, context, config_data=config)

    except (IndexError, KeyError, ValueError) as e:
        logger.error(f"Error in lb_add_item_list_confirm_callback: {e}", exc_info=True)
        await query.edit_message_text(get_text('messages.session_expired_error', lang))

async def lb_ip_edit_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Presents options for editing an item's value: manually or from a list."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    edit_type = query.data.split('|')[1]

    if edit_type == 'address':
        try:
            ip_index = context.user_data['lb_ip_action_index']
            context.user_data['lb_selection_is_editing'] = True

            buttons = [
                [InlineKeyboardButton(get_text('buttons.lb_add_manual', lang), callback_data="lb_edit_item_manual")],
                [InlineKeyboardButton(get_text('buttons.lb_add_from_list', lang), callback_data="lb_add_item_list_start_account")],
                [InlineKeyboardButton(get_text('buttons.cancel', lang), callback_data=f"lb_ip_select|{ip_index}")]
            ]

            await query.edit_message_text(
                get_text('messages.lb_edit_item_prompt', lang),
                reply_markup=InlineKeyboardMarkup(buttons)
            )
        except KeyError:
            await query.edit_message_text(get_text('messages.session_expired_error', lang))

    elif edit_type == 'weight':
        try:
            ip_index = context.user_data['lb_ip_action_index']
            policy_index = context.user_data['edit_policy_index']
            config = load_config()
            item_info = config['load_balancer_policies'][policy_index]['ips'][ip_index]

            context.user_data.pop('state', None)
            context.user_data['state'] = 'awaiting_lb_ip_weight'

            text = get_text('prompts.enter_new_weight_for_ip', lang, ip=item_info.get('value'))
            buttons = [[InlineKeyboardButton(get_text('buttons.cancel', lang), callback_data=f"lb_ip_select|{ip_index}")]]

            context.user_data['last_callback_query'] = query
            await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")
        except (IndexError, KeyError):
            await query.edit_message_text(get_text('messages.session_expired_error', lang))

async def lb_edit_item_manual_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles the 'Type Manually' option for editing an item."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        ip_index = context.user_data['lb_ip_action_index']
        policy_index = context.user_data['edit_policy_index']
        config = load_config()
        item_info = config['load_balancer_policies'][policy_index]['ips'][ip_index]

        context.user_data.pop('state', None)

        context.user_data['state'] = 'awaiting_lb_ip_address'

        text = get_text('prompts.enter_new_lb_item_value', lang, old_value=item_info.get('value'))
        buttons = [[InlineKeyboardButton(get_text('buttons.cancel', lang), callback_data=f"lb_ip_select|{ip_index}")]]

        context.user_data['last_callback_query'] = query
        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")
    except (IndexError, KeyError):
        await query.edit_message_text(get_text('messages.session_expired_error', lang))

async def lb_ip_delete_prompt_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Asks for confirmation before deleting an IP/Hostname from the pool."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    try:
        ip_index_to_delete = int(query.data.split('|')[1])

        policy_index = context.user_data['edit_policy_index']
        config = load_config()

        item_to_delete = config['load_balancer_policies'][policy_index]['ips'][ip_index_to_delete]
        value_to_delete = item_to_delete.get('value', 'N/A')

        text = get_text('prompts.confirm_delete_lb_item', lang, value=value_to_delete)

        buttons = [
            [InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=f"lb_ip_delete_confirm|{ip_index_to_delete}")],
            [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"lb_ip_select|{ip_index_to_delete}")]
        ]
        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")
    except (IndexError, KeyError, ValueError):
        await query.edit_message_text(get_text('messages.session_expired_error', lang))

async def lb_ip_delete_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Deletes the selected IP/Hostname, sends a temporary message, and refreshes the list."""
    query = update.callback_query
    await query.answer()

    lang = get_user_lang(context)

    try:
        ip_index_to_delete = int(query.data.split('|')[1])
        policy_index = context.user_data.get('edit_policy_index')

        if policy_index is None:
            raise KeyError("Session data missing.")
        config = load_config()
        deleted_item = config['load_balancer_policies'][policy_index]['ips'].pop(ip_index_to_delete)
        save_config(config)
        success_text = get_text('messages.lb_item_deleted_successfully', lang, value=deleted_item.get('value'))
        temp_msg = await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"✅ {success_text}"
        )

        await asyncio.sleep(3)

        try:
            await temp_msg.delete()
        except Exception:
            pass
        await lb_ip_list_menu(update, context, config_data=config)

    except (IndexError, KeyError, ValueError) as e:
        logger.error(f"Error in lb_ip_delete_confirm_callback: {e}", exc_info=True)
        await context.bot.send_message(chat_id=update.effective_chat.id, text=get_text('messages.session_expired_error', lang))

async def lb_ip_toggle_enable_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Toggles the enabled status of a specific IP in a Load Balancer pool."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    try:
        ip_index = context.user_data['lb_ip_action_index']
        policy_index = context.user_data['edit_policy_index']

        config = load_config()
        policy = config['load_balancer_policies'][policy_index]
        ip_info = policy['ips'][ip_index]

        current_status = ip_info.get('enabled', True)
        new_status = not current_status
        ip_info['enabled'] = new_status

        save_config(config)

        await query.message.delete()
        await lb_ip_list_menu(update, context, force_new_message=True, config_data=config)

    except (IndexError, KeyError):
        await context.bot.send_message(chat_id=update.effective_chat.id, text=get_text('messages.session_expired_error', lang))

async def lb_policy_edit_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, force_new_message: bool = False):
    query = update.callback_query
    if query: await query.answer()
    lang = get_user_lang(context)

    try:
        config = load_config()
        policy_index = select_policy(context, query, config, 'lb')
        policy = config['load_balancer_policies'][policy_index]
        policy_id = policy['policy_id']
        current_algo = policy.get('rotation_algorithm', 'random')
        algo_name_display = "Random" if current_algo == 'random' else "Round-Robin"
        algo_text = get_text('buttons.change_algorithm', lang, algo_name=algo_name_display)

    except (IndexError, ValueError, KeyError):
        await context.bot.send_message(chat_id=update.effective_chat.id, text=get_text('messages.error_policy_not_found', lang))
        return

    buttons = [
        [InlineKeyboardButton(get_text('buttons.edit_lb_policy_name', lang), callback_data=f"lb_policy_edit_field|policy_name|{policy_id}"),
         InlineKeyboardButton(get_text('buttons.edit_lb_port', lang), callback_data=f"lb_policy_edit_field|check_port|{policy_id}")],
        [InlineKeyboardButton(get_text('buttons.edit_lb_ips', lang), callback_data=f"lb_policy_edit_field|ips|{policy_id}"),
         InlineKeyboardButton(get_text('buttons.edit_lb_interval', lang), callback_data=f"lb_policy_edit_field|rotation_interval_range|{policy_id}")],
        [InlineKeyboardButton(get_text('buttons.edit_lb_records', lang), callback_data=f"lb_policy_edit_field|record_names|{policy_id}")],
        [InlineKeyboardButton(get_text('buttons.edit_lb_group', lang), callback_data=f"policy_change_group_start|lb|{policy_id}")],
        [InlineKeyboardButton(algo_text, callback_data=f"lb_policy_change_algo|{policy_id}")],
        [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=f"lb_policy_view|{policy_id}")]
    ]

    text = get_text('messages.edit_lb_policy_menu', lang)
    reply_markup = InlineKeyboardMarkup(buttons)

    try:
        if query and not force_new_message:
            await query.edit_message_text(text, reply_markup=reply_markup)
        else:
            await context.bot.send_message(chat_id=update.effective_chat.id, text=text, reply_markup=reply_markup)
    except error.BadRequest as e:
        if "Message is not modified" not in str(e):
            logger.error(f"Error in lb_policy_edit_callback: {e}")

async def lb_policy_edit_field_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles the selection of a field to edit in an LB policy."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    parts = query.data.split('|')
    if (len(parts) != 3 or parts[2] != context.user_data.get('edit_policy_id')
            or context.user_data.get('editing_policy_type') != 'lb'
            or parts[1] not in ('policy_name', 'check_port', 'ips', 'rotation_interval_range', 'record_names')):
        await query.edit_message_text(get_text('messages.session_expired_error', lang))
        return
    field_to_edit = parts[1]
    context.user_data['edit_field_policy_id'] = parts[2]
    context.user_data.pop('edit_policy_field', None)

    if field_to_edit == 'ips':
        await lb_ip_list_menu(update, context)
        return

    if field_to_edit == 'record_names':
        context.user_data['is_editing_policy_records'] = True
        policy_index = context.user_data['edit_policy_index']
        config = load_config()
        policy = config['load_balancer_policies'][policy_index]
        context.user_data['policy_selected_records'] = policy.get('record_names', [])
        await display_records_for_selection(update, context, page=0)
        return

    context.user_data['edit_policy_field'] = field_to_edit

    if field_to_edit == 'rotation_interval_range':
        prompt_key = "prompts.enter_new_lb_rotation_interval_hours"
    else:
        prompt_key = f"prompts.enter_new_lb_{field_to_edit}"

    text_to_send = get_text(prompt_key, lang)
    await send_or_edit(update, context, text_to_send)

async def lb_policy_set_zone_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles zone selection when adding a new LB policy and proceeds to the IP/Hostname input method selection."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    if context.user_data.get('add_policy_type') != 'lb':
        await query.edit_message_text(get_text('messages.session_expired_error', lang))
        return

    zone_name = query.data.split('|')[1]
    context.user_data['new_policy_data']['zone_name'] = zone_name

    context.user_data['add_policy_step'] = 'ask_lb_ips_method'

    text_to_send = get_text('messages.lb_add_item_prompt', lang)
    buttons = [
        [InlineKeyboardButton(get_text('buttons.lb_add_manual', lang), callback_data="add_policy_lb_manual")],
        [InlineKeyboardButton(get_text('buttons.lb_add_from_list', lang), callback_data="add_policy_lb_from_list")],
        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="settings_lb_policies")]
    ]
    await query.edit_message_text(text_to_send, reply_markup=InlineKeyboardMarkup(buttons))

async def settings_lb_policies_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(context)
    _clear_add_policy_state(context)
    context.user_data.pop('edit_policy_index', None)
    context.user_data.pop('editing_policy_type', None)

    config = load_config()
    policies = config.get("load_balancer_policies", [])
    buttons = []

    if not policies:
        policies_text = get_text('messages.no_lb_policies', lang)
    else:
        policies_text = ""
        for i, policy in enumerate(policies):
            safe_name = escape_html(policy.get('policy_name', 'N/A'))
            normalized_ips = normalize_ip_list(policy.get('ips', []))
            ip_strings = [item['ip'] for item in normalized_ips]
            safe_ips = escape_html(", ".join(ip_strings))
            policies_text += f"<b>{i+1}. {safe_name}</b>\n<code>{safe_ips}</code>\n\n"
            buttons.append([InlineKeyboardButton(f"{i+1}. {policy.get('policy_name', 'N/A')}", callback_data=f"lb_policy_view|{policy['policy_id']}")])

    text = get_text('messages.lb_policies_list_menu', lang, policies_text=policies_text)
    buttons.append([InlineKeyboardButton(get_text('buttons.add_lb_policy', lang), callback_data="lb_policy_add_start")])
    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="back_to_settings_main")])

    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def lb_policy_view_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, force_new_message: bool = False):
    query = update.callback_query
    if query: await query.answer()
    lang = get_user_lang(context)

    try:
        config = load_config()
        policy_index = select_policy(context, query, config, 'lb')
        policy = config['load_balancer_policies'][policy_index]
        policy_id = policy['policy_id']
    except (IndexError, ValueError, KeyError):
        if query: await query.edit_message_text(get_text('messages.error_policy_not_found', lang)); return

    is_enabled = policy.get('enabled', True)
    status_text = get_text('messages.status_enabled', lang) if is_enabled else get_text('messages.status_disabled', lang)

    min_h, max_h = policy.get('rotation_min_hours'), policy.get('rotation_max_hours')
    if min_h and max_h:
        if min_h == max_h: interval_text = f"<code>{get_text('messages.interval_display_fixed', lang, hours=min_h)}</code>"
        else: interval_text = f"<code>{get_text('messages.interval_display_random', lang, min_hours=min_h, max_hours=max_h)}</code>"
    else: interval_text = f"<code>{policy.get('rotation_interval_hours', 'N/A')} hours</code>"

    items_in_pool = policy.get('ips', [])
    items_str_list = []
    for item in items_in_pool:
        item_type = item.get('type', 'ip')
        value = item.get('value', 'N/A')
        weight = item.get('weight', 1)
        icon = "🌐" if item_type == 'hostname' else "🔌"
        items_str_list.append(f"{icon} <code>{escape_html(value)}</code> (Weight: {weight})")

    ips_str = "\n".join(items_str_list) or f"<code>{get_text('messages.not_set', lang)}</code>"

    records_str = f"<code>{escape_html(', '.join(policy.get('record_names', [])))}</code>" if policy.get('record_names') else f"<code>{get_text('messages.not_set', lang)}</code>"

    current_algo = policy.get('rotation_algorithm', 'random')
    algo_display_name = "Weighted Random" if current_algo == 'random' else "Weighted Round-Robin"
    algo_field_name = get_text('policy_fields.rotation_algorithm', lang)

    monitoring_group = policy.get('monitoring_group', get_text('messages.not_set', lang))
    is_maintenance = policy.get('maintenance_mode', False)
    maintenance_status_text = get_text('messages.status_enabled', lang) if is_maintenance else get_text('messages.status_disabled', lang)

    details_parts = [
        f"<b>{get_text('policy_fields.name', lang)}:</b> <code>{escape_html(policy.get('policy_name', 'N/A'))}</code>",
        f"<b>{get_text('policy_fields.status', lang)}:</b> {status_text}",
        f"\n<b>{get_text('policy_fields.ip_pool', lang)}:</b>\n{ips_str}\n",
        f"<b>{get_text('policy_fields.rotation_interval', lang)}:</b> {interval_text}",
        f"<b>{algo_field_name}:</b> <code>{algo_display_name}</code>",
        f"<b>{get_text('policy_fields.health_check_port', lang)}:</b> <code>{escape_html(str(policy.get('check_port', 'N/A')))}</code>",
        f"<b>{get_text('policy_fields.monitoring_group', lang)}:</b> <code>{escape_html(monitoring_group)}</code>",
        f"<b>{get_text('policy_fields.provider', lang)}:</b> <code>{escape_html(get_provider_label(get_policy_provider(policy)))}</code>",
        f"<b>{get_text('policy_fields.account', lang)}:</b> <code>{escape_html(policy.get('account_nickname', 'N/A'))}</code>",
        f"<b>{get_text('policy_fields.zone', lang)}:</b> <code>{escape_html(policy.get('zone_name', 'N/A'))}</code>",
        f"<b>{get_text('policy_fields.monitored_records', lang)}:</b> {records_str}",
        f"<b>{get_text('policy_fields.maintenance_mode', lang)}:</b> {maintenance_status_text}"
    ]
    details_text = "\n".join(details_parts)

    toggle_btn_text = get_text('buttons.disable_policy', lang) if is_enabled else get_text('buttons.enable_policy', lang)
    toggle_maint_btn = get_text('buttons.exit_maintenance', lang) if is_maintenance else get_text('buttons.enter_maintenance', lang)
    buttons = [
        [InlineKeyboardButton(get_text('buttons.edit_policy', lang), callback_data=f"lb_policy_edit|{policy_id}"),
         InlineKeyboardButton(toggle_btn_text, callback_data=f"lb_policy_toggle|{policy_id}")],
        [InlineKeyboardButton(get_text('buttons.force_rotate', lang, default="🔄 Force Rotate Now"), callback_data=f"lb_force_rotate|{policy_id}")],
        [InlineKeyboardButton(toggle_maint_btn, callback_data=f"toggle_maintenance|lb|{policy_id}")],
        [InlineKeyboardButton(get_text('buttons.clone_policy', lang), callback_data=f"clone_policy_start|lb|{policy_id}")],
        [InlineKeyboardButton(get_text('buttons.delete_policy', lang), callback_data=f"lb_policy_delete|{policy_id}")],
        [InlineKeyboardButton(get_text('buttons.manual_check', lang), callback_data=f"manual_check|lb|{policy_id}")],
        [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="settings_lb_policies")]
    ]

    await send_or_edit(update, context, details_text, InlineKeyboardMarkup(buttons), force_new_message=force_new_message)

async def lb_policy_toggle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Toggles the enabled status of a Load Balancing policy."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        config = load_config()
        policy_index = policy_position(config, 'lb', query.data.split('|')[1])

        is_enabled = config['load_balancer_policies'][policy_index].get('enabled', True)
        config['load_balancer_policies'][policy_index]['enabled'] = not is_enabled
        reset_policy_health_status(context, config['load_balancer_policies'][policy_index]['policy_id'])
        save_config(config)

        policy_name = config['load_balancer_policies'][policy_index].get('policy_name', 'N/A')
        new_status_key = 'status_enabled' if not is_enabled else 'status_disabled'
        new_status_text = get_text(new_status_key, lang)

        await query.answer(
            text=get_text('messages.policy_status_changed', lang, name=policy_name, status=new_status_text),
            show_alert=True
        )

        await lb_policy_view_callback(update, context)
    except (IndexError, ValueError):
        await query.edit_message_text("Error: Could not toggle LB policy status.")

async def lb_policy_delete_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Asks for confirmation before deleting an LB policy."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    try:
        config = load_config()
        policy_index = policy_position(config, 'lb', query.data.split('|')[1])
        policy_name = config['load_balancer_policies'][policy_index]['policy_name']
    except (IndexError, ValueError):
        await query.edit_message_text(get_text('messages.error_policy_not_found', lang)); return

    buttons = [
        [InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=f"lb_policy_delete_confirm|{config['load_balancer_policies'][policy_index]['policy_id']}")],

        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"lb_policy_view|{config['load_balancer_policies'][policy_index]['policy_id']}")]
    ]

    try:
        await query.edit_message_text(get_text('messages.confirm_delete_policy', lang, name=policy_name), reply_markup=InlineKeyboardMarkup(buttons))
    except error.BadRequest as e:
        if "Message is not modified" not in str(e):
            logger.error(f"Error in lb_policy_delete_callback: {e}")
async def lb_policy_delete_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Deletes an LB policy after confirmation and correctly refreshes the list."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    try:
        config = load_config()
        policy_index = policy_position(config, 'lb', query.data.split('|')[1])
        policy = config['load_balancer_policies'].pop(policy_index)
        reset_policy_health_status(context, policy['policy_id'])
        save_config(config)
    except (IndexError, ValueError):
        await query.edit_message_text(get_text('messages.error_policy_not_found', lang)); return

    await query.answer(get_text('messages.policy_deleted_successfully', lang, name=policy['policy_name']), show_alert=True)

    context.user_data.pop('edit_policy_index', None)
    context.user_data.pop('editing_policy_type', None)

    await settings_lb_policies_callback(update, context)

async def settings_notifications_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query:
        await query.answer()
    await show_settings_notifications_menu(update, context)

async def show_settings_notifications_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays the main menu for notification settings, listing all configurable items."""
    query = update.callback_query
    if query:
        await query.answer()
    lang = get_user_lang(context)
    config = load_config()

    buttons = []
    buttons.append([InlineKeyboardButton(get_text('buttons.default_recipients', lang), callback_data="notification_edit_recipients|__default__")])

    for i, policy in enumerate(config.get("failover_policies", [])):
        policy_name = policy.get('policy_name')
        if policy_name:
            buttons.append([InlineKeyboardButton(get_text('buttons.item_recipients_policy', lang, item_name=policy_name), callback_data=f"notification_edit_recipients|failover|{i}")])

    for i, policy in enumerate(config.get("load_balancer_policies", [])):
        policy_name = policy.get('policy_name')
        if policy_name:
            buttons.append([InlineKeyboardButton(get_text('buttons.item_recipients_lb_policy', lang, item_name=policy_name), callback_data=f"notification_edit_recipients|lb|{i}")])

    for i, monitor in enumerate(config.get("standalone_monitors", [])):
        monitor_name = monitor.get('monitor_name')
        if monitor_name:
            buttons.append([InlineKeyboardButton(get_text('buttons.item_recipients_monitor', lang, item_name=monitor_name), callback_data=f"notification_edit_recipients|monitor|{i}")])

    buttons.append([InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="back_to_settings_main")])

    text = get_text('messages.select_recipient_item_prompt', lang)
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))

async def notification_edit_recipients_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, force_new_message: bool = False):
    """Displays the current recipients for a selected item and options to edit them."""
    query = update.callback_query
    if query:
        await query.answer()
    lang = get_user_lang(context)

    recipient_key = None
    item_name_display = ""
    config = load_config()

    data_parts = []
    if query and query.data and query.data.startswith("notification_edit_recipients|"):
        data_parts = query.data.split('|')

    if len(data_parts) > 1:
        if data_parts[1] == "__default__":
            recipient_key = "__default__"
            item_name_display = get_text('buttons.default_recipients', lang)
        elif len(data_parts) == 3:
            item_type, item_index_str = data_parts[1], data_parts[2]
            try:
                item_index = int(item_index_str)
                item_name = None

                if item_type == "failover":
                    item_name = config['failover_policies'][item_index]['policy_name']
                    recipient_key = f"__policy__{item_name}"
                elif item_type == "lb":
                    item_name = config['load_balancer_policies'][item_index]['policy_name']
                    recipient_key = f"__policy__{item_name}"
                elif item_type == "monitor":
                    item_name = config['standalone_monitors'][item_index]['monitor_name']
                    recipient_key = f"__monitor__{item_name}"

                if item_name:
                    item_name_display = item_name

            except (IndexError, ValueError, KeyError) as e:
                logger.error(f"Error parsing recipient callback data: {e}", exc_info=True)
                await send_or_edit(update, context, get_text('messages.session_expired_try_again', lang))
                return

    if not recipient_key and 'current_recipient_key' in context.user_data:
        recipient_key = context.user_data['current_recipient_key']
        if recipient_key == "__default__":
            item_name_display = get_text('buttons.default_recipients', lang)
        else:
            item_name_display = recipient_key.split('__', 2)[-1]

    if not recipient_key:
        await send_or_edit(update, context, get_text('messages.session_expired_try_again', lang))
        return

    context.user_data['current_recipient_key'] = recipient_key
    recipients_map = config.get("notifications", {}).get("recipients", {})
    members = recipients_map.get(recipient_key, [])
    members_str = ", ".join(f"<code>{member}</code>" for member in members) if members else get_text('messages.no_recipients_configured', lang)
    text = get_text('messages.recipient_edit_header', lang, item_name=escape_html(item_name_display), members_str=members_str)

    buttons = [
        [
            InlineKeyboardButton(get_text('buttons.add_member', lang), callback_data=f"notification_add_member_start"),
            InlineKeyboardButton(get_text('buttons.remove_member', lang), callback_data=f"notification_remove_member_start")
        ],
        [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="settings_notifications")]
    ]
    await send_or_edit(update, context, text, InlineKeyboardMarkup(buttons), force_new_message=force_new_message)

async def notification_add_member_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Prompts the user to enter new member IDs."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    context.user_data['state'] = 'awaiting_notification_recipient'

    recipient_key = context.user_data.get('current_recipient_key')
    if not recipient_key:
        await query.edit_message_text(get_text('messages.session_expired_try_again', lang))
        return

    buttons = [[InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"notification_edit_recipients|{recipient_key}")]]
    prompt_msg = await query.edit_message_text(
        get_text('prompts.enter_recipient_ids', lang),
        reply_markup=InlineKeyboardMarkup(buttons)
    )
    context.user_data['last_menu_message_id'] = prompt_msg.message_id

async def notification_remove_member_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays a list of current members to be removed."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    recipient_key = context.user_data.get('current_recipient_key')
    if not recipient_key:
        await query.edit_message_text(get_text('messages.session_expired_try_again', lang))
        return

    config = load_config()
    recipients_map = config.get("notifications", {}).get("recipients", {})
    members = recipients_map.get(recipient_key, [])

    if not members:
        await query.answer(get_text('messages.no_members_to_remove', lang), show_alert=True)
        return

    buttons = [[InlineKeyboardButton(str(member_id), callback_data=f"notification_remove_member_execute|{member_id}")] for member_id in members]
    buttons.append([InlineKeyboardButton(get_text('buttons.cancel', lang), callback_data=f"notification_edit_recipients|{recipient_key}")])

    await query.edit_message_text(get_text('prompts.select_member_to_remove', lang), reply_markup=InlineKeyboardMarkup(buttons))

async def notification_remove_member_execute_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Removes the selected member from the list."""
    query = update.callback_query
    lang = get_user_lang(context)

    try:
        _, member_id_to_remove_str = query.data.split('|', 1)
        member_id_to_remove = int(member_id_to_remove_str)
        recipient_key = context.user_data.get('current_recipient_key')
    except (ValueError, KeyError):
        await query.edit_message_text(get_text('messages.session_expired_try_again', lang))
        return

    if not recipient_key:
        await query.edit_message_text(get_text('messages.session_expired_try_again', lang))
        return

    config = load_config()
    recipients_map = config.get("notifications", {}).get("recipients", {})

    if recipient_key in recipients_map and member_id_to_remove in recipients_map[recipient_key]:
        recipients_map[recipient_key].remove(member_id_to_remove)
        save_config(config)
        await query.answer(get_text('messages.member_removed_successfully', lang), show_alert=True)

    await notification_edit_recipients_callback(update, context)

async def toggle_notifications_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    config = load_config()
    if config is None: return
    is_enabled = config.get("notifications", {}).get("enabled", True)
    config["notifications"]["enabled"] = not is_enabled
    save_config(config)
    status_key = 'on' if not is_enabled else 'off'
    await query.answer(get_text(f'messages.notification_status_changed', lang, status=status_key), show_alert=True)
    await settings_notifications_callback(update, context)

async def failover_policy_add_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts the process of adding a new Failover policy."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    context.user_data['add_policy_type'] = 'failover'

    context.user_data['new_policy_data'] = {}
    context.user_data['add_policy_step'] = 'name'
    await query.edit_message_text(get_text('prompts.enter_policy_name', lang))

async def failover_policy_set_zone_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles zone selection when adding a new Failover policy."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    if context.user_data.get('add_policy_type') != 'failover':
        await query.edit_message_text(get_text('messages.session_expired_error', lang))
        return

    zone_name = query.data.split('|')[1]
    context.user_data['new_policy_data']['zone_name'] = zone_name

    context.user_data['add_policy_step'] = 'primary_ip'

    text_to_send = get_text('prompts.select_primary_ip_method', lang, default="Great! Now, how would you like to select the Primary IP?")
    buttons = [
        [InlineKeyboardButton(get_text('buttons.type_ip_manually', lang, default="⌨️ Type IP Manually"), callback_data="add_policy_failover_manual_primary")],
        [InlineKeyboardButton(get_text('buttons.select_ip_from_records', lang, default="📋 Select from Existing Records"), callback_data="add_policy_failover_from_list_primary")],
        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data="settings_failover_policies")]
    ]
    await query.edit_message_text(text_to_send, reply_markup=InlineKeyboardMarkup(buttons))

async def failover_policy_set_account_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles account selection when adding a new Failover policy."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    if context.user_data.get('add_policy_type') != 'failover':
        await query.edit_message_text(get_text('messages.session_expired_error', lang)); return

    provider, nickname = parse_provider_account_callback(query.data)
    context.user_data['new_policy_data']['provider'] = provider
    context.user_data['new_policy_data']['account_nickname'] = nickname
    token = get_account_token(provider, nickname)
    if not token:
        await query.edit_message_text(get_text('messages.error_no_token', lang)); return

    await query.edit_message_text(get_text('messages.fetching_zones', lang, default="Fetching zones/domains..."))
    zones = await get_provider_zones(provider, token)
    if not zones:
        await query.edit_message_text(get_text('messages.no_zones_found', lang)); return

    config = load_config()
    aliases = config.get('zone_aliases', {})

    sorted_zones = sorted(zones, key=lambda z: aliases.get(z['id'], z['name']))

    buttons = []
    for zone in sorted_zones:
        button_text = aliases.get(zone['id'], zone['name'])
        buttons.append([InlineKeyboardButton(button_text, callback_data=f"failover_policy_set_zone|{zone['name']}")])

    context.user_data['add_policy_step'] = 'zone_name'
    await query.edit_message_text(get_text('prompts.choose_zone_for_policy', lang), reply_markup=InlineKeyboardMarkup(buttons))

async def toggle_backup_ranking_callback(update, context):
    query = update.callback_query
    lang = get_user_lang(context)
    if not is_admin(update):
        await query.answer(get_text('messages.not_a_super_admin', lang), show_alert=True)
        return
    config = load_config()
    try:
        _, identity, expected = query.data.split('|')
        policy = config['failover_policies'][policy_position(config, 'failover', identity)]
        if expected != str(int(bool(policy.get('rank_backups')))):
            raise ValueError
    except (ValueError, KeyError, TypeError, IndexError):
        await query.answer(get_text('messages.session_expired_error', lang), show_alert=True)
        return
    policy['rank_backups'] = not policy.get('rank_backups', False)
    save_config(config)
    await failover_policy_view_callback(update, context)

async def failover_policy_view_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, force_new_message: bool = False):
    query = update.callback_query
    if query: await query.answer()
    lang = get_user_lang(context)

    try:
        config = load_config()
        policy_index = select_policy(context, query, config, 'failover')
        policy = config['failover_policies'][policy_index]
        policy_id = policy['policy_id']
    except (IndexError, ValueError, KeyError):
        await send_or_edit(update, context, get_text('messages.error_policy_not_found', lang)); return

    is_enabled = policy.get('enabled', True)
    status_text = get_text('messages.status_enabled', lang) if is_enabled else get_text('messages.status_disabled', lang)
    is_failback_enabled = policy.get('auto_failback', True)
    failback_status_text = get_text('messages.status_enabled', lang) if is_failback_enabled else get_text('messages.status_disabled', lang)
    is_maintenance = policy.get('maintenance_mode', False)
    maintenance_status_text = get_text('messages.status_enabled', lang) if is_maintenance else get_text('messages.status_disabled', lang)

    primary_group = policy.get('primary_monitoring_group', get_text('messages.not_set', lang))
    backup_group = policy.get('backup_monitoring_group', get_text('messages.not_set', lang))

    details_parts = [
        f"<b>{get_text('policy_fields.name', lang)}:</b> <code>{escape_html(policy.get('policy_name', 'N/A'))}</code>",
        f"<b>{get_text('policy_fields.primary_ip', lang)}:</b> <code>{escape_html(policy.get('primary_ip', 'N/A'))}</code> ({get_text('policy_fields.port', lang)}: <code>{escape_html(str(policy.get('check_port', 'N/A')))}</code>)",
        f"<b>{get_text('policy_fields.backup_ips', lang)}:</b> <code>{escape_html(', '.join(policy.get('backup_ips', [])))}</code>",
        f"<b>{get_text('policy_fields.provider', lang)}:</b> <code>{escape_html(get_provider_label(get_policy_provider(policy)))}</code>",
        f"<b>{get_text('policy_fields.account', lang)}:</b> <code>{escape_html(policy.get('account_nickname', 'N/A'))}</code>",
        f"<b>{get_text('policy_fields.zone', lang)}:</b> <code>{escape_html(policy.get('zone_name', 'N/A'))}</code>",
        f"<b>{get_text('policy_fields.monitored_records', lang)}:</b> <code>{escape_html(', '.join(policy.get('record_names', [])))}</code>",
        f"<b>{get_text('policy_fields.primary_monitoring_group', lang)}:</b> <code>{escape_html(primary_group)}</code>",
        f"<b>{get_text('policy_fields.backup_monitoring_group', lang)}:</b> <code>{escape_html(backup_group)}</code>",
        f"<b>{get_text('policy_fields.status', lang)}:</b> {status_text}",
        f"<b>{get_text('policy_fields.auto_failback', lang)}:</b> {failback_status_text}",
        f"<b>{get_text('policy_fields.maintenance_mode', lang)}:</b> {maintenance_status_text}"
    ]
    pending = primary_pending(policy)
    if pending:
        details_parts.append(get_text('messages.primary_pending', lang, ip=escape_html(policy['primary_ip'])))
    ranked = bool(policy.get('rank_backups'))
    if len(policy.get('backup_ips', [])) > 1:
        details_parts.append(get_text('messages.backup_mode_' + ('ranked' if ranked else 'ordered'), lang))
        if ranked:
            scores = context.bot_data.get('backup_scores', {})
            health = context.bot_data.get('last_health_results', {})
            stamp = context.bot_data.get('backup_score_time')
            if stamp:
                details_parts.append(get_text('messages.backup_score_time', lang,
                                              time=stamp[:19].replace('T', ' ')))
            for value in policy['backup_ips'][:12]:
                ip = normalized_address(value)
                state = 'online' if health.get(ip) is True else 'offline' if health.get(ip) is False else 'unknown'
                score = f'{scores[ip]:.2f}%' if ip in scores else '—'
                details_parts.append(f"<code>{escape_html(value)}</code> · {get_text('messages.manual_check_status_' + state, lang)} · {score}")
    details_text = "\n".join(details_parts)

    toggle_btn = get_text('buttons.disable_policy', lang) if is_enabled else get_text('buttons.enable_policy', lang)
    toggle_fb_btn = get_text('buttons.disable_failback', lang) if is_failback_enabled else get_text('buttons.enable_failback', lang)
    toggle_maint_btn = get_text('buttons.exit_maintenance', lang) if is_maintenance else get_text('buttons.enter_maintenance', lang)
    buttons = [
        [InlineKeyboardButton(get_text('buttons.edit_policy', lang), callback_data=f"failover_policy_edit|{policy_id}"),
         InlineKeyboardButton(toggle_btn, callback_data=f"failover_policy_toggle|{policy_id}")],
        [InlineKeyboardButton(toggle_fb_btn, callback_data=f"failover_policy_toggle_failback|{policy_id}")],
        [InlineKeyboardButton(toggle_maint_btn, callback_data=f"toggle_maintenance|failover|{policy_id}")],
        [InlineKeyboardButton(get_text('buttons.manual_check', lang), callback_data=f"manual_check|failover|{policy_id}")],
        [InlineKeyboardButton(get_text('buttons.clone_policy', lang), callback_data=f"clone_policy_start|failover|{policy_id}")],
        [InlineKeyboardButton(get_text('buttons.delete_policy', lang), callback_data=f"failover_policy_delete|{policy_id}")],
        [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="settings_failover_policies")]
    ]

    if len(policy.get('backup_ips', [])) > 1:
        label = 'backup_order' if ranked else 'backup_rank'
        buttons.insert(2, [InlineKeyboardButton(get_text('buttons.' + label, lang),
                         callback_data=f"backup_rank|{policy_id}|{int(ranked)}")])
    if pending and is_enabled and not is_maintenance:
        buttons.insert(0, [InlineKeyboardButton(get_text('buttons.apply_primary_now', lang),
                      callback_data=f"apply_primary|{policy['policy_id']}|{pending['revision']}")])
    await send_or_edit(update, context, details_text, InlineKeyboardMarkup(buttons), force_new_message=force_new_message)

async def failover_policy_edit_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, force_new_message: bool = False):
    query = update.callback_query
    if query: await query.answer()
    lang = get_user_lang(context)

    try:
        config = load_config()
        policy_index = select_policy(context, query, config, 'failover')
        policy = config['failover_policies'][policy_index]
        policy_id = policy['policy_id']
    except (IndexError, ValueError, KeyError):
        await context.bot.send_message(chat_id=update.effective_chat.id, text=get_text('messages.error_policy_not_found', lang)); return

    buttons = [
        [InlineKeyboardButton(get_text('buttons.edit_policy_name', lang), callback_data=f"failover_policy_edit_field|policy_name|{policy_id}"),
         InlineKeyboardButton(get_text('buttons.edit_policy_port', lang), callback_data=f"failover_policy_edit_field|check_port|{policy_id}")],
        [InlineKeyboardButton(get_text('buttons.edit_policy_primary_ip', lang), callback_data=f"failover_policy_edit_field|primary_ip|{policy_id}"),
         InlineKeyboardButton(get_text('buttons.edit_policy_backup_ip', lang), callback_data=f"failover_policy_edit_field|backup_ips|{policy_id}")],
        [InlineKeyboardButton(get_text('buttons.edit_failover_minutes', lang), callback_data=f"failover_policy_edit_field|failover_minutes|{policy_id}"),
         InlineKeyboardButton(get_text('buttons.edit_failback_minutes', lang), callback_data=f"failover_policy_edit_field|failback_minutes|{policy_id}")],
        [InlineKeyboardButton(get_text('buttons.edit_policy_records', lang), callback_data=f"failover_policy_edit_field|record_names|{policy_id}")],
        [InlineKeyboardButton(get_text('buttons.edit_primary_group', lang), callback_data=f"policy_change_group_start|primary|{policy_id}")],
        [InlineKeyboardButton(get_text('buttons.edit_backup_group', lang), callback_data=f"policy_change_group_start|backup|{policy_id}")],
        [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=f"failover_policy_view|{policy_id}")]
    ]

    text = get_text('messages.edit_policy_menu', lang)
    reply_markup = InlineKeyboardMarkup(buttons)

    try:
        if query and not force_new_message:
            await query.edit_message_text(text, reply_markup=reply_markup)
        else:
            await context.bot.send_message(chat_id=update.effective_chat.id, text=text, reply_markup=reply_markup)
    except error.BadRequest as e:
        if "Message is not modified" not in str(e): raise e

async def copy_monitoring_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Copies monitoring settings from primary to backup for a Failover policy."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        policy_index = int(query.data.split('|')[1])
        config = load_config()
        policy = config['failover_policies'][policy_index]

        primary_nodes = policy.get('primary_monitoring_nodes', [])
        primary_threshold = policy.get('primary_threshold')

        policy['backup_monitoring_nodes'] = primary_nodes
        if primary_threshold:
            policy['backup_threshold'] = primary_threshold

        save_config(config)

        await query.answer("✅ Settings copied to backup IPs successfully!", show_alert=True)

        context.user_data['edit_policy_index'] = policy_index
        context.user_data['editing_policy_type'] = 'failover'
        await failover_policy_edit_callback(update, context)

    except (IndexError, ValueError, KeyError):
        await query.edit_message_text(get_text('messages.error_generic_request', lang))

async def policy_edit_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    lang = get_user_lang(context)
    if query and query.message:
        await query.answer()

    try:
        policy_index = int(query.data.split('|')[1])
        context.user_data['edit_policy_index'] = policy_index
    except (IndexError, ValueError):
        if query: await query.edit_message_text("Error: Policy not found."); return

    config = load_config()
    policy = config['failover_policies'][policy_index]
    lb_config = policy.get('load_balancer', {})
    is_lb_enabled = lb_config.get('enabled', False)

    lb_button_key = 'buttons.manage_load_balancer_on' if is_lb_enabled else 'buttons.manage_load_balancer_off'
    lb_button_text = get_text(lb_button_key, lang)

    buttons = [
        [
            InlineKeyboardButton(get_text('buttons.edit_policy_name', lang), callback_data=f"policy_edit_field|policy_name"),
            InlineKeyboardButton(get_text('buttons.edit_policy_port', lang), callback_data=f"policy_edit_field|check_port")
        ],
        [
            InlineKeyboardButton(get_text('buttons.edit_policy_primary_ip', lang), callback_data=f"policy_edit_field|primary_ip"),
            InlineKeyboardButton(get_text('buttons.edit_policy_backup_ip', lang), callback_data=f"policy_edit_field|backup_ips")
        ],
        [
            InlineKeyboardButton(get_text('buttons.edit_failover_minutes', lang), callback_data=f"policy_edit_field|failover_minutes"),
            InlineKeyboardButton(get_text('buttons.edit_failback_minutes', lang), callback_data=f"policy_edit_field|failback_minutes")
        ],
        [InlineKeyboardButton(get_text('buttons.edit_policy_records', lang), callback_data=f"policy_edit_field|record_names")],
        [InlineKeyboardButton(get_text('buttons.edit_primary_monitoring', lang), callback_data="policy_edit_nodes|primary")],
        [InlineKeyboardButton(get_text('buttons.edit_backup_monitoring', lang), callback_data="policy_edit_nodes|backup")],
        [InlineKeyboardButton(lb_button_text, callback_data=f"lb_menu|{policy_index}")],
        [InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=f"policy_view|{policy_index}")]
    ]

    text = get_text('messages.edit_policy_menu', lang)
    reply_markup = InlineKeyboardMarkup(buttons)

    if query and query.message:
        await query.edit_message_text(text, reply_markup=reply_markup)
    else:
        await context.bot.send_message(chat_id=update.effective_chat.id, text=text, reply_markup=reply_markup)

async def failover_policy_edit_field_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    parts = query.data.split('|')
    if (len(parts) != 3 or parts[2] != context.user_data.get('edit_policy_id')
            or context.user_data.get('editing_policy_type') != 'failover'
            or parts[1] not in ('policy_name', 'check_port', 'primary_ip', 'backup_ips',
                                'failover_minutes', 'failback_minutes', 'record_names')):
        await query.edit_message_text(get_text('messages.session_expired_error', lang))
        return
    field_to_edit = parts[1]
    context.user_data['edit_field_policy_id'] = parts[2]
    context.user_data.pop('edit_policy_field', None)

    if field_to_edit == 'record_names':
        context.user_data['is_editing_policy_records'] = True

        policy_index = context.user_data['edit_policy_index']
        config = load_config()
        policy = config['failover_policies'][policy_index]
        context.user_data['policy_selected_records'] = policy.get('record_names', [])

        await display_records_for_selection(update, context, page=0)
        return

    context.user_data['edit_policy_field'] = field_to_edit
    prompt_key = f"prompts.enter_new_{field_to_edit}"
    await query.edit_message_text(get_text(prompt_key, lang))

async def failover_policy_delete_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Asks for confirmation before deleting a Failover policy."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    try:
        config = load_config()
        policy_index = policy_position(config, 'failover', query.data.split('|')[1])
        policy_name = config['failover_policies'][policy_index]['policy_name']
    except (IndexError, ValueError):
        await query.edit_message_text(get_text('messages.error_policy_not_found', lang)); return

    buttons = [
        [InlineKeyboardButton(get_text('buttons.confirm_action', lang), callback_data=f"failover_policy_delete_confirm|{config['failover_policies'][policy_index]['policy_id']}")],

        [InlineKeyboardButton(get_text('buttons.cancel_action', lang), callback_data=f"failover_policy_view|{config['failover_policies'][policy_index]['policy_id']}")]
    ]

    try:
        await query.edit_message_text(get_text('messages.confirm_delete_policy', lang, name=policy_name), reply_markup=InlineKeyboardMarkup(buttons))
    except error.BadRequest as e:
        if "Message is not modified" not in str(e):
            logger.error(f"Error in failover_policy_delete_callback: {e}")

async def failover_policy_delete_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Deletes a Failover policy after confirmation and correctly refreshes the list."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)
    try:
        config = load_config()
        policy_index = policy_position(config, 'failover', query.data.split('|')[1])
        policy = config['failover_policies'].pop(policy_index)
        reset_policy_health_status(context, policy['policy_id'])
        save_config(config)
    except (IndexError, ValueError):
        await query.edit_message_text(get_text('messages.error_policy_not_found', lang)); return

    await query.answer(get_text('messages.policy_deleted_successfully', lang, name=policy['policy_name']), show_alert=True)

    context.user_data.pop('edit_policy_index', None)
    context.user_data.pop('editing_policy_type', None)

    await settings_failover_policies_callback(update, context)

async def wizard_final_step_ask_monitoring(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Wizard Final Step: Ask for monitoring preset."""
    start_time = context.user_data.get('wizard_start_time')
    if not start_time or (datetime.now() - start_time) > timedelta(minutes=10):
        context.user_data.pop('wizard_data', None)
        context.user_data.pop('wizard_step', None)
        context.user_data.pop('wizard_start_time', None)
        query = update.callback_query
        await query.answer("فرآیند راه‌اندازی سریع منقضی شده است.", show_alert=True)
        await query.edit_message_text("فرآیند لغو شد. لطفاً با /wizard دوباره شروع کنید.")
        return
    lang = get_user_lang(context)
    context.user_data['wizard_step'] = 'select_monitoring'

    config = load_config()
    monitoring_groups = config.get("monitoring_groups", {})

    buttons = []

    if monitoring_groups:
        group_buttons = []
        for group_name in sorted(monitoring_groups.keys()):
            group_buttons.append(InlineKeyboardButton(f"📍 {group_name}", callback_data=f"wizard_set_monitoring|group_{group_name}"))

        for i in range(0, len(group_buttons), 2):
            buttons.append(group_buttons[i:i + 2])

    buttons.extend([
        [InlineKeyboardButton(get_text('buttons.wizard_monitoring_global', lang), callback_data="wizard_set_monitoring|global")],
        [InlineKeyboardButton(get_text('buttons.wizard_monitoring_regional', lang), callback_data="wizard_set_monitoring|regional")],
        [InlineKeyboardButton(get_text('buttons.wizard_monitoring_manual', lang), callback_data="wizard_set_monitoring|manual")]
    ])

    await send_or_edit(update, context, get_text('messages.wizard_final_step', lang), InlineKeyboardMarkup(buttons))

async def wizard_set_monitoring_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Saves the monitoring preset/group, creates the rule, and ends the wizard."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        selection = query.data.split('|', 1)[1]
    except IndexError:
        await query.edit_message_text("An error occurred. Wizard cancelled.")
        return

    policy_data = context.user_data['wizard_data']
    policy_type = policy_data['type']
    config = load_config()

    if selection.startswith("group_"):
        group_name = selection.replace("group_", "", 1)

        if policy_type == 'failover':
            policy_data['primary_monitoring_group'] = group_name
            policy_data['backup_monitoring_group'] = group_name
            policy_data.setdefault('failover_minutes', 2.0)
            policy_data.setdefault('auto_failback', True)
            policy_data.setdefault('failback_minutes', 5.0)
            config.setdefault('failover_policies', []).append(policy_data)
        else:
            policy_data['monitoring_group'] = group_name
            policy_data.setdefault('rotation_min_hours', 2.0)
            policy_data.setdefault('rotation_max_hours', 6.0)
            policy_data['rotation_algorithm'] = 'round_robin'
            config.setdefault('load_balancer_policies', []).append(policy_data)

        save_config(config)

        for key in ['wizard_data', 'wizard_step', 'last_callback_query', 'wizard_zones_cache']:
            context.user_data.pop(key, None)

        text = get_text('messages.wizard_rule_created', lang,
                        type_display="Failover" if policy_type == 'failover' else "Load Balancer",
                        policy_name=escape_html(policy_data['policy_name']))

        buttons = [[InlineKeyboardButton(get_text('buttons.settings', lang), callback_data="go_to_settings")]]
        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")
        return

    nodes = []
    threshold = 1

    if selection == 'global':
        nodes = ["fi1.node.check-host.net", "fr1.node.check-host.net", "fr2.node.check-host.net", "ru1.node.check-host.net", "ru2.node.check-host.net"]
        threshold = 3
    elif selection == 'regional':
        nodes = ["ru3.node.check-host.net", "ru4.node.check-host.net", "tr1.node.check-host.net", "us2.node.check-host.net"]
        threshold = 2

    if selection == 'manual':
        if policy_type == 'failover':
            policy_data.setdefault('failover_minutes', 2.0)
            policy_data.setdefault('auto_failback', True)
            policy_data.setdefault('failback_minutes', 10.0)
            config.setdefault('failover_policies', []).append(policy_data)
            policy_index = len(config['failover_policies']) - 1
            monitoring_type = 'primary'
        else:
            policy_data.setdefault('rotation_min_hours', 2.0)
            policy_data.setdefault('rotation_max_hours', 6.0)
            config.setdefault('load_balancer_policies', []).append(policy_data)
            policy_index = len(config['load_balancer_policies']) - 1
            monitoring_type = 'lb'
        save_config(config)

        context.user_data['edit_policy_id'] = policy_data['policy_id']
        context.user_data['is_wizard_manual_setup'] = True
        context.user_data['edit_policy_index'] = policy_index
        context.user_data['editing_policy_type'] = policy_type
        context.user_data['monitoring_type'] = monitoring_type
        context.user_data['policy_selected_nodes'] = []

        context.user_data.pop('wizard_data', None)
        context.user_data.pop('wizard_step', None)

        await query.edit_message_text(get_text('messages.wizard_manual_monitoring_prompt', lang))
        await asyncio.sleep(2)
        await display_countries_for_selection(update, context, page=0)
        return

    if policy_type == 'failover':
        group_name = f"wizard_{selection}_{len(config.get('monitoring_groups', {})) + 1}"
        config.setdefault("monitoring_groups", {})[group_name] = {"nodes": nodes, "threshold": threshold}

        policy_data['primary_monitoring_group'] = group_name
        policy_data['backup_monitoring_group'] = group_name
        policy_data.setdefault('failover_minutes', 2.0)
        policy_data.setdefault('auto_failback', True)
        policy_data.setdefault('failback_minutes', 5.0)

        config.setdefault('failover_policies', []).append(policy_data)
        save_config(config)

    else:
        group_name = f"wizard_{selection}_{len(config.get('monitoring_groups', {})) + 1}"
        config.setdefault("monitoring_groups", {})[group_name] = {"nodes": nodes, "threshold": threshold}

        policy_data['monitoring_group'] = group_name
        policy_data.setdefault('rotation_min_hours', 2.0)
        policy_data.setdefault('rotation_max_hours', 6.0)
        policy_data['rotation_algorithm'] = 'round_robin'

        config.setdefault('load_balancer_policies', []).append(policy_data)
        save_config(config)

    for key in ['wizard_data', 'wizard_step', 'last_callback_query', 'wizard_zones_cache']:
        context.user_data.pop(key, None)

    text = get_text('messages.wizard_rule_created', lang,
                    type_display="Failover" if policy_type == 'failover' else "Load Balancer",
                    policy_name=escape_html(policy_data['policy_name']))

    buttons = [[InlineKeyboardButton(get_text('buttons.settings', lang), callback_data="go_to_settings")]]
    reply_markup = InlineKeyboardMarkup(buttons)

    await query.edit_message_text(text, reply_markup=reply_markup, parse_mode="HTML")

async def wizard_step6_ask_account(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Wizard Step 6: Display account list for the user to choose."""
    start_time = context.user_data.get('wizard_start_time')
    if not start_time or (datetime.now() - start_time) > timedelta(minutes=10):
        context.user_data.pop('wizard_data', None)
        context.user_data.pop('wizard_step', None)
        context.user_data.pop('wizard_start_time', None)
        query = update.callback_query
        await query.answer("فرآیند راه‌اندازی سریع منقضی شده است.", show_alert=True)
        await query.edit_message_text("فرآیند لغو شد. لطفاً با /wizard دوباره شروع کنید.")
        return
    lang = get_user_lang(context)
    context.user_data['wizard_step'] = 'select_account'

    try:
        await update.message.delete()
    except Exception:
        pass

    buttons = [[InlineKeyboardButton(nickname, callback_data=f"wizard_select_account|{nickname}")] for nickname in CF_ACCOUNTS.keys()]
    buttons.append([InlineKeyboardButton(get_text('buttons.wizard_cancel', lang), callback_data="wizard_cancel")])
    reply_markup = InlineKeyboardMarkup(buttons)

    text = get_text('messages.wizard_port_saved', lang) + "\n\n" + get_text('prompts.choose_cf_account', lang)

    await update.effective_chat.send_message(
        text=text,
        reply_markup=reply_markup,
        parse_mode="HTML"
    )

async def wizard_select_account_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Wizard callback for when an account is selected."""
    start_time = context.user_data.get('wizard_start_time')
    if not start_time or (datetime.now() - start_time) > timedelta(minutes=10):
        context.user_data.pop('wizard_data', None)
        context.user_data.pop('wizard_step', None)
        context.user_data.pop('wizard_start_time', None)
        query = update.callback_query
        await query.answer("فرآیند راه‌اندازی سریع منقضی شده است.", show_alert=True)
        await query.edit_message_text("فرآیند لغو شد. لطفاً با /wizard دوباره شروع کنید.")
        return
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        nickname = query.data.split('|')[1]
        context.user_data['wizard_data']['account_nickname'] = nickname
        token = CF_ACCOUNTS.get(nickname)
        logger.info(f"WIZARD: Account '{nickname}' selected. Fetching zones...")
        await query.edit_message_text(get_text('messages.fetching_zones', lang))
        zones = await get_all_zones(token)
        logger.info(f"WIZARD: Found {len(zones)} zones for account '{nickname}'.")
        if not zones:
            logger.warning("WIZARD: No zones found. Cancelling wizard.")
            await query.edit_message_text("No zones found for this account. Wizard cancelled.")
            context.user_data.pop('wizard_data', None)
            context.user_data.pop('wizard_step', None)
            return

        buttons = [[InlineKeyboardButton(zone['name'], callback_data=f"wizard_select_zone|{zone['id']}")] for zone in zones]
        buttons.append([InlineKeyboardButton(get_text('buttons.wizard_cancel', lang), callback_data="wizard_cancel")])

        context.user_data['wizard_step'] = 'select_zone'
        context.user_data['wizard_zones_cache'] = {z['id']: z for z in zones}

        logger.info("WIZARD: Displaying zone list to user.")
        await query.edit_message_text(get_text('prompts.choose_zone_for_policy', lang), reply_markup=InlineKeyboardMarkup(buttons))
        logger.info("WIZARD: Zone list displayed successfully.")

    except Exception as e:
        logger.error(f"!!! An error occurred in wizard_select_account_callback: {e} !!!", exc_info=True)
        await send_or_edit(update, context, "An unexpected error occurred. The wizard has been cancelled.")
        context.user_data.pop('wizard_data', None)
        context.user_data.pop('wizard_step', None)

async def wizard_select_zone_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Wizard callback for when a zone is selected."""
    start_time = context.user_data.get('wizard_start_time')
    if not start_time or (datetime.now() - start_time) > timedelta(minutes=10):
        context.user_data.pop('wizard_data', None)
        context.user_data.pop('wizard_step', None)
        context.user_data.pop('wizard_start_time', None)
        query = update.callback_query
        await query.answer("فرآیند راه‌اندازی سریع منقضی شده است.", show_alert=True)
        await query.edit_message_text("فرآیند لغو شد. لطفاً با /wizard دوباره شروع کنید.")
        return
    query = update.callback_query
    context.user_data['last_callback_query'] = query
    await query.answer()
    try:
        zone_id = query.data.split('|')[1]
        zone_name = context.user_data['wizard_zones_cache'][zone_id]['name']
        context.user_data['wizard_data']['zone_name'] = zone_name
    except (IndexError, KeyError):
        await query.edit_message_text("An error occurred (could not find zone data). Wizard cancelled.")
        context.user_data.pop('wizard_data', None)
        context.user_data.pop('wizard_step', None)
        return

    context.user_data['add_policy_type'] = context.user_data['wizard_data']['type']
    context.user_data['new_policy_data'] = context.user_data['wizard_data']
    context.user_data['is_editing_policy_records'] = False
    context.user_data['policy_selected_records'] = []
    context.user_data['wizard_step'] = 'select_records'
    await display_records_for_selection(update, context, page=0)

async def wizard_edit_last_message(context: ContextTypes.DEFAULT_TYPE, text: str, reply_markup=None):
    """Helper function to edit the last message sent by the bot during the wizard."""
    start_time = context.user_data.get('wizard_start_time')
    if not start_time or (datetime.now() - start_time) > timedelta(minutes=10):
        context.user_data.pop('wizard_data', None)
        context.user_data.pop('wizard_step', None)
        context.user_data.pop('wizard_start_time', None)
        query = update.callback_query
        await query.answer("فرآیند راه‌اندازی سریع منقضی شده است.", show_alert=True)
        await query.edit_message_text("فرآیند لغو شد. لطفاً با /wizard دوباره شروع کنید.")
        return
    if context.user_data.get('last_callback_query'):
        try:
            last_msg = context.user_data['last_callback_query'].message
            await last_msg.edit_text(text, reply_markup=reply_markup, parse_mode="HTML")
            return
        except Exception as e:
            logger.error(f"Wizard helper could not edit message: {e}")
    await context.bot.send_message(chat_id=context.user_data['last_callback_query'].message.chat_id, text=text, reply_markup=reply_markup, parse_mode="HTML")

async def wizard_step4_ask_backup_ips(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Wizard Step 4 (Failover only): Ask for backup IPs."""
    start_time = context.user_data.get('wizard_start_time')
    if not start_time or (datetime.now() - start_time) > timedelta(minutes=10):
        context.user_data.pop('wizard_data', None)
        context.user_data.pop('wizard_step', None)
        context.user_data.pop('wizard_start_time', None)
        query = update.callback_query
        await query.answer("فرآیند راه‌اندازی سریع منقضی شده است.", show_alert=True)
        await query.edit_message_text("فرآیند لغو شد. لطفاً با /wizard دوباره شروع کنید.")
        return
    lang = get_user_lang(context)
    context.user_data['wizard_step'] = 'ask_backup_ips'
    try:
        await update.message.delete()
    except Exception: pass
    text = get_text('messages.wizard_ip_saved', lang) + get_text('messages.wizard_ask_backup_ips', lang)
    buttons = [[InlineKeyboardButton(get_text('buttons.wizard_cancel', lang), callback_data="wizard_cancel")]]
    await update.effective_chat.send_message(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

async def wizard_step5_ask_port(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Wizard Step 5: Ask for the health check port."""
    start_time = context.user_data.get('wizard_start_time')
    if not start_time or (datetime.now() - start_time) > timedelta(minutes=10):
        context.user_data.pop('wizard_data', None)
        context.user_data.pop('wizard_step', None)
        context.user_data.pop('wizard_start_time', None)
        query = update.callback_query
        await query.answer("فرآیند راه‌اندازی سریع منقضی شده است.", show_alert=True)
        await query.edit_message_text("فرآیند لغو شد. لطفاً با /wizard دوباره شروع کنید.")
        return
    lang = get_user_lang(context)
    context.user_data['wizard_step'] = 'ask_port'

    try:
        await update.message.delete()
    except Exception: pass

    saved_text = get_text('messages.wizard_ips_saved', lang)
    text = saved_text + get_text('messages.wizard_ask_port', lang)
    buttons = [[InlineKeyboardButton(get_text('buttons.wizard_cancel', lang), callback_data="wizard_cancel")]]
    await update.effective_chat.send_message(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

async def wizard_step3_ask_ips(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Wizard Step 3: Asks for the IP after receiving the name."""
    lang = get_user_lang(context)
    try:
        await update.message.delete()
    except Exception:
        pass
    try:
        if 'last_callback_query' in context.user_data and context.user_data['last_callback_query']:
            await context.bot.delete_message(
                chat_id=update.effective_chat.id,
                message_id=context.user_data['last_callback_query'].message.message_id
            )
            context.user_data.pop('last_callback_query', None)
    except Exception:
        pass

    policy_type = context.user_data['wizard_data']['type']
    if policy_type == 'failover':
        context.user_data['wizard_step'] = 'ask_primary_ip'
        text_to_send = get_text('messages.wizard_name_saved', lang) + get_text('messages.wizard_ask_primary_ip', lang)
    else:
        context.user_data['wizard_step'] = 'ask_lb_ips'
        text_to_send = get_text('messages.wizard_name_saved', lang) + get_text('messages.wizard_ask_lb_ips', lang)

    buttons = [[InlineKeyboardButton(get_text('buttons.wizard_cancel', lang), callback_data="wizard_cancel")]]
    reply_markup = InlineKeyboardMarkup(buttons)

    await update.effective_chat.send_message(
        text=text_to_send,
        reply_markup=reply_markup,
        parse_mode="HTML"
    )

async def wizard_cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Cancels the wizard and clears the state."""
    start_time = context.user_data.get('wizard_start_time')
    if not start_time or (datetime.now() - start_time) > timedelta(minutes=10):
        context.user_data.pop('wizard_data', None)
        context.user_data.pop('wizard_step', None)
        context.user_data.pop('wizard_start_time', None)
        query = update.callback_query
        await query.answer("فرآیند راه‌اندازی سریع منقضی شده است.", show_alert=True)
        await query.edit_message_text("فرآیند لغو شد. لطفاً با /wizard دوباره شروع کنید.")
        return
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    context.user_data.pop('wizard_data', None)
    context.user_data.pop('wizard_step', None)

    text = get_text('messages.wizard_cancelled', lang)
    await query.edit_message_text(text)

async def wizard_set_type_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Wizard Step 2: Save the policy type and ask for a name."""
    start_time = context.user_data.get('wizard_start_time')
    if not start_time or (datetime.now() - start_time) > timedelta(minutes=10):
        context.user_data.pop('wizard_data', None)
        context.user_data.pop('wizard_step', None)
        context.user_data.pop('wizard_start_time', None)
        query = update.callback_query
        await query.answer("فرآیند راه‌اندازی سریع منقضی شده است.", show_alert=True)
        await query.edit_message_text("فرآیند لغو شد. لطفاً با /wizard دوباره شروع کنید.")
        return
    query = update.callback_query
    context.user_data['last_callback_query'] = query
    await query.answer()
    lang = get_user_lang(context)

    try:
        policy_type = query.data.split('|')[1]
    except IndexError:
        await query.edit_message_text("An error occurred. Please try again.")
        return

    context.user_data['wizard_data']['type'] = policy_type
    context.user_data['wizard_step'] = 'ask_name'

    type_display = "Failover" if policy_type == 'failover' else "Load Balancer"

    text = get_text('messages.wizard_ask_name', lang, type_display=type_display)

    buttons = [[InlineKeyboardButton(get_text('buttons.wizard_cancel', lang), callback_data="wizard_cancel")]]
    reply_markup = InlineKeyboardMarkup(buttons)

    await query.edit_message_text(text, reply_markup=reply_markup, parse_mode="HTML")

async def wizard_start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts the setup wizard, either from /wizard command or button."""
    if not is_admin(update): return

    clear_state(context)
    context.user_data['wizard_start_time'] = datetime.now()
    await wizard_step1_ask_type(update, context)

async def wizard_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handler for the 'Start Wizard' button."""
    if not is_admin(update): return
    query = update.callback_query
    context.user_data['last_callback_query'] = query
    await query.answer()

    clear_state(context)
    context.user_data['wizard_start_time'] = datetime.now()
    await wizard_step1_ask_type(update, context)

async def wizard_step1_ask_type(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Wizard Step 1: Ask the user which type of policy they want to create."""
    start_time = context.user_data.get('wizard_start_time')
    if not start_time or (datetime.now() - start_time) > timedelta(minutes=10):
        context.user_data.pop('wizard_data', None)
        context.user_data.pop('wizard_step', None)
        context.user_data.pop('wizard_start_time', None)
        query = update.callback_query
        await query.answer("فرآیند راه‌اندازی سریع منقضی شده است.", show_alert=True)
        await query.edit_message_text("فرآیند لغو شد. لطفاً با /wizard دوباره شروع کنید.")
        return
    lang = get_user_lang(context)

    context.user_data['wizard_data'] = {}
    context.user_data['wizard_step'] = 'ask_type'

    buttons = [
        [
            InlineKeyboardButton(get_text('buttons.wizard_failover', lang), callback_data="wizard_set_type|failover"),
            InlineKeyboardButton(get_text('buttons.wizard_lb', lang), callback_data="wizard_set_type|lb")
        ],
        [InlineKeyboardButton(get_text('buttons.wizard_cancel', lang), callback_data="wizard_cancel")]
    ]
    reply_markup = InlineKeyboardMarkup(buttons)

    text = get_text('messages.wizard_welcome', lang)

    await send_or_edit(update, context, text, reply_markup, parse_mode="HTML")

async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays a real-time summary of all monitoring policies in a single message."""
    if not is_admin(update): return

    lang = get_user_lang(context)

    await send_or_edit(update, context, get_text('messages.status_fetching', lang))

    config = load_config()
    last_health_results = context.bot_data.get('last_health_results', {})
    status_data = context.bot_data.get('health_status', {})

    failover_policies = config.get("failover_policies", [])
    lb_policies = config.get("load_balancer_policies", [])
    all_policies = [('failover', p) for p in failover_policies] + [('lb', p) for p in lb_policies]

    if not all_policies:
        buttons = [[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="back_to_settings_main")]]
        await send_or_edit(update, context, get_text('messages.status_no_policies', lang), reply_markup=InlineKeyboardMarkup(buttons))
        return

    direction_char = "\u200F" if lang == 'fa' else "\u200E"
    message_parts = [direction_char + get_text('messages.status_header', lang)]

    lb_active_ips_map = {}

    async def get_policy_status_line(policy_type, policy, health_results, s_data, l_map):
        policy_name = policy.get('policy_name', 'Unnamed')

        if policy.get('maintenance_mode', False):
            maintenance_text = get_text('messages.status_in_maintenance', lang)
            return f"{escape_html(policy_name)}: {maintenance_text}"

        if not policy.get('enabled', True):
            return get_text('messages.status_policy_disabled', lang, policy_name=escape_html(policy_name))

        state = s_data.get(policy['policy_id'], {})
        active = state.get('active_ip')
        name = escape_html(policy_name)
        if not active or health_results.get(active) is None:
            return get_text('messages.status_unknown', lang, policy_name=name)
        if policy_type == 'lb':
            key = 'status_lb_ok' if health_results[active] else 'status_active_down'
            return get_text('messages.' + key, lang, policy_name=name, ip=active)
        primary = normalized_address(policy.get('primary_ip'))
        if active == primary and state.get('downtime_start') and not state.get('grace_expired'):
            key = 'status_failover_grace_period'
        elif not health_results[active]:
            key = 'status_active_down'
        elif active == primary:
            key = 'status_failover_ok'
        elif active in [normalized_address(ip) for ip in policy.get('backup_ips', [])]:
            key = 'status_failover_active'
        else:
            key = 'status_dns_active'
        return get_text('messages.' + key, lang, policy_name=name, ip=escape_html(active))

    status_lines_tasks = [get_policy_status_line(ptype, p, last_health_results, status_data, lb_active_ips_map) for ptype, p in all_policies]
    status_lines = await asyncio.gather(*status_lines_tasks)

    for i, line in enumerate(status_lines):
        policy_type, _ = all_policies[i]
        icon = "🛡️" if policy_type == 'failover' else "🚦"
        message_parts.append(f"{direction_char}<b>{i+1}.</b> {icon} {line}")

    last_check_time = context.bot_data.get('last_health_check_time')
    if last_check_time:
        time_diff = int((datetime.now() - last_check_time).total_seconds())
        footer = get_text('messages.status_last_updated', lang, time_diff=time_diff)
        message_parts.append(f"\n{direction_char}{footer}")

    buttons = []
    row = []
    for i, (policy_type, policy) in enumerate(all_policies):
        policy_name = policy.get('policy_name', 'Unnamed')
        short_name = policy_name[:20] + '...' if len(policy_name) > 20 else policy_name

        icon = "🛡️" if policy_type == 'failover' else "🚦"
        button_text = f"{icon} {i + 1}. {short_name}"

        row.append(InlineKeyboardButton(button_text, callback_data=f"status_select_policy|{policy['policy_id']}"))

        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    buttons.append([
        InlineKeyboardButton(get_text('buttons.refresh_status', lang), callback_data="status_refresh"),
        InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data="back_to_settings_main")
    ])

    full_message = "\n".join(message_parts)
    await send_or_edit(update, context, full_message, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

async def status_select_policy_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays the action menu for a policy selected from the status message."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        config = load_config()
        policy_index_in_type = query.data.split('|')[1]
        policy = find_policy(config, policy_index_in_type)
        if not policy:
            raise KeyError(policy_index_in_type)
        policy_type = 'failover' if policy in config.get('failover_policies', []) else 'lb'
        policy_name = policy.get("policy_name", "N/A")

        text = get_text('messages.status_action_menu_header', lang, policy_name=escape_html(policy_name))

        buttons = [[
            InlineKeyboardButton(get_text('buttons.show_logs', lang), callback_data=f"show_policy_log|{policy_type}|{policy_index_in_type}"),
            InlineKeyboardButton(get_text('buttons.go_to_settings_short', lang), callback_data=f"{policy_type}_policy_view|{policy_index_in_type}"),
            InlineKeyboardButton(get_text('buttons.manual_check_short', lang), callback_data=f"manual_check|{policy_type}|{policy_index_in_type}")
        ],[
            InlineKeyboardButton(get_text('buttons.back_to_status_list', lang), callback_data="status_refresh")
        ]]

        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

    except (IndexError, KeyError, ValueError):
        await query.edit_message_text(get_text('messages.session_expired_error', lang))

async def show_policy_log_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Filters and displays the last 10 events for a specific policy."""
    query = update.callback_query
    await query.answer()
    lang = get_user_lang(context)

    try:
        _, policy_type, policy_index_str = query.data.split('|')
        config = load_config()
        policy_index = policy_position(config, policy_type, policy_index_str)
        policy_list_key = "load_balancer_policies" if policy_type == 'lb' else "failover_policies"
        policy = config[policy_list_key][policy_index]
        policy_name = policy.get("policy_name", "N/A")

        all_logs = await read_monitoring_log()

        policy_logs = [e for e in all_logs if e.get('policy_id', policy_index_str) == policy_index_str and (e.get('policy_id') or e.get('policy_name') == policy_name) and e.get('event_type') in ['FAILOVER', 'FAILBACK', 'LB_ROTATION', 'PRIMARY_IP_CHANGE']]

        message_parts = [get_text('messages.policy_log_header', lang, policy_name=escape_html(policy_name))]

        if not policy_logs:
            message_parts.append(get_text('messages.policy_log_no_events', lang))
        else:
            for event in policy_logs[-10:]:
                utc_time = datetime.fromisoformat(event['timestamp'])
                local_time = utc_time.astimezone(USER_TIMEZONE)
                ts = local_time.strftime('%Y-%m-%d %H:%M')
                event_type = event['event_type']
                line = ""

                if event_type == 'PRIMARY_IP_CHANGE':
                    line = get_text('messages.log_event_primary', lang, from_ip=event.get('from_ip', '?'), to_ip=event.get('to_ip', '?'))
                elif event_type == 'FAILOVER':
                    line = get_text('messages.log_event_failover', lang, from_ip=event.get('from_ip', '?'), to_ip=event.get('to_ip', '?'))
                elif event_type == 'FAILBACK':
                    line = get_text('messages.log_event_failback', lang, to_ip=event.get('to_ip', '?'))
                elif event_type == 'LB_ROTATION':
                    line = get_text('messages.log_event_rotation', lang, to_ip=event.get('to_ip', '?'))

                if line:
                    message_parts.append(f"`[{ts}]` {line}")

        back_callback = f"status_select_policy|{policy_index_str}"

        buttons = [[InlineKeyboardButton(get_text('buttons.back_to_list', lang), callback_data=back_callback)]]

        await query.edit_message_text("\n".join(message_parts), reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

    except (IndexError, KeyError, ValueError):
        await query.edit_message_text(get_text('messages.session_expired_error', lang))

async def status_refresh_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Callback to refresh the status message."""
    query = update.callback_query
    await query.answer()
    await status_command(update, context)

async def clear_monitoring_state_on_startup(application: Application):
    application.bot_data.pop('last_health_results', None)
    application.bot_data.pop('backup_scores', None)
    application.bot_data.pop('backup_score_time', None)
    application.bot_data.pop('last_health_check_time', None)
    for status in application.bot_data.get('health_status', {}).values():
        status.pop('active_ip', None)
        status.pop('uptime_start', None)
        status.pop('downtime_start', None)
        status.pop('critical_alert_sent', None)

async def sync_dns_with_config(context):
    """Use the same health-validated path for an explicit synchronization."""
    await health_check_job(context, scheduled=False)

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update): return
    lang = get_user_lang(context)

    buttons = [
        [InlineKeyboardButton(get_text('buttons.wizard_start', lang), callback_data="wizard_start")],
        [InlineKeyboardButton(get_text('buttons.settings', lang), callback_data="go_to_settings")]
    ]
    reply_markup = InlineKeyboardMarkup(buttons)

    await update.message.reply_text(get_text('messages.welcome', lang), reply_markup=reply_markup)

async def language_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(context)
    kb = [[InlineKeyboardButton("🇮🇷 فارسی", callback_data="set_lang|fa"), InlineKeyboardButton("🇬🇧 English", callback_data="set_lang|en")]]
    await update.message.reply_text(get_text('messages.choose_language', lang), reply_markup=InlineKeyboardMarkup(kb))

async def list_records_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update): return
    clear_state(context)
    await display_account_list(update, context)

async def search_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update): return
    await update.message.reply_text(get_text('messages.search_menu_command_message', get_user_lang(context)))

async def bulk_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update): return
    if not context.user_data.get('selected_zone_id'):
        await update.message.reply_text(get_text('messages.no_zone_selected', get_user_lang(context))); return
    await bulk_start_callback(update, context)

async def add_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await add_callback(update, context)

async def backup_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update): return
    lang = get_user_lang(context)
    token = get_current_token(context)
    zone_id = context.user_data.get('selected_zone_id')
    if not token or not zone_id:
        await update.message.reply_text(get_text('messages.no_zone_selected', lang)); return
    await update.message.reply_text(get_text('messages.backup_in_progress', lang))
    records = await get_provider_dns_records(get_current_provider(context), token, zone_id)
    if not records:
        await update.message.reply_text(get_text('messages.no_records_found', lang)); return
    os.makedirs(BACKUP_DIR, exist_ok=True)
    backup_file_name = f"{context.user_data.get('selected_account_nickname', 'cf')}_{context.user_data['selected_zone_name']}_backup.json"
    backup_file_path = os.path.join(BACKUP_DIR, backup_file_name)
    try:
        with open(backup_file_path, "w", encoding='utf-8') as f: json.dump(records, f, indent=2)
        with open(backup_file_path, "rb") as f: await update.message.reply_document(f, filename=backup_file_name)
    finally:
        if os.path.exists(backup_file_path): os.remove(backup_file_path)

async def restore_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update): return
    lang = get_user_lang(context)
    if not context.user_data.get('selected_zone_id'):
        await update.message.reply_text(get_text('messages.no_zone_selected_for_restore', lang)); return
    await update.message.reply_text(get_text('messages.restore_prompt', lang))

async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update): return
    await show_settings_menu(update, context)

async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update): return
    lang = get_user_lang(context)
    doc = update.message.document
    if not doc.file_name.endswith('.json'):
        await update.message.reply_text(get_text('messages.invalid_file_format', lang)); return
    file = await doc.get_file()
    file_content = await file.download_as_bytearray()

    if context.user_data.get('state') == 'awaiting_settings_import_file' or context.user_data.get('settings_import_mode'):
        handled = await _handle_settings_import_document(update, context, file_content)
        if handled:
            return

    try:
        maybe_payload = json.loads(file_content)
        if isinstance(maybe_payload, dict) and maybe_payload.get('backup_type') == SETTINGS_BACKUP_TYPE:
            await update.message.reply_text(
                "📦 این فایل بکاپ تنظیمات ربات است.\n"
                "از مسیر Settings → Export / Import تنظیمات یکی از حالت‌های Import را انتخاب کن و دوباره فایل را بفرست.",
                parse_mode="HTML"
            )
            return
        backup_records = maybe_payload
    except json.JSONDecodeError:
        await update.message.reply_text(get_text('messages.invalid_json_content', lang)); return

    token = get_current_token(context)
    zone_id = context.user_data.get('selected_zone_id')
    if not token or not zone_id:
        await update.message.reply_text(get_text('messages.no_zone_selected_for_restore', lang)); return
    await update.message.reply_text(get_text('messages.restore_in_progress', lang))
    provider = get_current_provider(context)
    existing_records = await (arvan_get_dns_records(token, zone_id) if provider == 'arvan'
                              else get_dns_records(token, zone_id))
    if existing_records is None:
        await update.message.reply_text(get_text('messages.dns_unavailable', lang))
        return
    existing_map = {(r["type"], r["name"]): r for r in existing_records}
    restored, skipped, failed = 0, 0, 0
    for r in backup_records:
        if (r["type"], r["name"]) in existing_map: skipped += 1; continue
        res = await create_provider_record(get_current_provider(context), token, zone_id, r["type"], r["name"], r["content"], r.get("proxied", False))
        if res.get("success"): restored += 1
        else: failed += 1
        await asyncio.sleep(0.3)
    await update.message.reply_text(get_text('messages.restore_report', lang, restored=restored, skipped=skipped, failed=failed))
    context.user_data.pop('all_records', None)
    await display_records_list(update, context)

async def post_startup_tasks(application: Application):
    """
    Runs all necessary tasks after the application has been fully initialized.
    This function is called by the `post_init` argument in Application.builder().
    """
    await set_bot_commands(application)
    await clear_monitoring_state_on_startup(application)
    check_host.restore_rate_limit_state(application.bot_data.get('check_host_rate_limit', {}))

    job_queue = application.job_queue

    if HETZNER_CLOUD_ACCOUNTS:
        if not job_queue.get_jobs_by_name('hcloud_cost_history_job'):
            job_queue.run_repeating(hcloud_cost_history_job, interval=900, first=30, name='hcloud_cost_history_job')
        if not job_queue.get_jobs_by_name('hcloud_action_tracking_job'):
            job_queue.run_repeating(hcloud_action_tracking_job, interval=15, first=20, name='hcloud_action_tracking_job')

    if HETZNER_CLOUD_ACCOUNTS and not job_queue.get_jobs_by_name('hcloud_traffic_alerts'):
        job_queue.run_repeating(hcloud_traffic_job, interval=get_health_check_interval_seconds(load_config() or {}),
                                first=25, name='hcloud_traffic_alerts')

    if not job_queue.get_jobs_by_name("update_nodes_job"):
        job_queue.run_repeating(
            update_check_host_nodes_job,
            interval=timedelta(hours=24),
            first=timedelta(seconds=20),
            name="update_nodes_job"
        )

    if not job_queue.get_jobs_by_name("health_check_job"):
        health_interval = get_health_check_interval_seconds(load_config() or {})
        job_queue.run_repeating(health_check_job, interval=health_interval, first=15, name="health_check_job")
        logger.info(f"Health check job scheduled every {health_interval} seconds.")

    if not job_queue.get_jobs_by_name('cidr_monitor_job'):
        job_queue.run_repeating(cidr_monitor_job, interval=get_health_check_interval_seconds(load_config() or {}),
                                first=30, name='cidr_monitor_job')

    if not job_queue.get_jobs_by_name("daily_report_job"):
        report_time = datetime.strptime("04:30", "%H:%M").time()
        job_queue.run_daily(
            send_daily_report_job,
            time=report_time,
            name="daily_report_job"
        )
        logger.info(f"Daily report job scheduled to run every day at {report_time} UTC.")

async def debug_show_logs_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A debug command to show a summary of the latest health check run."""
    if not is_admin(update): return

    lang = get_user_lang(context)
    monitoring_log = await read_monitoring_log()

    if not monitoring_log:
        await send_or_edit(update, context, get_text('messages.debug_log_empty', lang))
        return

    last_event = monitoring_log[-1]
    last_timestamp = last_event['timestamp']

    last_run_events = [e for e in monitoring_log if e['timestamp'] == last_timestamp]

    ip_status_events = [e for e in last_run_events if e['event_type'] == 'IP_STATUS']
    other_events = [e for e in last_run_events if e['event_type'] != 'IP_STATUS']

    ts_formatted = datetime.fromisoformat(last_timestamp).strftime('%Y-%m-%d %H:%M:%S')
    message_parts = [
        get_text('messages.debug_log_header_last_run', lang),
        get_text('messages.debug_log_timestamp', lang, timestamp=ts_formatted)
    ]

    if ip_status_events:
        message_parts.append(get_text('messages.debug_log_ip_statuses_header', lang))
        unique_ips = sorted(list(set(e['ip'] for e in ip_status_events)))
        for ip in unique_ips:
            status_entry = next((e for e in ip_status_events if e['ip'] == ip), None)
            if status_entry:
                message_parts.append(get_text('messages.debug_log_ip_status_entry', lang, ip=ip, status=status_entry['status']))

    if other_events:
        message_parts.append(get_text('messages.debug_log_actions_header', lang))
        for event in other_events:
            event_type = event['event_type']
            if event_type == "FAILOVER":
                message_parts.append(get_text('messages.debug_log_action_failover', lang, **event))
            elif event_type == "LB_ROTATION":
                message_parts.append(get_text('messages.debug_log_action_rotation', lang, **event))
            elif event_type == "FAILBACK":
                message_parts.append(get_text('messages.debug_log_action_failback', lang, **event))

    await send_or_edit(update, context, "\n".join(message_parts))

async def noop_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query:
        await query.answer()

def main():
    """Starts the bot."""
    load_translations()
    persistence_file = "bot_data.pickle"
    if os.path.exists(persistence_file) and os.path.getsize(persistence_file) == 0:
        logger.warning(
            f"'{persistence_file}' is empty. Initializing with a valid empty structure."
        )
        initial_data = {
            "user_data": {},
            "chat_data": {},
            "bot_data": {},
            "conversations": {},
        }
        with open(persistence_file, "wb") as f:
            pickle.dump(initial_data, f)

    persistence = PicklePersistence(filepath=persistence_file)

    application = Application.builder() \
        .token(TELEGRAM_BOT_TOKEN) \
        .persistence(persistence) \
        .post_init(post_startup_tasks) \
        .build()

    def create_dummy_update_func(original_update, message_id, callback_data=None):
        return type('obj', (object,), {
            'callback_query': type('obj', (object,), {
                'is_dummy': True,
                'data': callback_data,
                'answer': (lambda *args, **kwargs: asyncio.sleep(0)),
                'edit_message_text': (lambda *args, **kwargs: application.bot.edit_message_text(chat_id=original_update.effective_chat.id, message_id=message_id, *args, **kwargs)),
                'message': type('obj', (object,), {'message_id': message_id, 'chat': original_update.effective_chat})
            }),
            'effective_user': original_update.effective_user,
            'effective_chat': original_update.effective_chat
        })
    application.create_dummy_update = create_dummy_update_func

    async def require_admin_callback(update, context):
        if not is_admin(update):
            from telegram.ext import ApplicationHandlerStop
            await update.callback_query.answer(get_text('messages.not_a_super_admin', get_user_lang(context)), show_alert=True)
            raise ApplicationHandlerStop

    application.add_handler(CallbackQueryHandler(require_admin_callback), group=-1)
    application.add_handler(CommandHandler("clearcommands", clear_commands_command))
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("wizard", wizard_start_command))
    application.add_handler(CommandHandler("language", language_command))
    application.add_handler(CommandHandler("list", list_records_command))
    application.add_handler(CommandHandler("search", search_command))
    application.add_handler(CommandHandler("bulk", bulk_command))
    application.add_handler(CommandHandler("add", add_command))
    application.add_handler(CommandHandler("backup", backup_command))
    application.add_handler(CommandHandler("restore", restore_command))
    application.add_handler(CommandHandler("settings", settings_command))
    application.add_handler(CommandHandler("hetzner", hcloud_menu_callback))
    application.add_handler(CommandHandler("debuglogs", debug_show_logs_command))

    application.add_handler(CallbackQueryHandler(lb_policy_change_algo_callback, pattern=r"^lb_policy_change_algo\|"))
    application.add_handler(CallbackQueryHandler(select_account_callback, pattern=r"^select_account\|"))
    application.add_handler(CallbackQueryHandler(back_to_accounts_callback, pattern="^back_to_accounts$"))
    application.add_handler(CallbackQueryHandler(zones_page_callback, pattern=r"^zones_page\|"))
    application.add_handler(CallbackQueryHandler(select_zone_callback, pattern=r"^select_zone\|"))
    application.add_handler(CallbackQueryHandler(back_to_zones_callback, pattern="^back_to_zones$"))
    application.add_handler(CallbackQueryHandler(list_page_callback, pattern=r"^list_page\|"))
    application.add_handler(CallbackQueryHandler(refresh_list_callback, pattern="^refresh_list$"))
    application.add_handler(CallbackQueryHandler(back_to_records_list_callback, pattern="^back_to_records_list$"))
    application.add_handler(CallbackQueryHandler(select_callback, pattern=r"^select\|"))
    application.add_handler(CallbackQueryHandler(change_record_type_callback, pattern=r"^change_type\|"))
    application.add_handler(CallbackQueryHandler(move_record_start_callback, pattern=r"^move_record_start\|"))
    application.add_handler(CallbackQueryHandler(move_select_dest_account_callback, pattern=r"^move_select_dest_account\|"))
    application.add_handler(CallbackQueryHandler(move_select_dest_zone_callback, pattern=r"^move_select_dest_zone\|"))
    application.add_handler(CallbackQueryHandler(move_delete_source_callback, pattern=r"^move_delete_source\|"))
    application.add_handler(CallbackQueryHandler(move_copy_complete_callback, pattern="^move_copy_complete$"))
    application.add_handler(CallbackQueryHandler(edit_callback, pattern=r"^edit\|"))
    application.add_handler(CallbackQueryHandler(confirm_change_callback, pattern="^confirm_change$"))
    application.add_handler(CallbackQueryHandler(toggle_proxy_callback, pattern=r"^toggle_proxy\|"))
    application.add_handler(CallbackQueryHandler(toggle_proxy_confirm_callback, pattern=r"^toggle_proxy_confirm\|"))
    application.add_handler(CallbackQueryHandler(delete_callback, pattern=r"^delete\|"))
    application.add_handler(CallbackQueryHandler(delete_confirm_callback, pattern=r"^delete_confirm\|"))
    application.add_handler(CallbackQueryHandler(add_callback, pattern="^add$"))
    application.add_handler(CallbackQueryHandler(add_type_callback, pattern=r"^add_type\|"))
    application.add_handler(CallbackQueryHandler(add_proxied_callback, pattern=r"^add_proxied\|"))
    application.add_handler(CallbackQueryHandler(add_retry_name_callback, pattern="^add_retry_name$"))
    application.add_handler(CallbackQueryHandler(search_menu_callback, pattern="^search_menu$"))
    application.add_handler(CallbackQueryHandler(search_by_name_callback, pattern="^search_by_name$"))
    application.add_handler(CallbackQueryHandler(search_by_ip_callback, pattern="^search_by_ip$"))
    application.add_handler(CallbackQueryHandler(select_callback, pattern=r"^select\|"))
    application.add_handler(CallbackQueryHandler(change_record_type_select_callback, pattern=r"^change_type_select\|"))
    application.add_handler(CallbackQueryHandler(clear_logs_confirm_callback, pattern="^clear_logs_confirm$"))
    application.add_handler(CallbackQueryHandler(clear_logs_execute_callback, pattern="^clear_logs_execute$"))
    application.add_handler(CallbackQueryHandler(log_retention_menu_callback, pattern="^log_retention_menu$"))
    application.add_handler(CallbackQueryHandler(set_log_retention_callback, pattern=r"^set_log_retention\|"))
    application.add_handler(CallbackQueryHandler(set_alias_start_callback, pattern=r"^set_alias_start\|"))
    application.add_handler(CallbackQueryHandler(set_record_alias_start_callback, pattern=r"^set_record_alias_start\|"))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CallbackQueryHandler(status_refresh_callback, pattern="^status_refresh$"))
    application.add_handler(CallbackQueryHandler(status_select_policy_callback, pattern=r"^status_select_policy\|"))
    application.add_handler(CallbackQueryHandler(manual_health_check_callback, pattern=r"^manual_check\|"))
    application.add_handler(CallbackQueryHandler(show_policy_log_callback, pattern=r"^show_policy_log\|"))
    application.add_handler(CallbackQueryHandler(clone_policy_start_callback, pattern=r"^clone_policy_start\|"))

    application.add_handler(CallbackQueryHandler(monitors_menu_callback, pattern="^monitors_menu$"))
    application.add_handler(CallbackQueryHandler(cidr_status_callback, pattern=r"^cidr_status\|"))
    application.add_handler(CallbackQueryHandler(cidr_settings_callback, pattern=r'^cidr_settings$'))
    application.add_handler(CallbackQueryHandler(cidr_setting_callback, pattern=r'^cidr_setting\|'))
    application.add_handler(CallbackQueryHandler(monitor_add_start_callback, pattern="^monitor_add_start$"))
    application.add_handler(CallbackQueryHandler(monitor_delete_confirm_callback, pattern=r"^monitor_delete_confirm\|"))
    application.add_handler(CallbackQueryHandler(monitor_delete_execute_callback, pattern=r"^monitor_delete_execute\|"))
    application.add_handler(CallbackQueryHandler(monitor_edit_menu_callback, pattern=r"^monitor_edit\|"))
    application.add_handler(CallbackQueryHandler(monitor_edit_field_callback, pattern=r"^monitor_edit_field\|"))
    application.add_handler(CallbackQueryHandler(monitor_toggle_enabled_callback, pattern="^monitor_toggle\\|"))
    application.add_handler(CallbackQueryHandler(groups_menu_callback, pattern="^groups_menu$"))
    application.add_handler(CallbackQueryHandler(group_add_start_callback, pattern="^group_add_start$"))
    application.add_handler(CallbackQueryHandler(group_delete_confirm_callback, pattern=r"^group_delete_confirm\|"))
    application.add_handler(CallbackQueryHandler(group_delete_execute_callback, pattern=r"^group_delete_execute\|"))
    application.add_handler(CallbackQueryHandler(group_edit_start_callback, pattern=r"^group_edit_start\|"))
    application.add_handler(CallbackQueryHandler(monitor_select_group_callback, pattern=r"^monitor_select_group\|"))
    application.add_handler(CallbackQueryHandler(monitor_change_group_start_callback, pattern=r"^monitor_change_group_start\|"))
    application.add_handler(CallbackQueryHandler(monitor_change_group_execute_callback, pattern=r"^monitor_change_group_execute\|"))
    application.add_handler(CallbackQueryHandler(policy_change_group_start_callback, pattern=r"^policy_change_group_start\|"))
    application.add_handler(CallbackQueryHandler(policy_change_group_execute_callback, pattern=r"^policy_change_group_execute\|"))
    application.add_handler(CallbackQueryHandler(monitor_select_group_callback, pattern=r"^monitor_select_group\|"))
    application.add_handler(CallbackQueryHandler(monitor_purge_old_ip_logs_callback, pattern=r"^monitor_purge_logs\|"))

    application.add_handler(CallbackQueryHandler(toggle_maintenance_callback, pattern=r"^toggle_maintenance\|"))

    application.add_handler(CallbackQueryHandler(wizard_select_account_callback, pattern=r"^wizard_select_account\|"))
    application.add_handler(CallbackQueryHandler(wizard_select_zone_callback, pattern=r"^wizard_select_zone\|"))
    application.add_handler(CallbackQueryHandler(wizard_set_monitoring_callback, pattern=r"^wizard_set_monitoring\|"))
    application.add_handler(CallbackQueryHandler(wizard_start_callback, pattern="^wizard_start$"))
    application.add_handler(CallbackQueryHandler(wizard_set_type_callback, pattern=r"^wizard_set_type\|"))
    application.add_handler(CallbackQueryHandler(wizard_cancel_callback, pattern="^wizard_cancel$"))
    application.add_handler(CallbackQueryHandler(wizard_lb_add_manual_callback, pattern="^wizard_lb_add_manual$"))

    application.add_handler(CallbackQueryHandler(bulk_start_callback, pattern="^bulk_start$"))
    application.add_handler(CallbackQueryHandler(bulk_cancel_callback, pattern="^bulk_cancel$"))
    application.add_handler(CallbackQueryHandler(bulk_select_all_callback, pattern=r"^bulk_select_all\|"))
    application.add_handler(CallbackQueryHandler(bulk_select_callback, pattern=r"^bulk_select\|"))
    application.add_handler(CallbackQueryHandler(bulk_delete_confirm_callback, pattern="^bulk_delete_confirm$"))
    application.add_handler(CallbackQueryHandler(bulk_delete_execute_callback, pattern="^bulk_delete_execute$"))
    application.add_handler(CallbackQueryHandler(bulk_change_ip_start_callback, pattern="^bulk_change_ip_start$"))
    application.add_handler(CallbackQueryHandler(bulk_change_ip_execute_callback, pattern="^bulk_change_ip_execute$"))

    application.add_handler(CallbackQueryHandler(set_lang_callback, pattern=r"^set_lang\|"))
    application.add_handler(CallbackQueryHandler(go_to_settings_callback, pattern="^go_to_settings$"))
    application.add_handler(CallbackQueryHandler(back_to_settings_main_callback, pattern="^back_to_settings_main$"))
    application.add_handler(CallbackQueryHandler(health_interval_menu_callback, pattern="^health_interval_menu$"))
    application.add_handler(CallbackQueryHandler(health_interval_set_callback, pattern="^health_interval_set\\|"))
    application.add_handler(CallbackQueryHandler(health_interval_custom_start_callback, pattern="^health_interval_custom_start$"))
    application.add_handler(CallbackQueryHandler(go_to_settings_from_alert_callback, pattern="^go_to_settings_from_alert$"))
    application.add_handler(CallbackQueryHandler(go_to_main_list_callback, pattern="^go_to_main_list$"))
    application.add_handler(CallbackQueryHandler(go_to_settings_from_startup_callback, pattern="^go_to_settings_from_startup$"))
    application.add_handler(CallbackQueryHandler(sync_now_callback, pattern="^sync_now$"))
    application.add_handler(CallbackQueryHandler(reporting_menu_callback, pattern="^reporting_menu$"))
    application.add_handler(CallbackQueryHandler(generate_report_callback, pattern=r"^report_generate\|"))

    application.add_handler(CallbackQueryHandler(show_settings_notifications_menu, pattern="^settings_notifications$"))
    application.add_handler(CallbackQueryHandler(notification_edit_recipients_callback, pattern=r"^notification_edit_recipients\|"))
    application.add_handler(CallbackQueryHandler(notification_add_member_start_callback, pattern="^notification_add_member_start$"))
    application.add_handler(CallbackQueryHandler(notification_remove_member_start_callback, pattern="^notification_remove_member_start$"))
    application.add_handler(CallbackQueryHandler(notification_remove_member_execute_callback, pattern=r"^notification_remove_member_execute\|"))
    application.add_handler(CallbackQueryHandler(toggle_notifications_callback, pattern="^toggle_notifications$"))
    application.add_handler(CallbackQueryHandler(add_recipient_start_callback, pattern="^add_recipient_start$"))
    application.add_handler(CallbackQueryHandler(remove_recipient_start_callback, pattern="^remove_recipient_start$"))
    application.add_handler(CallbackQueryHandler(remove_recipient_confirm_callback, pattern=r"^remove_recipient_confirm\|"))
    application.add_handler(CallbackQueryHandler(user_management_menu_callback, pattern="^user_management_menu$"))
    application.add_handler(CallbackQueryHandler(admin_add_start_callback, pattern="^admin_add_start$"))
    application.add_handler(CallbackQueryHandler(admin_remove_start_callback, pattern="^admin_remove_start$"))
    application.add_handler(CallbackQueryHandler(admin_remove_confirm_callback, pattern=r"^admin_remove_confirm\|"))

    application.add_handler(CallbackQueryHandler(copy_monitoring_confirm_callback, pattern=r"^copy_monitoring_confirm\|"))
    application.add_handler(CallbackQueryHandler(failover_start_backup_monitoring_callback, pattern=r"^failover_start_backup_monitoring\|"))
    application.add_handler(CallbackQueryHandler(settings_failover_policies_callback, pattern="^settings_failover_policies$"))
    application.add_handler(CallbackQueryHandler(apply_primary_now_callback, pattern=r"^apply_primary\|[a-f0-9]{16}\|[a-f0-9]{16}$", block=False))
    application.add_handler(CallbackQueryHandler(toggle_backup_ranking_callback, pattern=r"^backup_rank\|[a-f0-9]{16}\|[01]$"))
    application.add_handler(CallbackQueryHandler(failover_policy_view_callback, pattern=r"^failover_policy_view\|"))
    application.add_handler(CallbackQueryHandler(failover_policy_edit_callback, pattern=r"^failover_policy_edit\|"))
    application.add_handler(CallbackQueryHandler(failover_policy_add_start_callback, pattern="^failover_policy_add_start$"))
    application.add_handler(CallbackQueryHandler(failover_policy_delete_callback, pattern=r"^failover_policy_delete\|"))
    application.add_handler(CallbackQueryHandler(failover_policy_delete_confirm_callback, pattern=r"^failover_policy_delete_confirm\|"))
    application.add_handler(CallbackQueryHandler(failover_policy_edit_field_callback, pattern=r"^failover_policy_edit_field\|"))
    application.add_handler(CallbackQueryHandler(failover_policy_toggle_callback, pattern=r"^failover_policy_toggle\|"))
    application.add_handler(CallbackQueryHandler(failover_policy_toggle_failback_callback, pattern=r"^failover_policy_toggle_failback\|"))
    application.add_handler(CallbackQueryHandler(failover_policy_set_account_callback, pattern=r"^failover_policy_set_account\|"))
    application.add_handler(CallbackQueryHandler(failover_policy_set_zone_callback, pattern=r"^failover_policy_set_zone\|"))
    application.add_handler(CallbackQueryHandler(add_policy_failover_manual_primary_callback, pattern="^add_policy_failover_manual_primary$"))
    application.add_handler(CallbackQueryHandler(add_policy_failover_from_list_primary_callback, pattern="^add_policy_failover_from_list_primary$"))
    application.add_handler(CallbackQueryHandler(add_policy_failover_select_records_callback, pattern="^add_policy_failover_select_records$"))

    application.add_handler(CallbackQueryHandler(settings_lb_policies_callback, pattern="^settings_lb_policies$"))
    application.add_handler(CallbackQueryHandler(lb_policy_view_callback, pattern=r"^lb_policy_view\|"))
    application.add_handler(CallbackQueryHandler(lb_policy_edit_callback, pattern=r"^lb_policy_edit\|"))
    application.add_handler(CallbackQueryHandler(lb_policy_add_start_callback, pattern="^lb_policy_add_start$"))
    application.add_handler(CallbackQueryHandler(lb_policy_delete_callback, pattern=r"^lb_policy_delete\|"))
    application.add_handler(CallbackQueryHandler(lb_policy_delete_confirm_callback, pattern=r"^lb_policy_delete_confirm\|"))
    application.add_handler(CallbackQueryHandler(lb_policy_edit_field_callback, pattern=r"^lb_policy_edit_field\|"))
    application.add_handler(CallbackQueryHandler(lb_policy_toggle_callback, pattern=r"^lb_policy_toggle\|"))
    application.add_handler(CallbackQueryHandler(lb_policy_set_account_callback, pattern=r"^lb_policy_set_account\|"))
    application.add_handler(CallbackQueryHandler(lb_policy_set_zone_callback, pattern=r"^lb_policy_set_zone\|"))
    application.add_handler(CallbackQueryHandler(lb_policy_change_algo_callback, pattern=r"^lb_policy_change_algo\|"))
    application.add_handler(CallbackQueryHandler(policy_add_select_group_callback, pattern=r"^policy_add_select_group\|"))
    application.add_handler(CallbackQueryHandler(lb_ip_list_menu, pattern="^lb_ip_list_menu$"))
    application.add_handler(CallbackQueryHandler(lb_ip_edit_menu, pattern=r"^lb_ip_select\|"))
    application.add_handler(CallbackQueryHandler(lb_ip_edit_start_callback, pattern=r"^lb_ip_edit_start\|"))
    application.add_handler(CallbackQueryHandler(lb_ip_delete_prompt_callback, pattern=r"^lb_ip_delete_prompt\|"))
    application.add_handler(CallbackQueryHandler(lb_ip_delete_confirm_callback, pattern=r"^lb_ip_delete_confirm\|"))
    application.add_handler(CallbackQueryHandler(lb_ip_add_start_callback, pattern="^lb_ip_add_start$"))
    application.add_handler(CallbackQueryHandler(lb_ip_toggle_enable_callback, pattern="^lb_ip_toggle_enable$"))
    application.add_handler(CallbackQueryHandler(lb_add_item_manual_callback, pattern="^lb_add_item_manual$"))
    application.add_handler(CallbackQueryHandler(lb_add_item_list_start_account_callback, pattern="^lb_add_item_list_start_account$"))
    application.add_handler(CallbackQueryHandler(lb_add_item_list_select_account_callback, pattern=r"^lb_add_item_list_select_account\|"))
    application.add_handler(CallbackQueryHandler(lb_add_item_list_select_zone_callback, pattern=r"^lb_add_item_list_select_zone\|"))
    application.add_handler(CallbackQueryHandler(lb_add_item_list_toggle_record_callback, pattern=r"^lb_add_item_list_toggle_record\|"))
    application.add_handler(CallbackQueryHandler(lb_add_item_list_confirm_callback, pattern="^lb_add_item_list_confirm$"))
    application.add_handler(CallbackQueryHandler(lb_edit_item_manual_callback, pattern="^lb_edit_item_manual$"))
    application.add_handler(CallbackQueryHandler(add_policy_lb_manual_callback, pattern="^add_policy_lb_manual$"))
    application.add_handler(CallbackQueryHandler(add_policy_lb_from_list_callback, pattern="^add_policy_lb_from_list$"))
    application.add_handler(CallbackQueryHandler(add_policy_lb_select_records_callback, pattern="^add_policy_lb_select_records$"))
    application.add_handler(CallbackQueryHandler(confirm_pool_selection_callback, pattern="^confirm_pool_selection$"))
    application.add_handler(CallbackQueryHandler(lb_force_rotate_callback, pattern=r"^lb_force_rotate\|"))

    application.add_handler(CallbackQueryHandler(policy_force_update_nodes_callback, pattern="^policy_force_update_nodes$"))
    application.add_handler(CallbackQueryHandler(policy_edit_nodes_start_callback, pattern=r"^policy_edit_nodes\|"))
    application.add_handler(CallbackQueryHandler(policy_country_page_callback, pattern=r"^policy_country_page\|"))
    application.add_handler(CallbackQueryHandler(policy_select_country_callback, pattern=r"^policy_select_country\|"))
    application.add_handler(CallbackQueryHandler(policy_nodes_page_callback, pattern=r"^policy_nodes_page\|"))
    application.add_handler(CallbackQueryHandler(policy_toggle_node_callback, pattern=r"^policy_toggle_node\|"))
    application.add_handler(CallbackQueryHandler(policy_confirm_nodes_callback, pattern="^policy_confirm_nodes$"))
    application.add_handler(CallbackQueryHandler(policy_nodes_select_all_global_callback, pattern="^policy_nodes_select_all_global$"))
    application.add_handler(CallbackQueryHandler(policy_nodes_clear_all_global_callback, pattern="^policy_nodes_clear_all_global$"))
    application.add_handler(CallbackQueryHandler(policy_records_page_callback, pattern=r"^policy_records_page\|"))
    application.add_handler(CallbackQueryHandler(policy_select_record_callback, pattern=r"^policy_select_record\|"))
    application.add_handler(CallbackQueryHandler(policy_confirm_records_callback, pattern="^policy_confirm_records$"))
    application.add_handler(CallbackQueryHandler(policy_set_failback_callback, pattern=r"^policy_set_failback\|"))

    application.add_handler(CallbackQueryHandler(noop_callback, pattern="^noop$"))
    
    hcloud_callbacks = [
        (hcloud_unused_ips_callback, r'^hcloud_unused_ips(\|\d+)?$'),
        (hcloud_search_callback, r'^hcloud_search\|'),
        (hcloud_clear_search_callback, r'^hcloud_clear_search\|'),
        (hcloud_buy_ip_callback, r'^hcloud_buy_ip\|'),
        (hcloud_action_status_callback, r'^hcloud_action_status\|'),
        (hcloud_recovery_callback, r'^hcloud_recovery\|'),
        (hcloud_saved_image_callback, r'^hcloud_saved_image\|'),
        (hcloud_restore_preview_callback, r'^hcloud_restore_preview\|'),
        (hcloud_restore_apply_callback, r'^hcloud_restore_apply\|'),
        (hcloud_clone_image_callback, r'^hcloud_clone_image\|'),
        (hcloud_keys_page_callback, r'^hcloud_keys_page(\|\d+)?$'),
        (hcloud_key_toggle_callback, r'^hcloud_key_toggle\|'),
        (hcloud_keys_none_callback, r'^hcloud_keys_none$'),
        (hcloud_create_review_callback, r'^hcloud_create_review$'),
        (hcloud_traffic_alert_toggle_callback, r'^hcloud_outgoing_alert_toggle$'),
        (hcloud_menu_callback, "^hcloud_menu$"),
        (hcloud_account_callback, r"^hcloud_account\|"),
        (hcloud_servers_callback, r"^hcloud_servers(\|\d+)?$"),
        (hcloud_server_callback, r"^hcloud_server\|[^|]+$"),
        (hcloud_confirm_callback, r"^hcloud_confirm\|"),
        (hcloud_action_callback, r"^hcloud_action\|"),
        (hcloud_delete_confirm_callback, r"^hcloud_delete_confirm\|"),
        (hcloud_server_unprotect_delete_callback, r"^hcloud_server_unprotect_delete\|"),
        (hcloud_delete_server_callback, r"^hcloud_delete_server\|"),
        (hcloud_rebuild_select_callback, r"^hcloud_rebuild_select\|"),
        (hcloud_rebuild_confirm_callback, r"^hcloud_rebuild_confirm\|"),
        (hcloud_rebuild_callback, r"^hcloud_rebuild\|"),
        (hcloud_rescale_select_callback, r"^hcloud_rescale_select\|"),
        (hcloud_rescale_confirm_callback, r"^hcloud_rescale_confirm\|"),
        (hcloud_rescale_callback, r"^hcloud_rescale\|"),
        (hcloud_rename_server_start_callback, r"^hcloud_rename_server_start\|"),
        (hcloud_snapshots_callback, r"^hcloud_snapshots(\|\d+)?$"),
        (hcloud_server_snapshots_callback, r"^hcloud_server_snapshots\|"),
        (hcloud_snapshot_callback, r"^hcloud_snapshot\|"),
        (hcloud_snapshot_create_callback, r"^hcloud_snapshot_create\|"),
        (hcloud_snapshot_delete_confirm_callback, r"^hcloud_snapshot_delete_confirm\|"),
        (hcloud_snapshot_delete_callback, r"^hcloud_snapshot_delete\|"),
        (hcloud_snapshot_unprotect_callback, r"^hcloud_snapshot_unprotect\|"),
        (hcloud_snapshot_protect_callback, r"^hcloud_snapshot_protect\|"),
        (hcloud_firewalls_callback, r"^hcloud_firewalls(\|\d+)?$"),
        (hcloud_firewall_attach_select_callback, r"^hcloud_firewall_attach_select\|"),
        (hcloud_firewall_callback, r"^hcloud_firewall\|"),
        (hcloud_server_firewalls_callback, r"^hcloud_server_firewalls\|"),
        (hcloud_server_firewall_attach_select_callback, r"^hcloud_server_firewall_attach_select\|"),
        (hcloud_server_firewall_attach_confirm_callback, r"^hcloud_server_firewall_attach_confirm\|"),
        (hcloud_server_firewall_attach_callback, r"^hcloud_server_firewall_attach\|"),
        (hcloud_server_firewall_detach_confirm_callback, r"^hcloud_server_firewall_detach_confirm\|"),
        (hcloud_server_firewall_detach_callback, r"^hcloud_server_firewall_detach\|"),
        (hcloud_fip_delete_confirm_callback, "^hcloud_fip_delete_confirm\\|"),
        (hcloud_fip_delete_callback, "^hcloud_fip_delete\\|"),
        (hcloud_primary_delete_confirm_callback, "^hcloud_primary_delete_confirm\\|"),
        (hcloud_primary_delete_callback, "^hcloud_primary_delete\\|"),
        (hcloud_fips_callback, "^hcloud_fips(\\|\\d+)?$"),
        (hcloud_fip_callback, r"^hcloud_fip\|"),
        (hcloud_fip_assign_select_callback, r"^hcloud_fip_assign_select\|"),
        (hcloud_fip_assign_confirm_callback, r"^hcloud_fip_assign_confirm\|"),
        (hcloud_fip_assign_callback, r"^hcloud_fip_assign\|"),
        (hcloud_fip_unassign_confirm_callback, r"^hcloud_fip_unassign_confirm\|"),
        (hcloud_fip_unassign_callback, r"^hcloud_fip_unassign\|"),
        (hcloud_primary_ips_callback, "^hcloud_primary_ips(\\|\\d+)?$"),
        (hcloud_primary_ip_callback, r"^hcloud_primary_ip\|"),
        (hcloud_server_primary_ips_callback, r"^hcloud_server_primary_ips\|"),
        (hcloud_primary_assign_select_callback, r"^hcloud_primary_assign_select\|"),
        (hcloud_primary_assign_confirm_callback, r"^hcloud_primary_assign_confirm\|"),
        (hcloud_primary_assign_callback, r"^hcloud_primary_assign\|"),
        (hcloud_primary_unassign_confirm_callback, r"^hcloud_primary_unassign_confirm\|"),
        (hcloud_primary_unassign_callback, r"^hcloud_primary_unassign\|"),
        (hcloud_primary_protect_callback, r"^hcloud_primary_protect\|"),
        (hcloud_usage_callback, "^hcloud_usage(\\|\\d+)?$"),
        (hcloud_create_server_start_callback, "^hcloud_create_server_start$"),
        (hcloud_create_server_type_page_callback, r"^hcloud_create_type_page\|"),
        (hcloud_create_type_callback, r"^hcloud_create_type\|"),
        (hcloud_create_image_page_callback, r"^hcloud_create_image_page\|"),
        (hcloud_create_image_callback, r"^hcloud_create_image\|"),
        (hcloud_create_location_retry_callback, "^hcloud_create_location_retry$"),
        (hcloud_create_location_callback, r"^hcloud_create_location\|"),
        (hcloud_create_confirm_callback, "^hcloud_create_confirm(\\|[a-f0-9]+)?$"),
        (hcloud_traffic_alert_toggle_callback, "^hcloud_traffic_alert_toggle$"),
        (hcloud_create_fip_start_callback, "^hcloud_create_fip_start$"),
        (hcloud_create_fip_callback, r"^hcloud_create_fip\|"),
        (hcloud_create_primary_start_callback, "^hcloud_create_primary_start$"),
        (hcloud_create_primary_for_server_callback, r"^hcloud_create_primary_for_server\|"),
        (hcloud_create_primary_callback, r"^hcloud_create_primary\|"),
    ]
    
    for callback_func, pattern in hcloud_callbacks:
        wrapped_handler = create_hcloud_handler(callback_func)
        application.add_handler(CallbackQueryHandler(wrapped_handler, pattern=pattern))
    
    wrapped_handler = create_hcloud_handler(hcloud_create_primary_start_callback)
    application.add_handler(CallbackQueryHandler(wrapped_handler, pattern=r"^hcloud_create_primary_for_server_start\|"))

    application.add_handler(CallbackQueryHandler(settings_backup_menu_callback, pattern="^settings_backup_menu$"))
    application.add_handler(CallbackQueryHandler(settings_export_callback, pattern="^settings_export$"))
    application.add_handler(CallbackQueryHandler(settings_import_start_callback, pattern=r"^settings_import_start\|"))
    application.add_handler(CallbackQueryHandler(settings_import_apply_callback, pattern=r"^settings_import_apply\|"))

    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    application.add_handler(MessageHandler(filters.Document.MimeType("application/json"), handle_document))

    logger.info("Bot is running...")
    application.run_polling()

if __name__ == "__main__":
    main()
