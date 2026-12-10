from typing import Any

import httpx


class Response:
    def __init__(self, response: httpx.Response) -> None:
        self._response = response
        self.status_code = response.status_code
        self.headers = response.headers
        self.text = response.text
        self.url = str(response.url)

    def json(self) -> Any:
        return self._response.json()


class Session:
    def __init__(self, impersonate: str | None = None) -> None:
        self._client = httpx.Client(follow_redirects=False, timeout=90)
        self.headers = self._client.headers
        self.cookies = self._client.cookies

    def get(self, url: str, allow_redirects: bool = False, **kwargs: Any) -> Response:
        return Response(self._client.get(url, follow_redirects=allow_redirects, **kwargs))

    def post(self, url: str, allow_redirects: bool = False, **kwargs: Any) -> Response:
        return Response(self._client.post(url, follow_redirects=allow_redirects, **kwargs))
