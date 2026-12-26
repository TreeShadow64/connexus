import asyncio
import socket
import json
import logging
import mimetypes
import os
import platform
import queue
import subprocess
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import cv2
import numpy as np
import pyvirtualcam
import websockets
from websockets.asyncio.server import serve
from pynput.keyboard import Controller as KeyboardController
from pynput.keyboard import Key
from pynput.mouse import Button
from pynput.mouse import Controller as MouseController

import psutil

from core import auth
from core import dashboard_server
from core import external_apps
from core import pairing
from core import ui_state
from core import discovery
from casting import dlna_cast
from casting import dlna_server
from files import file_browser
from cloud import firebase_relay
from files import ftp_server
from files import private_folder
from remote_input import service_client
from core import wol
from remote_input import mouse_guard
from streaming import screen_stream
from streaming import tv_screen as tv_screen_module
from streaming import tv_audio as tv_audio_module
from streaming import audio_route as audio_route_module
from core import updater
from casting import webos_discovery
from casting import webos_remote
from core.paths import app_dir

HOST = "0.0.0.0"
PORT = 8765
MEDIA_HTTP_PORT = 8766
SCREEN_PORT = 8767
PROJECTOR_PORT = 8768
VIRTUALCAM_PORT = 8769
# 8770 e' riservata al servizio elevato (hub_service_helper/service_client),
# 8771 dashboard, 8772 DLNA: la webcam UVC non puo' stare su nessuna di queste.
UVCCAM_PORT = 8773

WEBOS_CONFIG_PATH = app_dir() / "webos_config.json"
MEDIA_DIR = app_dir() / "media"
MEDIA_DIR.mkdir(exist_ok=True)

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("hub-server")


def _enable_file_log():
    """L'exe non ha console: senza file di log un errore non lascia traccia.
    connexus.log sta accanto all'exe (ruotato a 1 MB, 2 copie)."""
    try:
        from logging.handlers import RotatingFileHandler
        handler = RotatingFileHandler(app_dir() / "connexus.log", maxBytes=1_000_000,
                                      backupCount=2, encoding="utf-8")
        handler.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
        logging.getLogger().addHandler(handler)
    except OSError:
        pass


_enable_file_log()

mouse = MouseController()
keyboard = KeyboardController()

SPECIAL_KEYS = {
    "enter": Key.enter,
    "backspace": Key.backspace,
    "space": Key.space,
    "volume_up": Key.media_volume_up,
    "volume_down": Key.media_volume_down,
    "volume_mute": Key.media_volume_mute,
}

last_renderers = []
tv_pointer = webos_remote.PointerSession()
_last_media_key = 0.0
_last_seek_key = 0.0

# Blocco manuale di "Schermo PC" e "Projector" dalle Impostazioni: di
# default disattivo (le due funzioni restano sempre accessibili dal
# telefono), attivabile su richiesta per negare nuove connessioni e
# interrompere quelle gia' in corso in un colpo solo.
remote_screen_blocked = False
screen_share_sockets = set()
projector_sockets = set()

# Stesso meccanismo, ma per le due webcam (Virtual Camera e Camera UVC):
# anche queste si avviano sempre dal telefono, mai dal PC.
remote_webcam_blocked = False
virtualcam_sockets = set()
uvccam_sockets = set()

_main_loop = None

SERVER_START_TIME = time.time()

# Connessioni attive sul canale principale (mouse/tastiera/TV/file...): usato
# solo dalla dashboard PC per mostrare "quanti dispositivi sono collegati ora".
connected_clients = set()

# Registro delle cartelle condivise attualmente attive: chiave = id della
# connessione websocket che condivide (o "__pc_share__" per la condivisione
# del PC stesso, che non e' un client websocket), cosi' si rimuove da sola
# alla disconnessione per i telefoni. Serve solo a rendere visibile agli
# altri device chi sta condividendo cosa in questo momento (non trasporta
# i file: quelli passano per l'FTP di chi condivide).
shared_devices = {}
shared_devices_lock = threading.Lock()
PC_SHARE_KEY = "__pc_share__"

pc_ftp_server = None
dlna_media_server = None
private_folder_server = None


def _paths_overlap(first, second):
    try:
        a, b = Path(first).resolve(), Path(second).resolve()
        return a == b or a in b.parents or b in a.parents
    except (OSError, TypeError, ValueError):
        return False


def _private_overlap(folder):
    current = private_folder_server.status()["folder"] if private_folder_server else ""
    return bool(current and _paths_overlap(folder, current))

# Stato della webcam UVC visto dalla dashboard PC: e' l'unico dei tre stream
# (schermo/projector/virtualcam) il cui oggetto vive per la durata di una
# singola connessione invece che come singleton di modulo, quindi serve un
# posto separato dove renderlo visibile dall'esterno.
uvccam_status = {"active": False, "device": None}
active_uvccam_streamer = None

INPUT_COMMANDS = {"move", "click", "text", "key", "scroll"}


def handle_input_command(data):
    """Mouse/tastiera: prova prima il servizio elevato (funziona anche su
    finestre UAC e schermata di blocco), poi ricade su pynput se il
    servizio non e' installato o non risponde."""
    try:
        service_client.send_command(data)
        return
    except service_client.ServiceUnavailable:
        pass

    cmd = data.get("type")
    if cmd == "move":
        mouse.move(data.get("dx", 0), data.get("dy", 0))
    elif cmd == "click":
        buttons = {
            "right": Button.right, "middle": Button.middle,
            "back": Button.x1, "forward": Button.x2,
        }
        mouse.click(buttons.get(data.get("button"), Button.left))
    elif cmd == "scroll":
        mouse.scroll(0, data.get("amount", 0))
    elif cmd == "text":
        keyboard.type(data.get("value", ""))
    elif cmd == "key":
        key = SPECIAL_KEYS.get(data.get("value"))
        if key is not None:
            keyboard.press(key)
            keyboard.release(key)


_SENSITIVE_LOG_KEYS = {"custom_token", "token"}


def _redact_for_log(data):
    """I comandi via WebSocket includono token (auth, custom_token per
    'Trova dispositivo') e il testo digitato dalla tastiera remota (puo'
    essere una password): non vanno mai scritti per intero nei log."""
    if not isinstance(data, dict):
        return data
    redacted = {k: ("***" if k in _SENSITIVE_LOG_KEYS else v) for k, v in data.items()}
    if data.get("type") == "text" and "value" in redacted:
        redacted["value"] = "***"
    return redacted


def handle_command(data, conn_key=None, peer_ip=None):
    """Esegue un comando ricevuto dal telefono. Ritorna una risposta opzionale da rimandare al client."""
    cmd = data.get("type")
    if cmd in INPUT_COMMANDS:
        handle_input_command(data)
    elif cmd == "share_status":
        with shared_devices_lock:
            if data.get("sharing"):
                shared_devices[conn_key] = {
                    "name": data.get("name", "dispositivo"),
                    "folder": data.get("folder", ""),
                    "ip": peer_ip,
                    "ftp_port": data.get("ftp_port", 0),
                }
            else:
                shared_devices.pop(conn_key, None)
        return {"type": "share_ok"}
    elif cmd == "list_shares":
        with shared_devices_lock:
            others = [v for k, v in shared_devices.items() if k != conn_key]
        return {"type": "share_list", "devices": others}
    elif cmd == "list_processes":
        return {"type": "process_list", "processes": list_processes()}
    elif cmd == "kill_process":
        return kill_process(data.get("pid"))
    elif cmd == "uac_accept":
        try:
            service_client.send_command(data)
            return {"type": "tv_ok", "message": "Comando UAC inviato"}
        except service_client.ServiceUnavailable as e:
            return {"type": "tv_error", "message": f"Servizio non disponibile: {str(e) or type(e).__name__}"}
    elif cmd in ("launch_parsec", "launch_vpn", "apps_get", "apps_set"):
        return handle_external_apps(cmd, data)
    elif cmd == "tvscreen_stop":
        tv_screen_stop()
        return {"type": "tv_ok", "message": "Secondo schermo fermato"}
    elif cmd == "tvscreen_status":
        return {"type": "tvscreen_status", **tv_screen_status()}
    elif cmd == "system_power":
        return system_power(data.get("action", ""))
    elif cmd == "get_mac_address":
        mac = get_mac_address()
        return {"type": "mac_address", "mac": mac} if mac else \
               {"type": "vpn_error", "message": "Impossibile leggere l'indirizzo MAC"}
    elif cmd == "cast_discover":
        return cast_discover()
    elif cmd == "cast_play":
        return cast_play(data.get("file", ""), data.get("renderer_index", 0))
    elif cmd == "cast_pause":
        return cast_transport("pause", data.get("renderer_index", 0))
    elif cmd == "cast_stop":
        return cast_transport("stop", data.get("renderer_index", 0))
    elif cmd == "service_status":
        installed = service_client.is_installed()
        return {
            "type": "service_status_result",
            "installed": installed,
            "message": (
                "Servizio UAC/lock screen attivo" if installed
                else "Servizio non installato: mouse/tastiera funzionano solo nel desktop normale"
            ),
        }
    elif cmd == "fs_list":
        path = data.get("path", "")
        try:
            entries = file_browser.list_directory(path)
            return {
                "type": "fs_list_result",
                "path": path,
                "parent": file_browser.parent_of(path),
                "entries": entries,
            }
        except file_browser.FileBrowserError as e:
            return {"type": "fs_error", "message": str(e)}
    elif cmd in ("tv_mode", "tv_mode_get"):
        if cmd == "tv_mode":
            set_tv_mode(data.get("mode"))
        return tv_mode_reply()
    elif cmd in ("tv_audio_route", "tv_audio_route_get"):
        if cmd == "tv_audio_route":
            audio_route_module.route.set_route(data.get("route"))
            tv_screen_module.tv_screen.set_audio_route(audio_route_module.route.route)
        return tv_audio_route_reply()
    elif cmd in ("mouse_lock", "mouse_lock_get"):
        if cmd == "mouse_lock":
            if "mode" in data:
                mouse_guard.guard.set_mode(data.get("mode"))
            else:
                mouse_guard.guard.set_locked(bool(data.get("enabled")))
        return mouse_lock_reply()
    elif cmd == "register_account":
        return firebase_relay.register_account(data.get("custom_token", ""))
    return None


