"""Where this app keeps signed-in users' cookie consent."""

from typing import Any

from aecs4u_auth import CookieConsentStore


def _engine() -> Any:
    from sister.database import _get_engine

    return _get_engine()


class _AppConsentStore(CookieConsentStore):
    """Looks the engine up on first use: it may not exist yet at import time."""

    def __init__(self) -> None:
        super().__init__(None)

    async def _run(self, operation: Any) -> Any:
        if self.engine is None:
            try:
                self.engine = _engine()
            except Exception as exc:  # the store logs OSError and carries on
                raise OSError("cookie consent database is not available") from exc
            if self.engine is None:
                raise OSError("cookie consent database is not configured")
        return await super()._run(operation)


cookie_consent_store = _AppConsentStore()
