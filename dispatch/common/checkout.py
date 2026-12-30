"""Literal repository paths shared by submission, lease, checkout and receipt validation."""
import json
import re


def paths(value, *, only=False) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or len(value) > 64 or (only and not value):
        raise ValueError("checkout_only 必须是 1 至 64 个相对路径" if only else "checkout_paths 必须是至多 64 个相对路径")
    result = []
    for raw in value:
        path = raw.removesuffix("/") if isinstance(raw, str) else ""
        if (not path or not path.isprintable() or len(path.encode()) > 512 or path != path.strip()
                or re.search(r"[\x00-\x1f\x7f\\*?\[\]!#:]", path)
                or any(part.lower() in ("", ".", "..", ".git") or part.endswith(" ")
                       for part in path.split("/"))):
            raise ValueError("检出路径必须是仓库内的普通相对路径")
        if path not in result:
            result.append(path)
    return tuple(result)


def additions(value, order):
    """Only the legacy additive option may be specified in the first line of a prompt."""
    if value is None and order.startswith("checkout_paths:"):
        try:
            value = json.loads(order.partition("\n")[0].partition(":")[2])
        except (ValueError, RecursionError):
            raise ValueError("checkout_paths 需要 JSON 路径数组") from None
        if not isinstance(value, list):
            raise ValueError("checkout_paths 需要 JSON 路径数组")
    return paths(value)
