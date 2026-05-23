import requests


class HubClient:
    def __init__(self, host: str = "127.0.0.1", port: int = 4999, timeout: float = 8.0):
        self.base = f"http://{host}:{port}"
        self.timeout = timeout

    def _get(self, path: str, **params):
        r = requests.get(f"{self.base}{path}", params=params, timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def get_symbols(self):
        data = self._get("/api/symbols")
        if isinstance(data, dict) and "symbols" in data:
            return data["symbols"]
        return data

    def get_snapshot(self, symbol: str):
        return self._get("/api/snapshot", symbol=symbol)

    def get_all_prices(self):
        return self._get("/api/all_prices")
