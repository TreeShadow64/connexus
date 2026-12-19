"""Connexus sempre attivo in sottofondo su questo PC.

Due meccanismi, entrambi senza permessi di amministratore:
  - chiave Run dell'utente: parte all'accesso a Windows, senza finestra (--background, solo icona nella tray);
  - attivita' pianificata ogni 10 minuti: se l'app e' stata chiusa o e' andata in crash la riporta su.
    Grazie al controllo "una sola copia" i lanci extra escono subito e non fanno niente.

Si attiva da solo a ogni avvio (idempotente); si disattiva dal menu della tray ("Avvia con Windows"),
e la scelta viene ricordata."""
import logging
import subprocess
import sys

from core import ui_state

log = logging.getLogger("hub-server")

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "Connexus PC Hub"
TASK_NAME = "Connexus PC Hub (controllo)"
NO_WINDOW = 0x08000000


def _command():
    return f'"{sys.executable}" --background'


def is_enabled():
    return ui_state.get_pref("autostart") != "off"


def _set_run_key(on):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if on:
            winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, _command())
        else:
            try:
                winreg.DeleteValue(key, VALUE_NAME)
            except FileNotFoundError:
                pass


def _schtasks(*args):
    return subprocess.run(["schtasks", *args], capture_output=True, creationflags=NO_WINDOW, timeout=30)


def _set_task(on):
    if on:
        _schtasks("/Create", "/TN", TASK_NAME, "/TR", _command(), "/SC", "MINUTE", "/MO", "10", "/F")
    else:
        _schtasks("/Delete", "/TN", TASK_NAME, "/F")


def apply(on):
    """Attiva o disattiva entrambi i meccanismi."""
    try:
        _set_run_key(on)
        _set_task(on)
        return True
    except Exception as e:
        log.warning(f"Avvio automatico non configurato: {type(e).__name__}: {e}")
        return False


def set_enabled(on):
    ui_state.set_pref("autostart", "on" if on else "off")
    return apply(on)


def ensure():
    """Chiamata a ogni avvio dell'exe: rimette a posto chiave e attivita' (percorso cambiato, rimosse a mano...)."""
    if not getattr(sys, "frozen", False):
        return                                       # in sviluppo (python server.py) non si tocca il sistema
    if is_enabled():
        apply(True)
