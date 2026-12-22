import asyncio
from collections.abc import Coroutine
from typing import Any


async def close_all(*closes: Coroutine[Any, Any, object]) -> None:
    """Run every close to the end, then raise the first failure."""
    results = await asyncio.gather(*closes, return_exceptions=True)
    failures = [result for result in results if isinstance(result, BaseException)]
    if failures:
        raise failures[0]
