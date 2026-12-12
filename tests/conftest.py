"""Run ``async def`` tests in a fresh event loop, without a pytest plugin."""

import asyncio
import inspect

import pytest

from tests.asyncsupport import CLEANUPS

ASYNC_TEST_TIMEOUT = 20.0


async def _run(test, kwargs):
    try:
        await asyncio.wait_for(test(**kwargs), ASYNC_TEST_TIMEOUT)
    finally:
        while CLEANUPS:
            await CLEANUPS.pop()()


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem):
    if not inspect.iscoroutinefunction(pyfuncitem.obj):
        return None
    kwargs = {name: pyfuncitem.funcargs[name] for name in pyfuncitem._fixtureinfo.argnames}
    asyncio.run(_run(pyfuncitem.obj, kwargs))
    return True
