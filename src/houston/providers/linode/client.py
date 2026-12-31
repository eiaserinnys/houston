import httpx


class LinodeAPI:
    def __init__(self, base_url, token, http=None):
        self.base_url = base_url.rstrip("/")
        self.http = http or httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token}"},
            timeout=30.0,
        )
        self.owns_http = http is None

    async def _request(self, method, path, **kwargs):
        response = await self.http.request(
            method, self.base_url + path, **kwargs
        )
        if response.status_code == 404 and method == "GET":
            return None
        response.raise_for_status()
        return response.json()

    async def list_instances(self):
        items = []
        page = 1
        while True:
            body = await self._request(
                "GET", "/linode/instances", params={"page": page, "page_size": 500}
            )
            data = body.get("data", [])
            items.extend(data)
            if page >= body.get("pages", 1):
                return items
            page += 1

    async def get_instance(self, id):
        return await self._request("GET", f"/linode/instances/{id}")

    async def create_instance(self, payload):
        return await self._request("POST", "/linode/instances", json=payload)

    async def delete_instance(self, id):
        response = await self.http.delete(
            f"{self.base_url}/linode/instances/{id}"
        )
        if response.status_code == 404:
            return
        response.raise_for_status()

    async def list_types(self):
        body = await self._request(
            "GET", "/linode/types", params={"page_size": 500}
        )
        return body.get("data", [])

    async def get_type(self, id):
        return await self._request("GET", f"/linode/types/{id}")

    async def aclose(self):
        if self.owns_http:
            await self.http.aclose()