def _load_webos_config():
    # prima installazione: il file nasce solo all'abbinamento della TV
    try:
        return json.loads(WEBOS_CONFIG_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _save_webos_client_key(client_key):
    config = _load_webos_config()
    config["client_key"] = client_key
    WEBOS_CONFIG_PATH.write_text(json.dumps(config, indent=4))


def _save_webos_config(config):
    WEBOS_CONFIG_PATH.write_text(json.dumps(config, indent=4))


async def _tv_discover():
    tvs = await asyncio.to_thread(webos_discovery.discover)
    config = _load_webos_config()
    return {"type": "tv_found", "tvs": tvs,
            "current_ip": config.get("tv_ip", ""), "current_name": config.get("tv_name", "")}


def _tv_set(ip, uuid="", name=""):
    """Sceglie la TV da controllare. La chiave di abbinamento vale solo per la
    TV che l'ha emessa: se si passa a un'altra TV va rifatto l'abbinamento."""
    ip = str(ip or "").strip()
    if not webos_discovery.is_valid_tv_ip(ip):
        return {"type": "tv_error", "message": "Indirizzo IP non valido: serve un indirizzo della rete di casa (es. 192.168.1.20)"}
    config = _load_webos_config()
    same_tv = (uuid and uuid == config.get("tv_uuid")) or (not uuid and ip == config.get("tv_ip"))
    if not same_tv:
        config.pop("client_key", None)
    config["tv_ip"] = ip
    if uuid:
        config["tv_uuid"] = uuid
    if name:
        config["tv_name"] = name
    _save_webos_config(config)
    log.info(f"TV selezionata: {name or '?'} ({ip})")
    return {"type": "tv_ok", "message": f"TV selezionata: {name or ip}", "paired": bool(config.get("client_key"))}


_tv_heal_retry_at = 0.0


async def _tv_reachable(ip):
    for port in (3001, 3000):
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), 1.0)
            writer.close()
            return True
        except (OSError, asyncio.TimeoutError):
            continue
    return False


async def _heal_tv_ip(config):
    """Il router puo' assegnare alla TV un altro IP: se quello salvato non
    risponde si rilancia la ricerca e si ritrova la stessa TV dal suo UUID."""
    global _tv_heal_retry_at
    ip = config["tv_ip"]
    if await _tv_reachable(ip):
        return ip
    uuid = config.get("tv_uuid")
    if not uuid or time.monotonic() < _tv_heal_retry_at:
        return ip
    for tv in await asyncio.to_thread(webos_discovery.discover):
        if tv["uuid"] == uuid and tv["ip"] != ip:
            config["tv_ip"] = tv["ip"]
            _save_webos_config(config)
            log.info(f"TV ritrovata a un nuovo indirizzo: {ip} -> {tv['ip']}")
            return tv["ip"]
    _tv_heal_retry_at = time.monotonic() + 30
    return ip


async def _remember_tv_identity(ip):
    """Per le TV abbinate prima dell'elenco: registra UUID e nome, cosi' potranno
    essere ritrovate se cambiano indirizzo."""
    for tv in await asyncio.to_thread(webos_discovery.discover):
        if tv["ip"] == ip:
            config = _load_webos_config()
            config["tv_uuid"], config["tv_name"] = tv["uuid"], tv["name"]
            _save_webos_config(config)
            return


async def handle_async_command(data):
    """Comandi che richiedono I/O di rete asincrono (telecomando TV via webOS)."""
    cmd = data.get("type")
    if cmd == "tv_discover":
        return await _tv_discover()
    if cmd == "tv_set":
        return _tv_set(data.get("ip"), data.get("uuid", ""), data.get("name", ""))

    config = _load_webos_config()
    tv_ip = config.get("tv_ip", "").strip()

    if not tv_ip:
        return {"type": "tv_error", "message": "Nessuna TV scelta: premi ABBINA TV per cercarla sulla rete"}
    tv_ip = await _heal_tv_ip(config)

    if cmd == "tvscreen_open":
        started = await asyncio.to_thread(tv_screen_start, data.get("profile"))
        if not started.get("ok"):
            return {"type": "tv_error", "message": started["error"]}
        url = tv_screen_url()
        extra = str(data.get("extra", ""))
        if extra and all(c.isalnum() or c in "=&_.-" for c in extra) and len(extra) < 60:
            url += "&" + extra.lstrip("&")        # parametri di diagnostica della pagina (fs=0, lab=...)
        try:
            if data.get("reset"):
                # ripristino: chiude il browser della TV (decodificatore, fuoco e stato di prima)
                # e lo riapre pulito; l'OK automatico qui sotto gli ridà i tasti
                try:
                    await webos_remote.send_request(tv_ip, config.get("client_key"),
                                                    "ssap://system.launcher/close",
                                                    {"id": "com.webos.app.browser"}, 5)
                except Exception:
                    pass
                await asyncio.sleep(3)
            opened_at = time.time()
            await webos_remote.open_url(tv_ip, config.get("client_key"), url)
            warm = data.get("warm")
            global _last_tv_open
            _last_tv_open = (tv_ip, config.get("client_key"), url)
            if warm is None and get_tv_mode() == "rtc":
                # in modalita' veloce il video WebRTC resta nero (nessun fotogramma decodificato) se il
                # browser della TV e' appena stato avviato; riaprendo la pagina con il comando di avvio
                # quando il browser e' gia' in esecuzione si vede. Sapere se era gia' aperto e' inaffidabile
                # (corse con il cambio di app): la riapertura si fa sempre.
                warm = 3
            if isinstance(warm, (int, float)) and 0 < warm <= 30:
                asyncio.create_task(_reopen_when_running(tv_ip, config.get("client_key"), url, warm, opened_at))
            asyncio.create_task(_focus_tv_page(tv_ip, config.get("client_key"), opened_at))
            global _tv_keepalive_task
            if _tv_keepalive_task is None:
                _tv_keepalive_task = asyncio.create_task(_tv_keepalive(tv_ip, config.get("client_key")))
        except Exception as e:
            reason = "la TV non risponde (accesa e sulla stessa rete?)" if isinstance(e, (TimeoutError, asyncio.TimeoutError, OSError))                 else (str(e) or type(e).__name__)
            return {"type": "tv_error", "url": url,
                    "message": f"Secondo schermo pronto, ma non si apre sulla TV: {reason}. "
                               f"Apri a mano il browser della TV su: {url}"}
        return {"type": "tv_ok", "message": "Secondo schermo aperto sulla TV", "url": url}

    if cmd == "tv_pair":
        try:
            client_key = await webos_remote.pair(tv_ip, config.get("client_key") or None)
            _save_webos_client_key(client_key)
            if not config.get("tv_uuid"):
                await _remember_tv_identity(tv_ip)
            log.info(f"TV {tv_ip} abbinata con successo")
            return {"type": "tv_ok", "message": "TV abbinata con successo"}
        except Exception as e:
            log.warning(f"Abbinamento TV fallito: {e}")
            return {"type": "tv_error", "message": f"Abbinamento fallito: {str(e) or type(e).__name__}"}

    elif cmd == "tv_command":
        action = data.get("action", "")
        uri = webos_remote.BUTTON_URIS.get(action)
        if not uri:
            return {"type": "tv_error", "message": f"Comando sconosciuto: {action}"}
        try:
            await webos_remote.send_request(tv_ip, config.get("client_key"), uri)
            return {"type": "tv_ok", "message": f"Comando inviato: {action}"}
        except Exception as e:
            log.warning(f"Comando TV fallito ({action}): {e}")
            return {"type": "tv_error", "message": f"Comando fallito: {str(e) or type(e).__name__}"}

    elif cmd == "tv_dpad":
        direction = data.get("direction", "")
        button_name = webos_remote.DPAD_BUTTON_NAMES.get(direction)
        if not button_name:
            return {"type": "tv_error", "message": f"Direzione sconosciuta: {direction}"}
        try:
            await webos_remote.send_button(tv_ip, config.get("client_key"), button_name)
            return {"type": "tv_ok", "message": f"D-pad: {direction}"}
        except Exception as e:
            log.warning(f"D-pad TV fallito ({direction}): {e}")
            return {"type": "tv_error", "message": f"D-pad fallito: {str(e) or type(e).__name__}"}

    elif cmd == "tv_pointer":
        kind = data.get("kind")
        try:
            key = config.get("client_key")
            if kind == "move":
                await tv_pointer.move(tv_ip, key, data.get("dx", 0), data.get("dy", 0))
            elif kind == "click":
                await tv_pointer.click(tv_ip, key)
            elif kind == "scroll":
                await tv_pointer.scroll(tv_ip, key, data.get("dy", 0))
            else:
                return {"type": "tv_error", "message": f"Puntatore: azione sconosciuta {kind}"}
            return {"type": "tv_pointer_ok"}
        except Exception as e:
            log.warning(f"Puntatore TV fallito ({kind}): {e}")
            return {"type": "tv_error", "message": f"Puntatore fallito: {str(e) or type(e).__name__}"}

    elif cmd == "tv_button":
        name = data.get("name", "")
        button_name = webos_remote.REMOTE_BUTTON_NAMES.get(name)
        if not button_name:
            return {"type": "tv_error", "message": f"Tasto sconosciuto: {name}"}
        try:
            await webos_remote.send_button(tv_ip, config.get("client_key"), button_name)
            return {"type": "tv_ok", "message": f"Tasto: {name}"}
        except Exception as e:
            log.warning(f"Tasto TV fallito ({name}): {e}")
            return {"type": "tv_error", "message": f"Tasto fallito: {str(e) or type(e).__name__}"}

    elif cmd == "tv_list_apps":
        try:
            apps = await webos_remote.list_apps(tv_ip, config.get("client_key"))
            return {"type": "tv_apps", "apps": apps}
        except Exception as e:
            log.warning(f"Elenco app TV fallito: {e}")
            return {"type": "tv_error", "message": f"Elenco app fallito: {str(e) or type(e).__name__}"}

    elif cmd == "tv_launch_app":
        app_id = data.get("app_id", "")
        try:
            await webos_remote.launch_app(tv_ip, config.get("client_key"), app_id)
            return {"type": "tv_ok", "message": f"Avviata app: {app_id}"}
        except Exception as e:
            log.warning(f"Avvio app TV fallito ({app_id}): {e}")
            return {"type": "tv_error", "message": f"Avvio app fallito: {str(e) or type(e).__name__}"}

    elif cmd == "tv_list_inputs":
        try:
            inputs = await webos_remote.list_inputs(tv_ip, config.get("client_key"))
            return {"type": "tv_inputs", "inputs": inputs}
        except Exception as e:
            log.warning(f"Elenco input TV fallito: {e}")
            return {"type": "tv_error", "message": f"Elenco input fallito: {str(e) or type(e).__name__}"}

    elif cmd == "tv_switch_input":
        input_id = data.get("input_id", "")
        try:
            await webos_remote.switch_input(tv_ip, config.get("client_key"), input_id)
            return {"type": "tv_ok", "message": f"Sorgente: {input_id}"}
        except Exception as e:
            log.warning(f"Cambio input TV fallito ({input_id}): {e}")
            return {"type": "tv_error", "message": f"Cambio input fallito: {str(e) or type(e).__name__}"}

    return None


