"""Recent customer reports only. Never retain HTTP headers, activation or credential messages."""
from collections import deque
from datetime import datetime, timezone
import json
import threading

from common import config
from server import self_host_release, site_link_wire as wire


NAMES = {
    wire.EVENTS: "对账凭证",
    wire.BALANCE: "余额查询",
    wire.RATES: "对账查询",
    "site_usage": "每日用量",
    "site_usage_rows": "用量明细",
    "site_usage_mix": "用量构成",
    "site_health": "升级后异常台数",
    "site_brand": "品牌名称",
    "site_brand_save": "品牌名称",
}


def name(data):
    if data["op"] == "site_plan":
        return "版本与在线台数" if "connected" in data else "套餐查询"
    return NAMES.get(data["op"], "站点同步")


class Reports:
    def __init__(self):
        self._items = deque()
        self._bytes = self._sequence = 0
        self._lock = threading.Lock()

    def record(self, body):
        # Only invoked after wire validation. Exclude price evidence and channel amounts
        # even from the local administrator's audit view.
        data = json.loads(body)
        op = data["op"]
        if op == wire.HOSTS:
            return
        if op == wire.IDE_MEMBERS:
            data = dict(op=op)  # no membership fingerprints in the activity log
        elif op == wire.EVENTS:
            for row in data.get("rows", []):
                row.pop("proof", None)
        elif op == "site_brand_save" and not self_host_release.on():
            data = dict(op=op, name=data.get("items", {}).get("name"))
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._sequence += 1
            self._items.appendleft(dict(id=self._sequence, at=datetime.now(timezone.utc).isoformat(),
                                        type=op, name=name(data), raw=raw))
            self._bytes += len(raw.encode())
            while len(self._items) > 256 or self._bytes > 4 << 20:
                self._bytes -= len(self._items.pop()["raw"].encode())

    def items(self, cursor=None):
        with self._lock:
            return [item for item in self._items if cursor is None or item["id"] < cursor]

    def groups(self, cursor=None):
        # Group the entire bounded snapshot before pagination so a busy minute
        # cannot be split across two pages. Sequence numbers keep ties stable.
        grouped = {}
        for item in self.items():
            key = item["at"][:16], item["name"]
            if key not in grouped:
                grouped[key] = dict(id=item["id"], at=item["at"], name=item["name"], records=[])
            grouped[key]["records"].append(dict(at=item["at"], raw=item["raw"]))
        return [group for group in grouped.values() if cursor is None or group["id"] < cursor]
