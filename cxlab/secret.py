# -*- coding: utf-8 -*-
"""密钥加密（Windows DPAPI）。

为什么用 DPAPI：
- 绑定「当前 Windows 用户 + 本机」，密文拷到别的机器/别的账户都解不开；
- 不需要用户记主密码，同一账户下程序启动时自动解密，无感；
- 零额外依赖（ctypes 调 crypt32），不需要装 cryptography / keyring。

用法：
    from .secret import encrypt, decrypt, is_encrypted
    token = encrypt("sk-xxxx")          # -> "dpapi:AAAA..."
    plain = decrypt(token)              # -> "sk-xxxx"

非 Windows 环境（或 DPAPI 不可用）时 encrypt/decrypt 抛异常，调用方负责降级。
"""
import base64
import ctypes
import sys
from typing import TYPE_CHECKING, TypeGuard

try:
    from ctypes import wintypes
except ImportError:          # 非 Windows 平台（含 CI 的 Linux）：模块仍可导入，只是加解密不可用
    wintypes = None  # type: ignore[assignment]  # 运行时兼容无 wintypes 的 Python

PREFIX = "dpapi:"
# 附加熵：即使密文被同账户的其它程序读到，也需要知道这个常量才能解
ENTROPY = b"cxlab-llm-key-v1"

if TYPE_CHECKING or wintypes is not None:
    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]
else:                       # 占位：_lib() 在非 Windows 上会先抛异常，用不到它
    _DATA_BLOB = None


def _available() -> bool:
    return sys.platform == "win32" and wintypes is not None


def _lib():
    if not _available():
        raise RuntimeError("DPAPI 仅在 Windows 可用")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # 明确声明参数类型，避免 64 位下指针被截断成 32 位
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB), wintypes.LPCWSTR, ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB), ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    return crypt32, kernel32


def _to_blob(data: bytes):
    """bytes -> (blob, 持有 buffer 的对象)。buffer 必须被持有，否则会被 GC 回收。"""
    buf = ctypes.create_string_buffer(data, len(data))
    blob = _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    return blob, buf


def is_encrypted(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and value.startswith(PREFIX)


def encrypt(plain: object) -> str:
    """明文 -> 'dpapi:<base64>'。失败抛异常。"""
    if plain is None or plain == "":
        return ""
    crypt32, kernel32 = _lib()
    in_blob, _keep_in = _to_blob(str(plain).encode("utf-8"))
    ent_blob, _keep_ent = _to_blob(ENTROPY)
    out_blob = _DATA_BLOB()
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob), "cxlab-llm-key", ctypes.byref(ent_blob),
        None, None, 0, ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError(ctypes.get_last_error(), "CryptProtectData 失败")
    try:
        raw = ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)
    return PREFIX + base64.b64encode(raw).decode("ascii")


def decrypt(token: str) -> str:
    """'dpapi:<base64>' -> 明文。失败抛异常。"""
    if not is_encrypted(token):
        return token
    crypt32, kernel32 = _lib()
    raw = base64.b64decode(token[len(PREFIX):])
    in_blob, _keep_in = _to_blob(raw)
    ent_blob, _keep_ent = _to_blob(ENTROPY)
    out_blob = _DATA_BLOB()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob), None, ctypes.byref(ent_blob),
        None, None, 0, ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError(ctypes.get_last_error(), "CryptUnprotectData 失败（密钥可能被改过或换了账户）")
    try:
        data = ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)
    return data.decode("utf-8")


def resolve(value: object) -> str:
    """配置里的 api_key 值 -> 明文。

    明文原样返回（向后兼容）；dpapi: 前缀则解密；解密失败返回 "" 并让上层报错，
    避免把密文本身当成 Key 发出去（那会得到一个莫名的 401）。
    """
    if not value:
        return ""
    if not is_encrypted(value):
        return str(value)
    try:
        return decrypt(value)
    except Exception:  # noqa: BLE001
        return ""
