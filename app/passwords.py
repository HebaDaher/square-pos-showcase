"""Password hashing with Argon2id (OWASP's first choice), via the `cryptography` library.

Settings follow the OWASP Password Storage Cheat Sheet minimum for Argon2id
(19 MiB memory, 2 passes, 1 lane): strong, but small enough that several people can log in
at the same moment on a 512 MB server. Older hashes (werkzeug scrypt, from before this
change) are still accepted once and replaced with Argon2id at that login."""
import os

from cryptography.exceptions import InvalidKey
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from werkzeug.security import check_password_hash

MEMORY_KIB = 19 * 1024
ITERATIONS = 2
LANES = 1


def hash_password(pw):
    kdf = Argon2id(salt=os.urandom(16), length=32, iterations=ITERATIONS, lanes=LANES, memory_cost=MEMORY_KIB)
    return kdf.derive_phc_encoded((pw or "").encode())


def verify_password(stored, pw):
    if not stored:
        return False
    if stored.startswith("$argon2id$"):
        try:
            Argon2id.verify_phc_encoded((pw or "").encode(), stored)
            return True
        except (InvalidKey, ValueError):
            return False
    try:
        return check_password_hash(stored, pw or "")          # legacy scrypt / pbkdf2
    except ValueError:
        return False


def needs_rehash(stored):
    return not (stored or "").startswith(f"$argon2id$v=19$m={MEMORY_KIB},t={ITERATIONS},p={LANES}$")
