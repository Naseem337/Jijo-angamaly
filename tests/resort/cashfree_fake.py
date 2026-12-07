"""A stand-in for Cashfree's payment-link API for tests. The REAL CashfreePayments client talks to it through an httpx
MockTransport, so the package path is tested with the provider class that production uses (no network, no keys, no money).

The Python side keeps the names the tests read: `created` (one dict per link made: id, reference_id, amount in paise,
expire_by unix time, and the request body), `cancelled` (link ids closed), `status` (link id -> what GET answers)."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime

import httpx

from app.resort.payments import CashfreePayments


class FakeCashfree:
    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay  # seconds a link creation takes (widens a race in concurrency tests)
        self.created: list[dict] = []  # one per link made: the request body plus id, reference_id, amount (paise), expire_by
        self.cancelled: list[str] = []
        self.status: dict[str, dict] = {}  # link id -> {"link_status", "link_amount_paid"} as GET /links/<id> answers
        self.fail_status = False  # True: the status check answers 500
        self.fail_close = False  # True: the cancel answers 500 (Cashfree did not confirm the link closed)
        self._lock = threading.Lock()

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith("/pg/links"):
            if self.delay:
                time.sleep(self.delay)
            body = json.loads(request.content)
            link = body["link_id"]
            with self._lock:
                self.created.append({
                    **body, "id": link, "reference_id": link.rsplit("-", 1)[0],
                    "amount": int(round(float(body["link_amount"]) * 100)),  # paise, as the tests read it
                    "expire_by": int(datetime.fromisoformat(body["link_expiry_time"]).timestamp()),
                })
            return httpx.Response(200, json={"link_id": link, "link_url": f"https://payments.cashfree.com/pay/{link}",
                                             "link_status": "ACTIVE"})
        if request.method == "POST" and path.endswith("/cancel"):
            if self.fail_close:
                return httpx.Response(500, text="service unavailable")
            link = path.split("/")[-2]
            with self._lock:
                self.cancelled.append(link)
            return httpx.Response(200, json={"link_id": link, "link_status": "CANCELLED"})
        if request.method == "GET" and "/pg/links/" in path:
            if self.fail_status:
                return httpx.Response(500, text="service unavailable")
            link = path.rsplit("/", 1)[1]
            return httpx.Response(200, json=self.status.get(link, {"link_id": link, "link_status": "ACTIVE",
                                                                   "link_amount_paid": 0}))
        return httpx.Response(404, text="not faked")

    def provider(self) -> CashfreePayments:
        return CashfreePayments("test_app_id", "test_secret", "sandbox",
                                http=httpx.Client(transport=httpx.MockTransport(self.handle)))

    def mark_paid(self, link: str, amount_rupees: int, payment_id: str = "pay_1") -> None:
        self.status[link] = {"link_id": link, "link_status": "PAID", "link_amount_paid": amount_rupees,
                             "payment_id": payment_id}
