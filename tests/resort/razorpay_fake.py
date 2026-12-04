"""A stand-in for Razorpay's HTTP API for tests. The REAL RazorpayPayments client talks to it through an httpx MockTransport,
so the package path is tested with the provider class that production uses (no network, no keys, no money)."""

from __future__ import annotations

import json
import threading
import time

import httpx

from app.resort.payments import RazorpayPayments


class FakeRazorpay:
    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay  # seconds a link creation takes (widens a race in concurrency tests)
        self.created: list[dict] = []  # the request bodies of the links made, with their ids
        self.cancelled: list[str] = []
        self.status: dict[str, dict] = {}  # link id -> what GET /payment_links/<id> answers
        self.fail_status = False  # True: the status check answers 500
        self.fail_close = False  # True: the cancel answers 500 (Razorpay did not confirm the link closed)
        self._lock = threading.Lock()

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/v1/payment_links":
            if self.delay:
                time.sleep(self.delay)
            with self._lock:
                link = f"plink_fake_{len(self.created) + 1}"
                self.created.append({**json.loads(request.content), "id": link})
            return httpx.Response(200, json={"id": link, "short_url": f"https://rzp.io/i/{link}"})
        if request.method == "POST" and path.endswith("/cancel"):
            if self.fail_close:
                return httpx.Response(500, text="service unavailable")
            with self._lock:
                self.cancelled.append(path.split("/")[-2])
            return httpx.Response(200, json={"id": path.split("/")[-2], "status": "cancelled"})
        if request.method == "GET" and path.startswith("/v1/payment_links/"):
            if self.fail_status:
                return httpx.Response(500, text="service unavailable")
            link = path.rsplit("/", 1)[1]
            return httpx.Response(200, json=self.status.get(link, {"status": "created", "amount_paid": 0}))
        return httpx.Response(404, text="not faked")

    def provider(self) -> RazorpayPayments:
        return RazorpayPayments("rzp_test_key", "rzp_test_secret",
                                http=httpx.Client(transport=httpx.MockTransport(self.handle)))

    def mark_paid(self, link: str, amount_rupees: int, payment_id: str = "pay_1") -> None:
        self.status[link] = {"status": "paid", "amount_paid": amount_rupees * 100,
                             "payments": [{"payment_id": payment_id}]}
