"""Authenticated storage for AI credentials, shared by the viewer and bot."""

import os
import stat
import tempfile
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_HEADER = b"Laplace\x00\x01"
_NONCE_SIZE = 12
OVERHEAD = len(_HEADER) + _NONCE_SIZE + 16  # AES-GCM authentication tag


def _directory(name: str) -> Path:
    value = os.environ.get(name)
    if not value:
        raise OSError("Missing vault configuration")
    return Path(value)


def _cipher() -> AESGCM:
    key = _directory("LAPLACE_ACCOUNTS_DIR") / "vault.key"
    with os.fdopen(os.open(key, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        info = os.fstat(file.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size != 32):
            raise OSError("Invalid vault key")
        data = file.read(33)
    if len(data) != 32:
        raise OSError("Invalid vault key")
    return AESGCM(data)


def _identity(path: Path) -> bytes:
    # The account directory and credential filename must match in both containers.
    return _HEADER + os.fsencode(path.parent.resolve() / path.name)


def encrypt(path: Path, data: bytes) -> bytes:
    nonce = os.urandom(_NONCE_SIZE)
    return _HEADER + nonce + _cipher().encrypt(nonce, data, _identity(path))


def decrypt(path: Path, data: bytes) -> bytes:
    if data.startswith(_HEADER) and len(data) >= OVERHEAD:
        start = len(_HEADER)
        end = start + _NONCE_SIZE
        try:
            return _cipher().decrypt(data[start:end], data[end:], _identity(path))
        except InvalidTag:
            pass
    raise OSError("Invalid vault record")


def migrate_admin() -> None:
    """Run offline once, with the viewer's production mounts, before enabling accounts."""
    paths = (
        _directory("LAPLACE_AI_CONFIG_DIR") / "agent.env",
        _directory("LAPLACE_CHATGPT_DIR") / "sessions.json",
    )
    for path in paths:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        with os.fdopen(fd, "rb") as file:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("Invalid credential file")
            data = file.read()
        if data.startswith(_HEADER):
            decrypt(path, data)  # Verify the key and binding on a repeated migration.
            continue
        if b"\0" in data:
            raise OSError("Invalid credential file")
        sealed = encrypt(path, data)
        fd, temporary = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(sealed)
                file.flush()
                os.fsync(fd)
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        migrate_admin()
    except OSError:
        raise SystemExit("Không thể mã hóa cấu hình AI. Kiểm tra khóa và thư mục.") from None
