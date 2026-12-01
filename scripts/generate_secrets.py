"""Prints fresh random values for TOKEN_ENCRYPTION_KEY and SESSION_SECRET.
Copy them straight into your host's secrets screen. Keep TOKEN_ENCRYPTION_KEY safe:
if it is lost or changed, every Square account must be reconnected."""
import secrets
from cryptography.fernet import Fernet

print("TOKEN_ENCRYPTION_KEY=" + Fernet.generate_key().decode())
print("SESSION_SECRET=" + secrets.token_urlsafe(48))
