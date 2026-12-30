"""A failed login fails the run, even when the caller carries on without the data (a login again in the middle of a
run, inside a `try` that only logs): `tracked_login` notes it, and the script ends with `exit_if_login_failed()`
once its emails, state and Sheet writes are done. Only the last attempt counts: a later successful login clears it."""

import functools
import logging
import sys

log = logging.getLogger(__name__)

_failed: set = set()


def tracked_login(ignore: tuple = ()):
    """Decorator of a platform's login function; the `ignore` exceptions are not login failures."""
    def decorate(login):
        @functools.wraps(login)
        def wrapper(*args, **kwargs):
            try:
                result = login(*args, **kwargs)
            except ignore:
                raise
            except Exception:
                _failed.add(login.__module__)
                raise
            _failed.discard(login.__module__)
            return result
        return wrapper
    return decorate


def exit_if_login_failed() -> None:
    if _failed:
        log.error("A login failed during this run (%s): marking it as failed.", ", ".join(sorted(_failed)))
        sys.exit(1)