ASYNC_COMMANDS = {
    "tv_pair", "tv_command", "tv_dpad", "tv_button",
    "tv_list_apps", "tv_launch_app", "tv_list_inputs", "tv_switch_input",
    "tv_discover", "tv_set", "tvscreen_open", "tv_pointer",
}


def mouse_lock_reply():
    mode = mouse_guard.guard.mode
    message = {
        mouse_guard.MODE_FREE: "Mouse libero di passare tra gli schermi",
        mouse_guard.MODE_PRIMARY: "Mouse bloccato solo sullo schermo 1",
        mouse_guard.MODE_SECONDARY: "Mouse bloccato solo sullo schermo 2 (TV)",
    }[mode]
    return {"type": "mouse_lock_state", "locked": mode != mouse_guard.MODE_FREE,
            "mode": mode, "message": message}


_last_tv_open = None


def tv_reopen_request():
    """Richiesta dalla pagina della TV ("nessun fotogramma"): riapre la pagina con il comando di avvio."""
    last = _last_tv_open
    if last is None or _main_loop is None:
        return False
    tv_ip, client_key, url = last
    asyncio.run_coroutine_threadsafe(_reopen_when_running(tv_ip, client_key, url, 0, time.time()), _main_loop)
    return True


async def _reopen_when_running(tv_ip, client_key, url, delay, opened_at):
    """Con il browser della TV appena avviato il video WebRTC resta nero; riaprendo la pagina quando il
    browser e' gia' in esecuzione si vede. Si aspetta che la pagina si faccia sentire (il browser da Netflix
    puo' metterci 15-20 s), poi qualche secondo, e solo allora si riapre. Gira in secondo piano."""
    screen = tv_screen_module.tv_screen
    for _ in range(60):                       # fino a 30 s
        await asyncio.sleep(0.5)
        if screen.last_page_contact > opened_at:
            break
    await asyncio.sleep(min(delay, 3.0))
    try:
        reopened_at = time.time()
        await webos_remote.open_url(tv_ip, client_key, url)
        log.info("Pagina riaperta nel browser gia' in esecuzione")
        await _focus_tv_page(tv_ip, client_key, reopened_at)
    except Exception as e:
        log.warning(f"Riapertura della pagina non riuscita: {type(e).__name__}")


async def _focus_tv_page(tv_ip, client_key, opened_at):
    """Un browser della TV appena (ri)aperto non manda i tasti del telecomando alla pagina finche'
    non riceve un primo OK: quello che l'utente faceva a mano per lo schermo intero. Lo mandiamo noi,
    appena la pagina si fa sentire (e solo allora, per non premere OK su altro)."""
    screen = tv_screen_module.tv_screen
    for _ in range(40):
        await asyncio.sleep(0.5)
        if screen.last_page_contact > opened_at:
            await asyncio.sleep(2.0)
            try:
                await webos_remote.send_button(tv_ip, client_key, "ENTER")
                log.info("OK inviato alla pagina della TV (schermo intero e tasti attivi)")
            except Exception as e:
                log.warning(f"OK alla pagina della TV non riuscito: {type(e).__name__}")
            return
    log.warning("La pagina della TV non si e' fatta sentire: nessun OK inviato")


def get_tv_mode():
    """'mse' = stabile (video classico, ~1 s di ritardo), 'rtc' = veloce (WebRTC, ~0,1-0,3 s ma piu'
    delicato con il browser di questa TV). Predefinita: stabile."""
    return "rtc" if ui_state.get_pref("tv_mode") == "rtc" else "mse"


def set_tv_mode(mode):
    mode = "rtc" if mode == "rtc" else "mse"
    ui_state.set_pref("tv_mode", mode)
    tv_screen_module.tv_screen.rtc_allowed = (mode == "rtc")
    return mode


def tv_mode_reply():
    mode = get_tv_mode()
    return {"type": "tv_mode_state", "mode": mode,
            "message": "Modalita' veloce (WebRTC)" if mode == "rtc" else "Modalita' stabile (video classico)"}


_tv_keepalive_task = None


async def _tv_keepalive(tv_ip, client_key):
    """La LG si spegne dopo ore senza alcun comando dal telecomando (anche se sta mostrando il secondo
    schermo): un minimo movimento del puntatore ogni 15 minuti vale come attivita'."""
    global _tv_keepalive_task
    try:
        while tv_screen_module.tv_screen.active:
            await asyncio.sleep(900)
            if not tv_screen_module.tv_screen.active:
                break
            try:
                await tv_pointer.move(tv_ip, client_key, 1, 0)
                await tv_pointer.move(tv_ip, client_key, -1, 0)
                log.info("Attivita' inviata alla TV (evita lo spegnimento automatico)")
            except Exception as e:
                log.warning(f"Attivita' alla TV non riuscita: {type(e).__name__}")
    finally:
        _tv_keepalive_task = None


_phone_scan = {"at": 0.0, "found": [], "running": False}


def _scan_phone_shares():
    """Cerca nella rete locale (/24) server FTP del telefono Connexus (banner '220 Connexus Phone FTP')
    sulla porta predefinita: serve quando il telefono ha la condivisione accesa ma non l'ha annunciata."""
    import concurrent.futures
    try:
        base = ".".join(pairing.lan_ip().split(".")[:3])
        port = 2121

        def probe(host):
            try:
                with socket.create_connection((host, port), timeout=0.4) as s:
                    s.settimeout(0.6)
                    if b"Connexus Phone FTP" in s.recv(64):
                        return host
            except OSError:
                pass
            return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=64) as pool:
            hosts = [h for h in pool.map(probe, [f"{base}.{i}" for i in range(1, 255)]) if h]
        _phone_scan["found"] = [{"name": f"Telefono ({h})", "folder": "tutto lo storage", "ip": h,
                                 "ftp_port": 2121} for h in hosts]
    except Exception as e:
        log.warning(f"Ricerca telefoni con FTP: {type(e).__name__}: {e}")
    finally:
        _phone_scan["at"] = time.time()
        _phone_scan["running"] = False


def detected_phone_shares():
    """Ultimo risultato della ricerca (aggiornata in secondo piano ogni 10 s al massimo)."""
    if not _phone_scan["running"] and time.time() - _phone_scan["at"] > 10:
        _phone_scan["running"] = True
        threading.Thread(target=_scan_phone_shares, name="phone-scan", daemon=True).start()
    return list(_phone_scan["found"])


def tv_audio_route_reply():
    state = audio_route_module.route.state()
    message = ("L'audio del PC si sente sulla TV" if state["route"] == audio_route_module.ROUTE_TV
               else "L'audio resta sul PC")
    return {"type": "tv_audio_state", "route": state["route"],
            "pc_muted": state["pc_muted"], "message": message}


def tv_screen_stop():
    tv_screen_module.tv_screen.stop()
    tv_audio_module.tv_audio.stop_all()
    audio_route_module.route.session(False)      # gli altoparlanti del PC tornano a suonare


def tv_screen_url():
    screen = tv_screen_module.tv_screen
    if not screen.active:
        return ""
    return f"http://{pairing.lan_ip()}:{MEDIA_HTTP_PORT}/tvscreen?k={screen.key}"


def tv_screen_status():
    screen = tv_screen_module.tv_screen
    return {"active": screen.active, "viewers": screen.viewers, "geometry": screen.geometry}


def tv_screen_start(profile=None):
    try:
        geometry = tv_screen_module.tv_screen.start(profile)
        try:
            import pyaudiowpatch as _pa  # solo per sapere la frequenza prima di aprire la pagina
            _p = _pa.PyAudio()
            _w = _p.get_host_api_info_by_type(_pa.paWASAPI)
            _spk = _p.get_device_info_by_index(_w["defaultOutputDevice"])
            for _d in _p.get_loopback_device_info_generator():
                if _spk["name"] in _d["name"]:
                    tv_audio_module.tv_audio.rate = int(_d["defaultSampleRate"])
                    break
            _p.terminate()
        except Exception:
            pass
    except Exception as e:
        log.warning(f"Secondo schermo TV non avviato: {e}")
        return {"ok": False, "error": f"Secondo schermo non avviato: {str(e) or type(e).__name__}"}
    tv_screen_module.tv_screen.set_audio_route(audio_route_module.route.route)
    tv_screen_module.tv_screen.rtc_allowed = (get_tv_mode() == "rtc")
    audio_route_module.route.session(True)
    return {"ok": True, "geometry": geometry}


