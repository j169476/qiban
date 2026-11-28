"""Resolve a visible point to its owning top-level X11 window before a gesture."""
import ctypes as c
import os
import re
import subprocess
from ctypes.util import find_library


def frame_window(pid, geometry):
    env = dict(os.environ, LC_ALL="C")
    def query(*args):
        return subprocess.run(args, env=env, capture_output=True, text=True, errors="replace", timeout=3).stdout
    matched = []
    for handle in re.findall(r"0x[0-9a-fA-F]+", query("xprop", "-root", "_NET_CLIENT_LIST_STACKING")):
        props = query("xprop", "-id", handle, "_NET_WM_PID", "_NET_WM_WINDOW_TYPE")
        owner = re.search(r"_NET_WM_PID[^=]*=\s*(\d+)", props)
        if not owner or int(owner[1]) != pid or "_NET_WM_WINDOW_TYPE_NORMAL" not in props:
            continue
        info = query("xwininfo", "-id", handle)
        matches = [re.search(label + r":\s*(-?\d+)", info)
                   for label in ("Absolute upper-left X", "Absolute upper-left Y", "Width", "Height")]
        if all(matches) and tuple(int(m[1]) for m in matches) == geometry:
            matched.append(int(handle, 16))
    return matched[0] if len(matched) == 1 else None


def containing_window(pid, x, y):
    lib = c.CDLL(find_library("X11"))
    lib.XOpenDisplay.argtypes = [c.c_char_p]
    lib.XOpenDisplay.restype = c.c_void_p
    lib.XDefaultRootWindow.argtypes = [c.c_void_p]
    lib.XDefaultRootWindow.restype = c.c_ulong
    lib.XTranslateCoordinates.argtypes = [c.c_void_p, c.c_ulong, c.c_ulong, c.c_int, c.c_int,
                                          c.POINTER(c.c_int), c.POINTER(c.c_int), c.POINTER(c.c_ulong)]
    lib.XCloseDisplay.argtypes = [c.c_void_p]
    display = lib.XOpenDisplay(None)
    if not display:
        return None
    try:
        root = current = lib.XDefaultRootWindow(display)
        for _ in range(14):
            dx, dy, child = c.c_int(), c.c_int(), c.c_ulong()
            if not lib.XTranslateCoordinates(display, root, current, x, y, c.byref(dx), c.byref(dy),
                                             c.byref(child)) or not child.value:
                break
            current = child.value
            raw = subprocess.run(["xprop", "-id", hex(current), "_NET_WM_PID"], capture_output=True,
                                 text=True, timeout=3).stdout
            match = re.search(r"=\s*(\d+)", raw)
            if match:
                return current if int(match[1]) == pid else None
    finally:
        lib.XCloseDisplay(display)
    return None


def selection_owner(name):
    """Return 0 for a vacant selection; never read the selection's contents."""
    lib = c.CDLL(find_library("X11"))
    lib.XOpenDisplay.argtypes = [c.c_char_p]
    lib.XOpenDisplay.restype = c.c_void_p
    lib.XInternAtom.argtypes = [c.c_void_p, c.c_char_p, c.c_int]
    lib.XInternAtom.restype = c.c_ulong
    lib.XGetSelectionOwner.argtypes = [c.c_void_p, c.c_ulong]
    lib.XGetSelectionOwner.restype = c.c_ulong
    lib.XCloseDisplay.argtypes = [c.c_void_p]
    display = lib.XOpenDisplay(None)
    if not display:
        return None
    try:
        atom = lib.XInternAtom(display, name.encode("ascii"), 0)
        return lib.XGetSelectionOwner(display, atom)
    finally:
        lib.XCloseDisplay(display)
