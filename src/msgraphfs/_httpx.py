# httpx is no longer actively maintained. The pydantic team continues its development
# under the name httpx2, which only supports python >= 3.11.
# see https://github.com/pydantic/httpx2
try:
    import httpx2 as httpx
    from httpx2 import HTTPStatusError, Response
    from httpx2._types import URLTypes
except ImportError:
    import httpx
    from httpx import HTTPStatusError, Response
    from httpx._types import URLTypes

__all__ = ["HTTPStatusError", "Response", "URLTypes", "httpx"]