def handle_external_apps(cmd, data):
    """Parsec e ProtonVPN sul PC: stessi comandi per telefono (WebSocket) e dashboard."""
    if cmd == "apps_get":
        return {"type": "apps_config", **external_apps.get_config()}
    if cmd == "apps_set":
        ok, message = external_apps.set_config(
            data.get("parsec_path"), data.get("parsec_peer_id"), data.get("protonvpn_path"))
    elif cmd == "launch_parsec":
        ok, message = external_apps.launch_parsec()
    else:
        ok, message = external_apps.launch_vpn()
    return {"type": "app_ok" if ok else "app_error", "message": message}


def get_mac_address():
    return wol.get_local_mac()


def list_processes():
    """Elenco dei processi in esecuzione, ordinati per uso di memoria (i piu'
    pesanti prima, cosi' l'utente vede subito cosa vale la pena chiudere)."""
    processes = []
    for proc in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            info = proc.info
            memory_mb = (info["memory_info"].rss / (1024 * 1024)) if info["memory_info"] else 0
            processes.append({"pid": info["pid"], "name": info["name"] or "?", "memory_mb": round(memory_mb, 1)})
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    processes.sort(key=lambda p: p["memory_mb"], reverse=True)
    return processes[:100]


def kill_process(pid):
    try:
        pid = int(pid)
        proc = psutil.Process(pid)
        name = proc.name()
        proc.terminate()
        log.info(f"Processo terminato: {name} (pid {pid})")
        return {"type": "kill_result", "pid": pid, "ok": True, "message": f"{name} terminato"}
    except (TypeError, ValueError):
        return {"type": "kill_result", "pid": pid, "ok": False, "message": "PID non valido"}
    except psutil.NoSuchProcess:
        return {"type": "kill_result", "pid": pid, "ok": False, "message": "Processo gia' terminato"}
    except psutil.AccessDenied:
        return {"type": "kill_result", "pid": pid, "ok": False, "message": "Permesso negato (processo di sistema?)"}
    except Exception as e:
        return {"type": "kill_result", "pid": pid, "ok": False, "message": str(e)}


def system_power(action):
    """Spegnimento/riavvio/sospensione del PC, richiesti dal telefono."""
    try:
        if action == "shutdown":
            subprocess.Popen(["shutdown", "/s", "/t", "0"])
            message = "PC in spegnimento"
        elif action == "restart":
            subprocess.Popen(["shutdown", "/r", "/t", "0"])
            message = "PC in riavvio"
        elif action == "sleep":
            subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0", "1", "0"])
            message = "PC in sospensione"
        else:
            return {"type": "power_error", "message": f"Azione sconosciuta: {action}"}
        log.info(f"Comando alimentazione PC: {action}")
        return {"type": "power_ok", "message": message}
    except Exception as e:
        log.warning(f"Comando alimentazione fallito ({action}): {e}")
        return {"type": "power_error", "message": str(e)}


def cast_discover():
    global last_renderers
    last_renderers = dlna_cast.discover_renderers()
    names = [r["name"] for r in last_renderers]
    log.info(f"Renderer trovati: {names}")
    return {"type": "cast_discover_result", "renderers": names}


def cast_play(filename, renderer_index):
    if renderer_index >= len(last_renderers):
        return {"type": "cast_error", "message": "Nessun TV trovata, premi prima CERCA TV"}

    file_path = MEDIA_DIR / filename
    if not file_path.is_file():
        return {"type": "cast_error", "message": f"File non trovato in media/: {filename}"}

    mime = mimetypes.guess_type(str(file_path))[0] or "video/mp4"
    media_url = f"http://{dlna_cast.get_local_ip()}:{MEDIA_HTTP_PORT}/{filename}"
    renderer = last_renderers[renderer_index]
    control_url = renderer["control_url"]

    try:
        dlna_cast.set_av_transport_uri(control_url, media_url, filename, mime)
    except Exception as e:
        log.warning(f"SetAVTransportURI fallito: {e}")
        return {"type": "cast_error", "message": f"Impossibile caricare il file su {renderer['name']}"}

    try:
        dlna_cast.play(control_url)
    except Exception as e:
        # Alcuni TV LG accettano il comando ma non rispondono in tempo: verifichiamo lo stato reale.
        log.info(f"Play senza risposta ({e}), verifico lo stato reale...")

    try:
        state = dlna_cast.get_transport_info(control_url)
    except Exception:
        state = "SCONOSCIUTO"

    if state in ("PLAYING", "PAUSED_PLAYBACK", "TRANSITIONING"):
        log.info(f"Riproduzione di {filename} confermata su {renderer['name']}")
        return {"type": "cast_ok", "message": f"In riproduzione su {renderer['name']}"}
    else:
        log.warning(f"Stato dopo Play: {state}")
        return {"type": "cast_error", "message": f"Comando inviato ma stato TV: {state}"}


def start_pc_share(folder, password, read_only):
    """Il PC diventa server FTP per una cartella scelta, simmetrico a come
    il telefono condivide gia' se stesso: appare nell'elenco condivisioni
    che i telefoni vedono con 'list_shares', stesso protocollo minimale."""
    global pc_ftp_server
    folder_path = Path(folder)
    if not folder_path.is_dir():
        return {"ok": False, "error": f"Cartella non trovata: {folder}"}
    if _private_overlap(folder_path):
        return {"ok": False, "error": "La cartella si sovrappone alla cartella privata"}

    if pc_ftp_server is not None:
        pc_ftp_server.stop()

    server = ftp_server.PcFtpServer(folder_path, password=password, read_only=read_only)
    try:
        server.start()
    except OSError as e:
        pc_ftp_server = None
        return {"ok": False, "error": f"Avvio condivisione fallito: {e}"}
    pc_ftp_server = server

    with shared_devices_lock:
        shared_devices[PC_SHARE_KEY] = {
            "name": platform.node() or "PC",
            "folder": str(folder_path),
            "ip": dlna_cast.get_local_ip(),
            "ftp_port": ftp_server.CONTROL_PORT,
        }
    log.info(f"Condivisione PC avviata: {folder_path} ({'sola lettura' if read_only else 'lettura/scrittura'})")
    return {"ok": True}


def stop_pc_share():
    global pc_ftp_server
    if pc_ftp_server is not None:
        pc_ftp_server.stop()
        pc_ftp_server = None
    with shared_devices_lock:
        shared_devices.pop(PC_SHARE_KEY, None)
    log.info("Condivisione PC fermata")
    return {"ok": True}


def start_tv_share(folder):
    """A differenza di cast_local_file (spinge UN file alla TV, adesso), qui
    il PC diventa un vero server DLNA: la TV sfoglia la cartella da sola
    con la sua app Smart Share, come farebbe con un NAS."""
    global dlna_media_server
    folder_path = Path(folder)
    if not folder_path.is_dir():
        return {"ok": False, "error": f"Cartella non trovata: {folder}"}
    if _private_overlap(folder_path):
        return {"ok": False, "error": "La cartella si sovrappone alla cartella privata"}

    if dlna_media_server is not None:
        dlna_media_server.stop()

    server = dlna_server.DlnaMediaServer(folder_path)
    try:
        server.start()
    except OSError as e:
        dlna_media_server = None
        return {"ok": False, "error": f"Avvio condivisione DLNA fallito: {e}"}
    dlna_media_server = server
    log.info(f"Condivisione DLNA con la TV avviata: {folder_path}")
    return {"ok": True}


def stop_tv_share():
    global dlna_media_server
    if dlna_media_server is not None:
        dlna_media_server.stop()
        dlna_media_server = None
    log.info("Condivisione DLNA con la TV fermata")
    return {"ok": True}


def cast_local_file(local_path, renderer_index):
    """Come cast_play, ma per un file qualunque scelto dal browser locale di
    'Trasferimento File' invece che uno gia' presente in media/: si appoggia
    all'endpoint /fs/download (stesso usato da 'Gestione file' sul telefono)
    per servirlo al volo, senza doverlo prima copiare in media/."""
    if renderer_index >= len(last_renderers):
        return {"type": "cast_error", "message": "Nessun TV trovata, premi prima CERCA TV"}

    file_path = Path(local_path)
    if not file_path.is_file():
        return {"type": "cast_error", "message": f"File non trovato: {local_path}"}

    mime = mimetypes.guess_type(str(file_path))[0] or "video/mp4"
    media_url = (
        f"http://{dlna_cast.get_local_ip()}:{MEDIA_HTTP_PORT}/fs/download"
        f"?token={auth.TOKEN}&path={quote(str(file_path))}"
    )
    renderer = last_renderers[renderer_index]
    control_url = renderer["control_url"]

    try:
        dlna_cast.set_av_transport_uri(control_url, media_url, file_path.name, mime)
    except Exception as e:
        log.warning(f"SetAVTransportURI fallito: {e}")
        return {"type": "cast_error", "message": f"Impossibile caricare il file su {renderer['name']}"}

    try:
        dlna_cast.play(control_url)
    except Exception as e:
        log.info(f"Play senza risposta ({e}), verifico lo stato reale...")

    try:
        state = dlna_cast.get_transport_info(control_url)
    except Exception:
        state = "SCONOSCIUTO"

    if state in ("PLAYING", "PAUSED_PLAYBACK", "TRANSITIONING"):
        log.info(f"Riproduzione di {file_path.name} confermata su {renderer['name']}")
        return {"type": "cast_ok", "message": f"In riproduzione su {renderer['name']}"}
    else:
        log.warning(f"Stato dopo Play: {state}")
        return {"type": "cast_error", "message": f"Comando inviato ma stato TV: {state}"}


