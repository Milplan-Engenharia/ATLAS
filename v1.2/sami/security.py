import os
from cryptography.fernet import Fernet
from flask import current_app

_fernet = None


def _load_fernet():
    global _fernet
    if _fernet is not None:
        return _fernet

    key_path = current_app.config["ENCRYPTION_KEY_PATH"]
    if not os.path.exists(key_path):
        os.makedirs(os.path.dirname(key_path), exist_ok=True)
        key = Fernet.generate_key()
        with open(key_path, "wb") as f:
            f.write(key)
    else:
        with open(key_path, "rb") as f:
            key = f.read()

    _fernet = Fernet(key)
    return _fernet


def encrypt_secret(plain_text: str) -> str:
    if not plain_text:
        return ""
    return _load_fernet().encrypt(plain_text.encode("utf-8")).decode("utf-8")


def decrypt_secret(cipher_text: str) -> str:
    if not cipher_text:
        return ""
    return _load_fernet().decrypt(cipher_text.encode("utf-8")).decode("utf-8")
