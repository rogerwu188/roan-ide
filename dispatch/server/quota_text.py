"""Subscription quota wording shared by current displays and recorded task history."""
import re


WINDOWS = {"5h": "5 小时额度已满", "7d": "本周额度已满"}
# A receipt keeps its original reason even after subsequent probes or a reset.
NOTICE = re.compile(r"(?:" + "|".join(WINDOWS.values()) +
                    r")，(?:恢复时间未知|(?:\d+ 月 \d+ 日 )?\d\d:\d\d UTC 恢复)"
                    r"|额度已用完(?:，预计 \d{4}-\d\d-\d\d \d\d:\d\d UTC 恢复|（\d\d:\d\d UTC 重置）)")


def label(usage: dict, current: str, fallback: str) -> str:
    """Use the window labels from usage_view and only the server's confirmed recovery estimate."""
    if usage.get("source") != "auto":
        return fallback
    windows = usage.get("windows") or []
    if not windows and usage.get("window_label"):
        windows = [dict(usage["auto"], label=usage["window_label"])]
    # pct is the percentage left. Reserves, model limits and paid overage are not full plan windows.
    exhausted = (w for w in windows if w.get("label") in WINDOWS and w.get("pct") == 0
                 and (not w.get("reset") or w["reset"] > current))
    last = max(exhausted, key=lambda w: w.get("reset") or "", default=None)
    if not last:
        return fallback
    reason = WINDOWS[last["label"]]
    at = usage.get("quota_recovery_at")
    if not at:
        when = "，恢复时间未知"
    elif at[:10] == current[:10]:
        when = f"，{at[11:16]} UTC 恢复"
    else:
        when = f"，{int(at[5:7])} 月 {int(at[8:10])} 日 {at[11:16]} UTC 恢复"
    return reason + when