def cast_transport(action, renderer_index):
    if renderer_index >= len(last_renderers):
        return {"type": "cast_error", "message": "Nessun TV trovata, premi prima CERCA TV"}
    renderer = last_renderers[renderer_index]
    try:
        (dlna_cast.pause if action == "pause" else dlna_cast.stop)(renderer["control_url"])
    except Exception as e:
        log.warning(f"{action} DLNA fallito: {e}")
        return {"type": "cast_error", "message": f"Comando non riuscito su {renderer['name']}"}
    return {"type": "cast_ok", "message": f"{'In pausa' if action == 'pause' else 'Fermato'} su {renderer['name']}"}


def _token_from_path(path):
    return parse_qs(urlparse(path).query).get("token", [None])[0]


class HubHttpHandler(SimpleHTTPRequestHandler):
    """Serve i file media (casting DLNA) e lo stream MJPEG per la TV."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(MEDIA_DIR), **kwargs)

    def log_message(self, format, *args):
        pass  # evita di inondare la console con una riga per fotogramma

    def do_GET(self):
        if self.path.startswith("/fs/download"):
            self._serve_download()
            return
        if self.path.startswith(("/tvscreen", "/tvaudio", "/tvframe", "/tvvideo", "/tvlog", "/tvstate", "/tvkey", "/tvreopen")):
            self._serve_tv_screen()
            return
        super().do_GET()

    def do_POST(self):
        """Segnalazione WebRTC: la pagina della TV manda l'offerta SDP, riceve la risposta."""
        parsed = urlparse(self.path)
        screen = tv_screen_module.tv_screen
        key = parse_qs(parsed.query).get("k", [None])[0]
        if parsed.path != "/tvrtc" or not screen.check_key(key):
            self.send_error(403, "Non consentito")
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length <= 0 or length > 256 * 1024:
                raise ValueError("richiesta non valida")
            offer = json.loads(self.rfile.read(length).decode("utf-8"))
            answer = screen.rtc_offer(offer["sdp"], offer.get("type", "offer"))
        except Exception as e:
            log.warning(f"WebRTC: segnalazione non riuscita: {type(e).__name__}: {e}")
            self.send_error(503, "WebRTC non disponibile")
            return
        body = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_tv_video(self):
        """Flusso MP4 frammentato H.264 per Media Source: segmento iniziale, poi
        i frammenti man mano che nascono (partendo dal successivo al collegamento)."""
        screen = tv_screen_module.tv_screen
        init = screen.wait_video_init(timeout=10)
        if init is None:
            self.send_error(503, "Video non disponibile")
            return
        q = screen.video_subscribe()
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 262144)
        except OSError:
            pass
        try:
            self.wfile.write(init)
            self.wfile.flush()
            while screen.active:
                try:
                    fragment = q.get(timeout=2.0)
                except Exception:
                    continue
                self.wfile.write(fragment)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            screen.video_unsubscribe(q)

    def _serve_tv_audio(self):
        """Audio di sistema del PC come PCM 16 bit stereo, per la pagina della TV."""
        audio = tv_audio_module.tv_audio
        try:
            q, rate = audio.subscribe()
        except Exception as e:
            log.warning(f"Audio verso la TV non disponibile: {e}")
            self.send_error(503, "Audio non disponibile")
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Sample-Rate", str(rate))
        self.end_headers()
        try:
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
        except OSError:
            pass
        silence = audio.silence()
        try:
            while tv_screen_module.tv_screen.active:
                try:
                    chunk = q.get(timeout=1.0)
                except Exception:
                    chunk = silence
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            audio.unsubscribe(q)

    def _serve_tv_screen(self):
        """Pagina e flusso MJPEG del secondo schermo, per il browser della TV."""
        parsed = urlparse(self.path)
        key = parse_qs(parsed.query).get("k", [None])[0]
        screen = tv_screen_module.tv_screen
        if not screen.check_key(key):
            self.send_error(403, "Secondo schermo non attivo o chiave non valida")
            return
        if parsed.path == "/tvlog":
            text = (parse_qs(parsed.query).get("m", [""])[0] or "")[:200]
            screen.last_page_contact = time.time()
            log.info(f"Pagina TV {self.client_address[0]}: {text}")
            self.send_response(204)
            self.end_headers()
            return
        if parsed.path == "/tvreopen":
            tv_reopen_request()
            self.send_response(204)
            self.end_headers()
            return
        if parsed.path == "/tvkey":
            # PLAY/PAUSE del telecomando mentre si guarda il secondo schermo: tasto multimediale
            # sul PC (mette in pausa / fa ripartire il video che sta girando li')
            global _last_media_key, _last_seek_key
            code = parse_qs(parsed.query).get("c", [""])[0]
            now = time.time()
            if code in ("19", "415", "179", "405") and now - _last_media_key > 0.4:
                _last_media_key = now
                keyboard.press(Key.media_play_pause)
                keyboard.release(Key.media_play_pause)
                log.info(f"Tasto del telecomando {code}: play/pausa sul PC")
            if code == "406" and now - _last_seek_key > 0.5:
                _last_seek_key = now
                keyboard.press("f")
                keyboard.release("f")
                log.info("Tasto del telecomando 406: schermo intero sul PC (alterna)")
            if code in ("403", "404") and now - _last_seek_key > 0.15:
                _last_seek_key = now
                arrow = Key.left if code == "403" else Key.right
                keyboard.press(arrow)
                keyboard.release(arrow)
                log.info(f"Tasto del telecomando {code}: {'indietro' if code == '403' else 'avanti'} sul PC")
            self.send_response(204)
            self.end_headers()
            return
        if parsed.path == "/tvstate":
            body = json.dumps({"route": audio_route_module.route.route,
                               "rtc": screen.rtc_enabled}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/tvvideo.info":
            init = screen.wait_video_init(timeout=10)
            if init is None:
                self.send_error(503, "Video non disponibile")
                return
            body = json.dumps({"codec": screen.codec, "audio": "mp4a" in (screen.codec or ""),
                               "route": audio_route_module.route.route}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/tvvideo.mp4":
            self._serve_tv_video()
            return
        if parsed.path == "/tvframe.jpg":
            query_args = parse_qs(parsed.query)
            direct = "d" in query_args          # <img> diretta: il numero lo ricorda il server
            client = self.client_address[0]
            after = query_args.get("s", ["-1"])[0]
            try:
                after = int(after)
            except ValueError:
                after = -1
            if direct:
                after = screen.last_served.get(client, -1)
            seq, jpeg = screen.next_frame(after)
            if direct:
                if jpeg is None:
                    seq, jpeg = screen.next_frame(-1)     # niente di nuovo: rimanda l'ultimo
                if jpeg is not None:
                    screen.last_served[client] = seq
            if jpeg is None:
                self.send_response(204)
                self.send_header("X-Seq", str(seq))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            screen.note_request(self.client_address[0], len(jpeg))
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(jpeg)))
            self.send_header("X-Seq", str(seq))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(jpeg)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return
        if parsed.path == "/tvaudio.pcm":
            self._serve_tv_audio()
            return
        if parsed.path == "/tvscreen":
            # frequenza dell'audio nota prima di aprire la pagina (la cattura parte al primo ascoltatore)
            rate = tv_audio_module.tv_audio.rate or 48000
            body = (tv_screen_module.VIEWER_PAGE.replace("__KEY__", key)
                    .replace("__RATE__", str(rate))
                    .replace("__RTC__", "1" if screen.rtc_enabled else "0")).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path != "/tvscreen.mjpg":
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=connexusframe")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            # buffer di invio piccolo: se la TV e' lenta a decodificare, Windows non
            # deve accumulare decine di fotogrammi (sarebbe ritardo che cresce)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 131072)
        except OSError:
            pass
        try:
            for jpeg in screen.frames():
                self.wfile.write(
                    b"--connexusframe\r\nContent-Type: image/jpeg\r\nContent-Length: "
                    + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n"
                )
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass  # la TV ha chiuso la pagina

    def do_PUT(self):
        if self.path.startswith("/cast-upload/"):
            self._receive_cast_upload()
            return
        self.send_error(405, "Metodo non supportato")

    def _receive_cast_upload(self):
        """Riceve un file scelto dalla galleria del telefono e lo salva in
        media/, cosi' 'Smart Share' puo' castarlo senza che debba gia'
        trovarsi sul PC in anticipo. Solo il nome del file (niente
        sottocartelle) per evitare di scrivere fuori da media/."""
        query = parse_qs(urlparse(self.path).query)
        token = query.get("token", [None])[0]
        if not auth.is_valid(token):
            self.send_error(401, "Token mancante o non valido")
            return

        filename = Path(urlparse(self.path).path[len("/cast-upload/"):]).name
        if not filename:
            self.send_error(400, "Nome file mancante")
            return

        length = int(self.headers.get("Content-Length", 0))
        dest = MEDIA_DIR / filename
        try:
            with open(dest, "wb") as f:
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(1024 * 256, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
        except OSError as e:
            self.send_error(500, str(e))
            return

        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()
        log.info(f"Smart share: caricato {filename} ({length} byte) in media/")

    def _serve_download(self):
        query = parse_qs(urlparse(self.path).query)
        token = query.get("token", [None])[0]
        if not auth.is_valid(token):
            self.send_error(401, "Token mancante o non valido")
            return

        raw_path = query.get("path", [None])[0]
        if not raw_path:
            self.send_error(400, "Parametro 'path' mancante")
            return

        try:
            file_path = file_browser.resolve_file_for_download(raw_path)
        except file_browser.FileBrowserError as e:
            self.send_error(404, str(e))
            return

        mime = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
        try:
            size = file_path.stat().st_size
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(size))
            self.send_header(
                "Content-Disposition", f'attachment; filename="{file_path.name}"'
            )
            self.end_headers()
            with open(file_path, "rb") as f:
                while chunk := f.read(1024 * 256):
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass  # il telefono ha interrotto il download


