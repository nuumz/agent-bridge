"""Remote tokens in the macOS Keychain (docs/FEDERATION.md §9): `bridge-a2a pair` stores a node's token here, and
`ask-agent a2a` / dispatch read it when they send — no environment variable to export, no shell to restart.

Calls Security.framework through ctypes (stdlib), so a token never appears on a command line or in `ps`. An item is
created by this Python and lists only it as a trusted application: another program — `security find-generic-password`
run by a peer's shell, say — makes macOS ask the user first. A script run by this same Python is trusted alike, so the
Keychain narrows who can read a token without a prompt; it is not a wall against code this user runs with it.

Elsewhere (or with no Keychain, or AGENT_BRIDGE_KEYCHAIN=off — set by the test suite) `available()` is False and
callers keep the environment variable (AGENT_BRIDGE_A2A_TOKEN_<NODE>). `KEYCHAIN` names a keychain file instead of the
default one."""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import sys

SERVICE = "agent-bridge-a2a"
KEYCHAIN: str | None = None            # a keychain file path; None = the user's default keychain
ERR_NOT_FOUND, ERR_DUPLICATE = -25300, -25299

_lib = None


def _security():
    global _lib
    if os.environ.get("AGENT_BRIDGE_KEYCHAIN") == "off":     # the test suite: never the user's Keychain
        return None
    if _lib is None and sys.platform == "darwin":
        path = ctypes.util.find_library("Security")
        if path:
            lib = ctypes.cdll.LoadLibrary(path)
            v, u32, p = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p
            lib.SecKeychainOpen.argtypes = [p, ctypes.POINTER(v)]
            lib.SecKeychainAddGenericPassword.argtypes = [v, u32, p, u32, p, u32, p, ctypes.POINTER(v)]
            lib.SecKeychainFindGenericPassword.argtypes = [v, u32, p, u32, p, ctypes.POINTER(u32),
                                                           ctypes.POINTER(v), ctypes.POINTER(v)]
            lib.SecKeychainItemModifyAttributesAndData.argtypes = [v, v, u32, p]
            lib.SecKeychainItemDelete.argtypes = [v]
            lib.SecKeychainItemFreeContent.argtypes = [v, v]
            lib.SecKeychainSetUserInteractionAllowed.argtypes = [ctypes.c_bool]
            lib.CFRelease.argtypes = [v]
            for fn in ("SecKeychainOpen", "SecKeychainAddGenericPassword", "SecKeychainFindGenericPassword",
                       "SecKeychainItemModifyAttributesAndData", "SecKeychainItemDelete",
                       "SecKeychainSetUserInteractionAllowed"):
                getattr(lib, fn).restype = ctypes.c_int32
            # a dispatched or background caller must never sit on a Keychain dialog (a stalled dispatch --watch):
            # without a terminal, or inside a dispatched task, a read that needs the user fails instead
            if _no_dialogs or not sys.stdin.isatty() or os.environ.get("AGENT_BRIDGE_TASK"):
                lib.SecKeychainSetUserInteractionAllowed(False)
            _lib = lib
    return _lib


_no_dialogs = False


def no_dialogs() -> None:
    """Never show a Keychain dialog from this process, terminal or not — `bridge-board dispatch` calls it: a loop that
    reads tokens on every pass must not stop on a prompt (after `brew upgrade python` the item's ACL no longer matches
    and every read would ask). A read that needs the user then fails as Unavailable."""
    global _no_dialogs
    _no_dialogs = True
    if _lib is not None:
        _lib.SecKeychainSetUserInteractionAllowed(False)


class Unavailable(OSError):
    """The Keychain holds an item for the node but would not hand it over: denied, locked, or a prompt not allowed."""


def available() -> bool:
    return _security() is not None


def token(node: str) -> str | None:
    """A remote node's token: AGENT_BRIDGE_A2A_TOKEN_<NODE> when the environment sets it (an explicit override, and
    the only store off macOS), else the Keychain; None when neither has one or the Keychain would not release it."""
    from .core import a2a_node_token_var
    try:
        return os.environ.get(a2a_node_token_var(node)) or get(node)
    except Unavailable:
        return None


def where(node: str) -> str:
    """Where `node`'s token comes from — `env`, `keychain`, `keychain-denied` or `missing` (remote list, doctor)."""
    from .core import a2a_node_token_var
    if os.environ.get(a2a_node_token_var(node)):
        return "env"
    try:
        return "keychain" if get(node) else "missing"
    except Unavailable:
        return "keychain-denied"


def _keychain(lib):
    if KEYCHAIN is None:
        return None
    ref = ctypes.c_void_p()
    if lib.SecKeychainOpen(KEYCHAIN.encode(), ctypes.byref(ref)) != 0:
        raise OSError(f"cannot open keychain {KEYCHAIN}")
    return ref


def _find(lib, kc, node: str, want_data: bool):
    s, a = SERVICE.encode(), node.encode()
    length, data, item = ctypes.c_uint32(), ctypes.c_void_p(), ctypes.c_void_p()
    rc = lib.SecKeychainFindGenericPassword(kc, len(s), s, len(a), a, ctypes.byref(length),
                                            ctypes.byref(data) if want_data else None, ctypes.byref(item))
    return rc, length, data, item


def get(node: str) -> str | None:
    """The token stored for `node`, or None when there is none (or no Keychain). Unavailable when there is one the
    Keychain would not hand over — denied, locked, or a dialog this caller may not show — never mistaken for none."""
    lib = _security()
    if lib is None:
        return None
    kc = _keychain(lib)
    s, a = SERVICE.encode(), node.encode()
    length, data = ctypes.c_uint32(), ctypes.c_void_p()
    rc = lib.SecKeychainFindGenericPassword(kc, len(s), s, len(a), a, ctypes.byref(length), ctypes.byref(data), None)
    if kc is not None:
        lib.CFRelease(kc)
    if rc == ERR_NOT_FOUND:
        return None
    if rc != 0:
        raise Unavailable(f"the Keychain did not release the token for {node} (OSStatus {rc}: denied, locked, or a "
                          "prompt not allowed here — run `bridge-a2a doctor` in a terminal)")
    try:
        return ctypes.string_at(data, length.value).decode("utf-8")
    finally:
        lib.SecKeychainItemFreeContent(None, data)


def put(node: str, token: str) -> None:
    """Store (or replace) `node`'s token."""
    lib = _security()
    if lib is None:
        raise OSError("no macOS Keychain here — keep the token in AGENT_BRIDGE_A2A_TOKEN_<NODE>")
    kc, s, a, t = _keychain(lib), SERVICE.encode(), node.encode(), token.encode()
    rc = lib.SecKeychainAddGenericPassword(kc, len(s), s, len(a), a, len(t), t, None)
    if rc == ERR_DUPLICATE:
        rc, _length, _data, item = _find(lib, kc, node, False)
        if rc == 0:
            rc = lib.SecKeychainItemModifyAttributesAndData(item, None, len(t), t)
    if rc != 0:
        raise OSError(f"the Keychain refused to store the token (OSStatus {rc})")


def delete(node: str) -> bool:
    lib = _security()
    if lib is None:
        return False
    rc, _length, _data, item = _find(lib, _keychain(lib), node, False)
    return rc == 0 and lib.SecKeychainItemDelete(item) == 0
