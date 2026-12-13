import logging

# Keep test output readable: the SDK and httpx2 log every request at INFO.
logging.basicConfig(level=logging.WARNING)
logging.getLogger("asyncio").setLevel(logging.ERROR)