def start_media_http_server():
    httpd = ThreadingHTTPServer((HOST, MEDIA_HTTP_PORT), HubHttpHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    log.info(f"Server HTTP in ascolto su {HOST}:{MEDIA_HTTP_PORT} (media: {MEDIA_DIR})")


async def _authenticate(websocket, peer, timeout=10):
    """Il primo messaggio deve essere {"type":"auth","token":...}. Ritorna True se valido."""
    try:
        raw = await asyncio.wait_for(websocket.recv(), timeout=timeout)
    except (asyncio.TimeoutError, websockets.ConnectionClosed):
        return False
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = {}
    if data.get("type") == "auth" and auth.is_valid(data.get("token")):
        await websocket.send(json.dumps({"type": "auth_ok", "remote_ip": pairing.remote_ip()}))
        return True
    log.warning(f"Autenticazione fallita da {peer}")
    await websocket.send(json.dumps({"type": "auth_error", "message": "Token non valido"}))
    return False


async def _run_async_command(websocket, peer, data):
    try:
        response = await handle_async_command(data)
    except Exception as e:
        log.warning(f"Comando fallito ({_redact_for_log(data)}): {e}")
        response = {"type": "tv_error", "message": "Errore interno nell'esecuzione del comando"}
    log.info(f"Comando da {peer}: {_redact_for_log(data)}")
    if response is not None:
        try:
            await websocket.send(json.dumps(response))
        except websockets.ConnectionClosed:
            pass


_async_tasks = set()


def _spawn_async_command(websocket, peer, data):
    task = asyncio.create_task(_run_async_command(websocket, peer, data))
    _async_tasks.add(task)
    task.add_done_callback(_async_tasks.discard)


async def handler(websocket):
    peer = websocket.remote_address
    if not await _authenticate(websocket, peer):
        await websocket.close(code=4001, reason="Autenticazione richiesta")
        return

    log.info(f"Connesso: {peer}")
    connected_clients.add(id(websocket))
    try:
        async for message in websocket:
            try:
                data = json.loads(message)
            except json.JSONDecodeError:
                log.info(f"Messaggio non JSON da {peer}: {message}")
                continue
            if data.get("type") in ASYNC_COMMANDS:
                # i comandi verso la TV possono impiegare secondi (TV spenta):
                # non devono bloccare gli altri comandi della stessa connessione
                _spawn_async_command(websocket, peer, data)
                continue
            try:
                response = await asyncio.to_thread(handle_command, data, id(websocket), peer[0])
            except Exception as e:
                log.warning(f"Comando fallito ({_redact_for_log(data)}): {e}")
                response = {"type": "cast_error", "message": "Errore interno nell'esecuzione del comando"}
            log.info(f"Comando da {peer}: {_redact_for_log(data)}")
            if response is not None:
                await websocket.send(json.dumps(response))
    except websockets.ConnectionClosed:
        pass
    finally:
        connected_clients.discard(id(websocket))
        with shared_devices_lock:
            shared_devices.pop(id(websocket), None)
        log.info(f"Disconnesso: {peer}")


async def screen_handler(websocket):
    """Canale dedicato allo schermo esteso del telefono: video in uscita, tocco in entrata.

    Il monitor virtuale vive finche' c'e' almeno uno spettatore (telefono o TV):
    quando l'ultimo si disconnette viene rimosso automaticamente.
    """
    peer = websocket.remote_address
    token = _token_from_path(websocket.request.path)
    if not auth.is_valid(token):
        log.warning(f"Autenticazione schermo esteso fallita da {peer}")
        await websocket.close(code=4001, reason="Autenticazione richiesta")
        return
    if remote_screen_blocked:
        log.info(f"Schermo esteso rifiutato (accesso bloccato dalle impostazioni) da {peer}")
        await websocket.close(code=4003, reason="Accesso bloccato dal PC")
        return

    log.info(f"Schermo esteso richiesto da {peer}")
    screen_share_sockets.add(websocket)

    loop = asyncio.get_running_loop()
    frames = asyncio.Queue(maxsize=2)

    def enqueue(data):
        # Se il telefono non sta al passo scartiamo il fotogramma vecchio:
        # meglio perdere frame che accumulare ritardo.
        if frames.full():
            try:
                frames.get_nowait()
            except asyncio.QueueEmpty:
                pass
        frames.put_nowait(data)

    def on_frame(data):
        loop.call_soon_threadsafe(enqueue, data)

    try:
        geo = await asyncio.to_thread(screen_stream.hub.subscribe, on_frame)
    except Exception as e:
        log.warning(f"Avvio schermo esteso fallito: {e}")
        await websocket.send(json.dumps({"type": "screen_error", "message": str(e)}))
        return

    await websocket.send(json.dumps({
        "type": "screen_ready",
        "width": geo["width"],
        "height": geo["height"],
    }))

    async def send_frames():
        while True:
            data = await frames.get()
            await websocket.send(data)

    async def receive_touch():
        async for message in websocket:
            try:
                data = json.loads(message)
            except (json.JSONDecodeError, TypeError):
                continue
            if data.get("type") == "touch":
                await asyncio.to_thread(screen_stream.hub.handle_touch, data)
            elif data.get("type") == "uac_accept":
                try:
                    await asyncio.to_thread(service_client.send_command, data)
                except service_client.ServiceUnavailable as e:
                    log.warning(f"Comando UAC fallito: {e}")

    sender = asyncio.create_task(send_frames())
    receiver = asyncio.create_task(receive_touch())
    try:
        _done, pending = await asyncio.wait(
            [sender, receiver], return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
    except websockets.ConnectionClosed:
        pass
    finally:
        sender.cancel()
        receiver.cancel()
        screen_share_sockets.discard(websocket)
        await asyncio.to_thread(screen_stream.hub.unsubscribe, on_frame)
        log.info(f"Schermo esteso chiuso da {peer}")


class ProjectorViewer:
    """Mostra in una finestra nativa i fotogrammi JPEG mandati dal telefono
    (Projector: l'opposto di "Schermo PC", qui e' il telefono a trasmettere).

    Tutte le chiamate a cv2 (imshow/waitKey/destroyWindow) girano sempre sullo
    stesso thread dedicato: e' l'uso corretto di OpenCV HighGUI, che non e'
    pensato per essere pilotato da thread diversi in momenti diversi.
    """

    WINDOW_NAME = "Specchio telefono"

    def __init__(self):
        self._frames = queue.Queue(maxsize=2)
        self._thread = None
        self._running = False

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def push_frame(self, jpeg_bytes):
        if self._frames.full():
            try:
                self._frames.get_nowait()
            except queue.Empty:
                pass
        self._frames.put_nowait(jpeg_bytes)

    def stop(self):
        self._running = False

    @property
    def is_active(self):
        return self._thread is not None and self._thread.is_alive()

    def _loop(self):
        shown = False
        try:
            while self._running:
                try:
                    jpeg = self._frames.get(timeout=0.5)
                except queue.Empty:
                    continue
                frame = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
                if frame is not None:
                    cv2.imshow(self.WINDOW_NAME, frame)
                    shown = True
                if cv2.waitKey(1) & 0xFF == 27:  # ESC chiude in anticipo
                    break
        finally:
            if shown:
                try:
                    cv2.destroyWindow(self.WINDOW_NAME)
                except cv2.error:
                    pass


projector_viewer = ProjectorViewer()


async def projector_handler(websocket):
    """Canale dedicato al Projector: il telefono manda qui i fotogrammi
    JPEG del proprio schermo, il PC li mostra in una finestra."""
    peer = websocket.remote_address
    token = _token_from_path(websocket.request.path)
    if not auth.is_valid(token):
        log.warning(f"Autenticazione projector fallita da {peer}")
        await websocket.close(code=4001, reason="Autenticazione richiesta")
        return
    if remote_screen_blocked:
        log.info(f"Projector rifiutato (accesso bloccato dalle impostazioni) da {peer}")
        await websocket.close(code=4003, reason="Accesso bloccato dal PC")
        return

    log.info(f"Projector connesso da {peer}")
    projector_sockets.add(websocket)
    projector_viewer.start()
    try:
        async for message in websocket:
            if isinstance(message, (bytes, bytearray)):
                projector_viewer.push_frame(message)
    except websockets.ConnectionClosed:
        pass
    finally:
        projector_sockets.discard(websocket)
        projector_viewer.stop()
        log.info(f"Projector disconnesso da {peer}")


class VirtualCamOutput:
    """Inoltra i fotogrammi JPEG mandati dal telefono verso una webcam
    virtuale di sistema (driver "OBS Virtual Camera"), cosi' qualunque altro
    programma (Zoom, Teams, Discord, browser...) puo' selezionare il telefono
    come webcam. Gira su un thread dedicato: pyvirtualcam.Camera tiene aperto
    un device di sistema e va ricreato se cambiano le dimensioni del frame."""

    FPS = 25

    def __init__(self):
        self._frames = queue.Queue(maxsize=2)
        self._thread = None
        self._running = False
        self._error = None

    def start(self):
        self._error = None
        if self._thread is not None and self._thread.is_alive():
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def push_frame(self, jpeg_bytes):
        if self._frames.full():
            try:
                self._frames.get_nowait()
            except queue.Empty:
                pass
        self._frames.put_nowait(jpeg_bytes)

    def stop(self):
        self._running = False

    @property
    def error(self):
        return self._error

    @property
    def is_active(self):
        return self._thread is not None and self._thread.is_alive()

    def _loop(self):
        cam = None
        cam_size = None
        try:
            while self._running:
                try:
                    jpeg = self._frames.get(timeout=0.5)
                except queue.Empty:
                    continue
                frame_bgr = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
                if frame_bgr is None:
                    continue
                height, width = frame_bgr.shape[:2]
                if cam is None or cam_size != (width, height):
                    if cam is not None:
                        cam.close()
                    try:
                        cam = pyvirtualcam.Camera(width=width, height=height, fps=self.FPS, backend="obs")
                    except Exception as e:
                        self._error = str(e)
                        log.warning(f"Virtual camera non disponibile: {e}")
                        break
                    cam_size = (width, height)
                    log.info(f"Virtual camera attiva: {width}x{height}")
                frame_rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
                cam.send(frame_rgb)
        finally:
            if cam is not None:
                cam.close()


virtualcam_output = VirtualCamOutput()


async def virtualcam_handler(websocket):
    """Canale dedicato alla Virtual Camera: il telefono manda qui i fotogrammi
    JPEG della propria fotocamera, il PC li inoltra alla webcam virtuale."""
    peer = websocket.remote_address
    token = _token_from_path(websocket.request.path)
    if not auth.is_valid(token):
        log.warning(f"Autenticazione virtual camera fallita da {peer}")
        await websocket.close(code=4001, reason="Autenticazione richiesta")
        return
    if remote_webcam_blocked:
        log.info(f"Virtual camera rifiutata (accesso bloccato dalle impostazioni) da {peer}")
        await websocket.close(code=4003, reason="Accesso bloccato dal PC")
        return

    log.info(f"Virtual camera connessa da {peer}")
    virtualcam_sockets.add(websocket)
    virtualcam_output.start()
    try:
        async for message in websocket:
            if isinstance(message, (bytes, bytearray)):
                virtualcam_output.push_frame(message)
            else:
                try:
                    data = json.loads(message)
                except (json.JSONDecodeError, TypeError):
                    continue
                if data.get("type") == "status_request":
                    await websocket.send(json.dumps({
                        "type": "status",
                        "error": virtualcam_output.error,
                    }))
    except websockets.ConnectionClosed:
        pass
    finally:
        virtualcam_sockets.discard(websocket)
        virtualcam_output.stop()
        log.info(f"Virtual camera disconnessa da {peer}")


class UvcCameraStreamer:
    """Cattura una webcam USB gia' collegata al PC (Camera UVC: il contrario
    della Virtual Camera, qui e' il PC a trasmettere una webcam fisica al
    telefono). Gira su un thread dedicato: cv2.VideoCapture non e' pensato
    per essere aperto/letto da thread diversi in momenti diversi."""

    MAX_WIDTH = 960
    JPEG_QUALITY = 70

    CONTROLS = {
        "brightness": cv2.CAP_PROP_BRIGHTNESS,
        "contrast": cv2.CAP_PROP_CONTRAST,
        "zoom": cv2.CAP_PROP_ZOOM,
    }

    def __init__(self):
        self._cap = None
        self._thread = None
        self._running = False
        self._frames = queue.Queue(maxsize=2)

    def list_devices(self, max_index=5):
        devices = []
        for i in range(max_index):
            cap = cv2.VideoCapture(i, cv2.CAP_DSHOW)
            try:
                if cap.isOpened():
                    ok, _ = cap.read()
                    if ok:
                        devices.append(i)
            finally:
                cap.release()
        return devices

    def start(self, device):
        self.stop()
        self._running = True
        self._thread = threading.Thread(target=self._loop, args=(device,), daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=1)
        self._thread = None
        self._cap = None

    def set_control(self, name, value):
        prop = self.CONTROLS.get(name)
        if prop is None or self._cap is None:
            return
        try:
            self._cap.set(prop, float(value))
        except (TypeError, ValueError):
            pass

    def get_frame(self, timeout=0.5):
        try:
            return self._frames.get(timeout=timeout)
        except queue.Empty:
            return None

    def _loop(self, device):
        cap = cv2.VideoCapture(device, cv2.CAP_DSHOW)
        self._cap = cap
        try:
            if not cap.isOpened():
                return
            while self._running:
                ok, frame = cap.read()
                if not ok:
                    time.sleep(0.05)
                    continue
                height, width = frame.shape[:2]
                if width > self.MAX_WIDTH:
                    scale = self.MAX_WIDTH / width
                    frame = cv2.resize(frame, (self.MAX_WIDTH, int(height * scale)))
                ok2, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, self.JPEG_QUALITY])
                if not ok2:
                    continue
                data = buf.tobytes()
                if self._frames.full():
                    try:
                        self._frames.get_nowait()
                    except queue.Empty:
                        pass
                self._frames.put_nowait(data)
        finally:
            cap.release()
            self._cap = None


