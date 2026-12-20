"""Access the TriLugConfig section loaded by antares-bot."""

from typing import Any

from antares_bot.init_hooks import read_user_cfg


class TriLugConfig:
    @classmethod
    def get(cls, key: str, default: Any = None) -> Any:
        value = read_user_cfg(cls, key)
        return default if value is None else value

    @classmethod
    def require(cls, key: str) -> Any:
        value = cls.get(key)
        if value is None:
            raise ValueError(f"Missing {cls.__name__}.{key}")
        return value
