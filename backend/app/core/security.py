"""Password hashing with the standard library (PBKDF2). No plain passwords are ever stored."""

import hashlib
import hmac
import secrets

ITERATIONS = 200_000


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), ITERATIONS).hex()
    return f"pbkdf2${ITERATIONS}${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, iters, salt, digest = stored.split("$")
        test = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iters)).hex()
        return hmac.compare_digest(test, digest)
    except (ValueError, AttributeError):
        return False


DUMMY_HASH = hash_password("not-a-real-password")  # used so unknown users take the same time to check


def login_mark(password_hash: str) -> str:
    """A short fingerprint of the password hash, kept in the session: a new password ends the old sessions."""
    return hashlib.sha256(f"session:{password_hash}".encode()).hexdigest()[:16]