async def uvccam_handler(websocket):
    """Canale dedicato alla Camera UVC: il PC manda al telefono i fotogrammi
    di una webcam fisica gia' collegata, il telefono puo' sceglierla e
    regolarne luminosita'/contrasto/zoom (se supportati dal driver)."""
    peer = websocket.remote_address
    token = _token_from_path(websocket.request.path)
    if not auth.is_valid(token):
        log.warning(f"Autenticazione camera UVC fallita da {peer}")
        await websocket.close(code=4001, reason="Autenticazione richiesta")
        return
    if remote_webcam_blocked:
        log.info(f"Camera UVC rifiutata (accesso bloccato dalle impostazioni) da {peer}")
        await websocket.close(code=4003, reason="Accesso bloccato dal PC")
        return

    log.info(f"Camera UVC connessa da {peer}")
    uvccam_sockets.add(websocket)
    streamer = UvcCameraStreamer()
    global active_uvccam_streamer
    active_uvccam_streamer = streamer

    async def send_frames():
        while True:
            data = await asyncio.to_thread(streamer.get_frame, 0.5)
            if data is not None:
                await websocket.send(data)

    async def receive_commands():
        async for message in websocket:
            if isinstance(message, (bytes, bytearray)):
                continue
            try:
                data = json.loads(message)
            except (json.JSONDecodeError, TypeError):
                continue
            cmd = data.get("type")
            if cmd == "list_devices":
                devices = await asyncio.to_thread(streamer.list_devices)
                await websocket.send(json.dumps({"type": "device_list", "devices": devices}))
            elif cmd == "start":
                device = data.get("device", 0)
                await asyncio.to_thread(streamer.start, device)
                uvccam_status["active"] = True
                uvccam_status["device"] = device
            elif cmd == "stop":
                await asyncio.to_thread(streamer.stop)
                uvccam_status["active"] = False
                uvccam_status["device"] = None
            elif cmd == "set_control":
                await asyncio.to_thread(streamer.set_control, data.get("name"), data.get("value"))

    sender = asyncio.create_task(send_frames())
    receiver = asyncio.create_task(receive_commands())
    try:
        _done, pending = await asyncio.wait(
            [sender, receiver], return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
    except websockets.ConnectionClosed:
        pass
    finally:
        sender.cancel()
        receiver.cancel()
        uvccam_sockets.discard(websocket)
        await asyncio.to_thread(streamer.stop)
        uvccam_status["active"] = False
        uvccam_status["device"] = None
        if active_uvccam_streamer is streamer:
            active_uvccam_streamer = None
        log.info(f"Camera UVC disconnessa da {peer}")


def set_remote_screen_blocked(enabled):
    """Attivato dalle Impostazioni: nega nuove connessioni a 'Schermo PC' e
    'Projector' e, nello stesso momento, interrompe quelle gia' in corso
    (altrimenti resterebbero collegate finche' non si disconnettono da sole)."""
    global remote_screen_blocked
    remote_screen_blocked = bool(enabled)
    if remote_screen_blocked and _main_loop is not None:
        for ws in list(screen_share_sockets) + list(projector_sockets):
            asyncio.run_coroutine_threadsafe(
                ws.close(code=4003, reason="Accesso bloccato dal PC"), _main_loop
            )
        projector_viewer.stop()
    log.info(f"Accesso remoto schermo {'bloccato' if remote_screen_blocked else 'sbloccato'} dalle impostazioni")
    return remote_screen_blocked


def set_remote_webcam_blocked(enabled):
    """Stesso principio di set_remote_screen_blocked(), per Virtual Camera e Camera UVC."""
    global remote_webcam_blocked
    remote_webcam_blocked = bool(enabled)
    if remote_webcam_blocked and _main_loop is not None:
        for ws in list(virtualcam_sockets) + list(uvccam_sockets):
            asyncio.run_coroutine_threadsafe(
                ws.close(code=4003, reason="Accesso bloccato dal PC"), _main_loop
            )
        virtualcam_output.stop()
        if active_uvccam_streamer is not None:
            active_uvccam_streamer.stop()
    log.info(f"Accesso remoto webcam {'bloccato' if remote_webcam_blocked else 'sbloccato'} dalle impostazioni")
    return remote_webcam_blocked


def collect_dashboard_status():
    """Chiamato dal thread del server HTTP della dashboard (sincrono, non
    asyncio): raccoglie lo stato corrente di tutti i moduli in un dict
    semplice da serializzare in JSON."""
    with shared_devices_lock:
        shares = list(shared_devices.values())
    # telefoni con la condivisione FTP accesa che non l'hanno (ri)annunciata al PC: li trova il PC stesso
    known = {(d.get("ip"), d.get("ftp_port")) for d in shares}
    for found in detected_phone_shares():
        if (found["ip"], found["ftp_port"]) not in known:
            shares.append(found)
    apps = external_apps.get_config()
    return {
        "hostname": platform.node() or "PC",
        "uptime_seconds": time.time() - SERVER_START_TIME,
        "connected_clients": len(connected_clients),
        "screen_viewers": screen_stream.hub.viewers,
        "projector_active": projector_viewer.is_active,
        "remote_screen_blocked": remote_screen_blocked,
        "remote_webcam_blocked": remote_webcam_blocked,
        "parsec_found": apps["parsec"]["found"],
        "parsec_peer_set": bool(apps["parsec"]["peer_id"]),
        "vpn_found": apps["protonvpn"]["found"],
        "tv_paired": bool(_load_webos_config().get("client_key")),
        "tv_ip": _load_webos_config().get("tv_ip", ""),
        "tv_name": _load_webos_config().get("tv_name", ""),
        "pc_share_active": pc_ftp_server is not None and pc_ftp_server.is_active,
        "pc_share_folder": str(pc_ftp_server.root) if pc_ftp_server is not None else None,
        "tv_share_active": dlna_media_server is not None and dlna_media_server.is_active,
        "tv_share_folder": str(dlna_media_server.root) if dlna_media_server is not None else None,
        "virtualcam_active": virtualcam_output.is_active,
        "virtualcam_error": virtualcam_output.error,
        "uvccam_active": uvccam_status["active"],
        "uvccam_device": uvccam_status["device"],
        "shares": shares,
        "service_installed": service_client.is_installed(),
        "account_paired": firebase_relay.is_enabled(),
        "own_device_id": firebase_relay.own_device_id(),
        "mouse_mode": mouse_guard.guard.mode,
        "tvscreen_active": tv_screen_module.tv_screen.active,
        "tvscreen_viewers": tv_screen_module.tv_screen.viewers,
        "tvscreen_profile": tv_screen_module.tv_screen.profile,
        "tvaudio_listeners": tv_audio_module.tv_audio.listeners,
        "tv_audio_route": audio_route_module.route.route,
        "tv_mode": get_tv_mode(),
        "tv_audio_pc_muted": audio_route_module.route.pc_muted_by_us,
        "app_version": updater.APP_VERSION,
        "update_progress": updater.get_progress(),
    }


def handle_dashboard_action(action, payload):
    """Comandi che i pulsanti della dashboard PC possono eseguire. Gira sul
    thread del server HTTP della dashboard (sincrono): tutte le chiamate qui
    dentro sono gia' pensate per essere sicure da un thread qualsiasi (nessun
    oggetto asyncio coinvolto)."""
    if action == "stop_projector":
        projector_viewer.stop()
        return {"ok": True}
    if action.startswith("private_") and private_folder_server is None:
        return {"ok": False, "error": "Cartella privata non disponibile: guarda connexus.log"}
    if action == "private_status":
        return private_folder_server.status()
    if action == "private_set_folder":
        folder = payload.get("folder", "")
        if not Path(folder).is_dir(): return {"ok": False, "error": "La cartella scelta non esiste"}
        if private_folder_server:
            for label, share in (("TV", dlna_media_server), ("FTP del PC", pc_ftp_server)):
                if share is not None and share.is_active and _paths_overlap(folder, share.root):
                    return {"ok": False, "error": f"La cartella si sovrappone alla condivisione {label} attiva"}
        try:
            private_folder_server.set_folder(folder)
            return {"ok": True}
        except ValueError as e: return {"ok": False, "error": str(e)}
    if action == "private_clear_folder":
        private_folder_server.clear_folder()
        return {"ok": True}
    if action == "private_unpair":
        private_folder_server.unpair()
        return {"ok": True}
    if action == "private_pair_qr":
        try: return {"ok": True, "svg": private_folder_server.open_pairing(), "seconds": 120}
        except Exception as e: return {"ok": False, "error": f"Codice QR non disponibile: {e}"}
    if action == "set_remote_screen_blocked":
        return {"ok": True, "blocked": set_remote_screen_blocked(payload.get("enabled"))}
    if action == "set_remote_webcam_blocked":
        return {"ok": True, "blocked": set_remote_webcam_blocked(payload.get("enabled"))}
    if action == "stop_virtualcam":
        virtualcam_output.stop()
        return {"ok": True}
    if action == "stop_uvccam":
        if active_uvccam_streamer is not None:
            active_uvccam_streamer.stop()
        uvccam_status["active"] = False
        uvccam_status["device"] = None
        return {"ok": True}
    if action == "list_devices":
        return {"devices": firebase_relay.list_devices()}
    if action == "device_command":
        firebase_relay.send_command(payload.get("device_id"), payload.get("command"))
        return {"ok": True}
    if action == "rename_device":
        firebase_relay.rename_device(payload.get("device_id"), payload.get("name"))
        return {"ok": True}
    if action == "remove_device":
        firebase_relay.remove_device(payload.get("device_id"))
        return {"ok": True}
    if action == "check_update":
        return updater.check_latest() or {"update_available": False}
    if action == "start_update":
        # i file vanno rilasciati prima che il .bat esterno possa sovrascriverli:
        # l'uscita e' ritardata di un secondo per lasciare partire l'ultima risposta
        ok, error = updater.start_update_async(
            payload.get("zip_url"),
            on_restart=lambda: threading.Timer(1.0, lambda: os._exit(0)).start(),
        )
        return {"ok": True} if ok else {"ok": False, "error": error}
    if action in (
        "tv_pair", "tv_command", "tv_dpad", "tv_button",
        "tv_list_apps", "tv_launch_app", "tv_list_inputs", "tv_switch_input",
        "tv_discover", "tv_set", "tvscreen_open", "tv_pointer",
    ):
        # handle_async_command() gira sul loop asyncio principale (chiamate
        # di rete verso la TV): questa azione arriva pero' dal thread
        # sincrono del server della dashboard, quindi va schedulata li' e
        # aspettata, stesso schema gia' usato per i blocchi accesso remoto.
        data = dict(payload)
        data["type"] = action
        future = asyncio.run_coroutine_threadsafe(handle_async_command(data), _main_loop)
        return future.result(timeout=15)
    if action == "cast_discover":
        return cast_discover()
    if action == "cast_play":
        return cast_play(payload.get("file", ""), payload.get("renderer_index", 0))
    if action == "cast_local_file":
        return cast_local_file(payload.get("local_path", ""), payload.get("renderer_index", 0))
    if action == "cast_pause":
        return cast_transport("pause", payload.get("renderer_index", 0))
    if action == "cast_stop":
        return cast_transport("stop", payload.get("renderer_index", 0))
    if action == "start_pc_share":
        return start_pc_share(payload.get("folder", ""), payload.get("password", ""), bool(payload.get("read_only")))
    if action == "stop_pc_share":
        return stop_pc_share()
    if action == "start_tv_share":
        return start_tv_share(payload.get("folder", ""))
    if action == "stop_tv_share":
        return stop_tv_share()
    if action in ("launch_parsec", "launch_vpn", "apps_get", "apps_set"):
        return handle_external_apps(action, payload)
    if action == "mouse_confine":
        mouse_guard.guard.set_mode(payload.get("mode"))
        return {"ok": True, **mouse_lock_reply()}
    if action == "tvscreen_start":
        return tv_screen_start(payload.get("profile"))
    if action == "tvscreen_stop":
        tv_screen_stop()
        return {"ok": True}
    if action == "tv_mode":
        set_tv_mode(payload.get("mode"))
        return {"ok": True, **tv_mode_reply()}
    if action == "tv_audio_route":
        audio_route_module.route.set_route(payload.get("route"))
        tv_screen_module.tv_screen.set_audio_route(audio_route_module.route.route)
        return {"ok": True, **tv_audio_route_reply()}
    if action == "paths_get":
        return {"ok": True, **ui_state.get_paths()}
    if action == "paths_set":
        return {"ok": ui_state.set_path(payload.get("key"), payload.get("value"))}
    if action == "pair_qr":
        # il token viaggia solo nella risposta a questa richiesta locale (POST dalla
        # dashboard sul PC); non viene scritto nei log
        try:
            return {"ok": True, "svg": pairing.qr_svg(), "ip": pairing.lan_ip(),
                    "name": platform.node() or "PC"}
        except Exception as e:
            return {"ok": False, "error": f"codice QR non disponibile: {e}"}
    return {"ok": False, "error": "azione sconosciuta"}


async def main():
    global _main_loop, private_folder_server
    _main_loop = asyncio.get_running_loop()
    await asyncio.to_thread(audio_route_module.route.restore_leftover)
    print("=" * 60, flush=True)
    print("  TOKEN DI ACCESSO (da inserire una volta nell'app):", flush=True)
    print(f"  {auth.TOKEN}", flush=True)
    print("=" * 60, flush=True)
    start_media_http_server()
    try:
        private_folder_server = private_folder.PrivateFolder()
        private_folder_server.start()
        log.info(f"Cartella privata in ascolto su 0.0.0.0:{private_folder_server.port}")
    except Exception as e:
        log.warning(f"Server cartella privata non avviato: {e}")
    dashboard_server.start(status_provider=collect_dashboard_status, action_handler=handle_dashboard_action,
                           private_provider=lambda: private_folder_server)
    discovery.start()
    firebase_relay.start()
    async with (
        serve(handler, HOST, PORT),
        serve(screen_handler, HOST, SCREEN_PORT, max_size=None),
        serve(projector_handler, HOST, PROJECTOR_PORT, max_size=None),
        serve(virtualcam_handler, HOST, VIRTUALCAM_PORT, max_size=None),
        serve(uvccam_handler, HOST, UVCCAM_PORT, max_size=None),
    ):
        log.info(f"Server WebSocket in ascolto su {HOST}:{PORT}")
        log.info(f"Schermo esteso in ascolto su {HOST}:{SCREEN_PORT}")
        log.info(f"Projector in ascolto su {HOST}:{PROJECTOR_PORT}")
        log.info(f"Virtual camera in ascolto su {HOST}:{VIRTUALCAM_PORT}")
        log.info(f"Camera UVC in ascolto su {HOST}:{UVCCAM_PORT}")
        await asyncio.Future()  # resta in esecuzione indefinitamente


if __name__ == "__main__":
    asyncio.run(main())
