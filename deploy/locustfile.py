"""Locust 压测：验证「建单立即返回、AI 后台接力」不是靠降低并发换来的。

启动：
    locust -f deploy/locustfile.py --host http://127.0.0.1:8010
    # 无界面跑 60s、50 并发
    locust -f deploy/locustfile.py --host http://127.0.0.1:8010 --headless -u 50 -r 5 -t 60s
"""
from __future__ import annotations

import random
import string

from locust import HttpUser, between, task

TICKETS = [
    ("拍照搜题一打开就闪退", "hm_pad_x2", "v5_5_0"),
    ("批改结果不对，3+5 判成错", "hm_pad_x1", "v5_4_0"),
    ("看课程切换清晰度就卡死", "hm_pad_pro", "v5_3_0"),
    ("错题本多端同步失败", "hm_pad_x2", "v5_5_0"),
    ("家长管控时间设置不生效", "hm_pad_x1", "v5_2_0"),
    ("课程没有声音，插耳机也没用", "hm_pad_x1", "v5_4_0"),
]


def rand_tag(n: int = 4) -> str:
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=n))


class CsUser(HttpUser):
    """模拟客服：登录一次，之后以建单/看详情/查列表为主。"""

    wait_time = between(1, 3)

    def on_start(self):
        self.ticket_no = None
        resp = self.client.post("/api/auth/login", json={"username": "cs01", "password": "cs123456"}, name="/api/auth/login")
        if resp.status_code == 200:
            self.token = resp.json().get("access_token", "")
            self.client.headers.update({"Authorization": f"Bearer {self.token}"})
        else:  # pragma: no cover
            self.token = ""

    @task(6)
    def create_ticket(self):
        title, device, version = random.choice(TICKETS)
        body = {
            "title": f"{title} #{rand_tag()}",
            "content": f"设备 {device}，版本 {version}，{title}，重启无效，比较着急。",
            "source": random.choice(["app", "phone", "web"]),
            "priority": random.choice(["normal", "high"]),
            "device_model": device,
            "app_version": version,
        }
        with self.client.post("/api/tickets", json=body, name="/api/tickets [POST]", catch_response=True) as resp:
            if resp.status_code == 200:
                self.ticket_no = resp.json().get("ticket_no")
                # 核心断言：建单接口不能被 AI 拖住
                if resp.elapsed.total_seconds() > 2:
                    resp.failure(f"建单耗时 {resp.elapsed.total_seconds():.2f}s，超过 2s 预算")
            else:
                resp.failure(f"建单失败 {resp.status_code}")

    @task(4)
    def list_tickets(self):
        self.client.get("/api/tickets?page=1&page_size=20", name="/api/tickets [GET]")

    @task(3)
    def ticket_detail(self):
        if self.ticket_no:
            self.client.get(f"/api/tickets/{self.ticket_no}", name="/api/tickets/{no}")

    @task(1)
    def dashboard(self):
        self.client.get("/api/dashboard/overview", name="/api/dashboard/overview")

    @task(1)
    def agent_status(self):
        self.client.get("/api/agent/status", name="/api/agent/status")
