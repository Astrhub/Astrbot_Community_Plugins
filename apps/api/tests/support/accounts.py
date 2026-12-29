"""Reuse fixture password hashes without changing the authentication code under test."""

from functools import cache

from app.auth import hash_password


@cache
def fixture_password_hash(password: str) -> str:
    return hash_password(password)
