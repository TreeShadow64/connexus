"""Una sola copia dell'app alla volta (Windows).

Un secondo avvio non apre un'altra copia: avvisa quella gia' attiva, che mostra la sua finestra, ed esce.
Il mutex e' per sessione utente (Local\\), quindi due utenti Windows diversi possono avere ciascuno la sua.
Il sistema libera il mutex da solo se il processo muore, anche in modo brusco: niente file "lock" che
restano appesi dopo un crash."""
import ctypes
import threading

_kernel32 = ctypes.windll.kernel32 if hasattr(ctypes, "windll") else None
ERROR_ALREADY_EXISTS = 183
EVENT_MODIFY_STATE = 0x0002
WAIT_OBJECT_0 = 0

_handles = []     # tenuti vivi per tutta la vita del processo


def acquire(name):
    """True se questa e' la prima copia; False se ne esiste gia' un'altra."""
    if _kernel32 is None:
        return True
    _kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = _kernel32.CreateMutexW(None, False, f"Local\\{name}-mutex")
    already = ctypes.get_last_error() == ERROR_ALREADY_EXISTS or _kernel32.GetLastError() == ERROR_ALREADY_EXISTS
    if not handle:
        return True                                  # impossibile controllare: meglio partire che non partire
    _handles.append(handle)
    return not already


def signal_existing(name):
    """Dice alla copia gia' attiva di mostrarsi."""
    if _kernel32 is None:
        return
    _kernel32.OpenEventW.restype = ctypes.c_void_p
    event = _kernel32.OpenEventW(EVENT_MODIFY_STATE, False, f"Local\\{name}-show")
    if event:
        _kernel32.SetEvent(ctypes.c_void_p(event))
        _kernel32.CloseHandle(ctypes.c_void_p(event))


def watch(name, on_show):
    """Nella copia attiva: chiama on_show() ogni volta che un secondo avvio la richiama."""
    if _kernel32 is None:
        return
    _kernel32.CreateEventW.restype = ctypes.c_void_p
    event = _kernel32.CreateEventW(None, False, False, f"Local\\{name}-show")
    if not event:
        return
    _handles.append(event)

    def loop():
        _kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        while True:
            if _kernel32.WaitForSingleObject(ctypes.c_void_p(event), 0xFFFFFFFF) == WAIT_OBJECT_0:
                try:
                    on_show()
                except Exception:
                    pass

    threading.Thread(target=loop, name="single-instance", daemon=True).start()
