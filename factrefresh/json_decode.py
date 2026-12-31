"""Strict JSON object/constant guards shared by requests and JSON source pages."""

from collections import Counter


def _no_duplicate_keys(pairs):
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError(f"a JSON object has the key {min(k for k, count in Counter(keys).items() if count > 1)[:40]!r} twice")
    return dict(pairs)


def _no_constant(name):
    raise ValueError(f"{name} is not JSON")
