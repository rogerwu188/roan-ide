"""`outputs_note`: what became of an order's output files, in counts and one sentence. Written by the worker, by the
server for a worker that does not know the field, and brought up to date when a file is recovered later.

{packed: files put into the archive, archive: its name or None, archive_uploaded: bool,
 not_uploaded: files that did not reach the server, text,
 uploading: only when there are any, files the worker still sends in the background, not counted in not_uploaded}.
It never decides whether the order succeeded."""
from typing import Optional


def build(packed: int = 0, archive: Optional[str] = None, archive_uploaded: bool = False,
          not_uploaded: int = 0, uploading: int = 0) -> Optional[dict]:
    """None when there is nothing to say: every file went up on its own."""
    if not packed and not not_uploaded and not uploading:
        return None
    said = []
    if packed and archive_uploaded:
        said.append(f"其余 {packed} 个输出文件已打包为「{archive}」")
    if not_uploaded:
        said.append(f"{not_uploaded} 个输出文件未上传")
    if uploading:
        said.append(f"{uploading} 个输出文件上传中，传完自动补到此任务")
    note = {"packed": packed, "archive": archive, "archive_uploaded": archive_uploaded,
            "not_uploaded": not_uploaded, "text": "；".join(said)}
    if uploading:
        note["uploading"] = uploading
    return note


def read(value) -> Optional[dict]:
    """A note off the wire, rebuilt from its checked counts; None when it is absent or malformed."""
    if not isinstance(value, dict):
        return None
    packed, missing, archive = value.get("packed", 0), value.get("not_uploaded", 0), value.get("archive")
    uploading = value.get("uploading", 0)
    if any(type(n) is not int or not 0 <= n < 10**6 for n in (packed, missing, uploading)):
        return None
    if not isinstance(archive, str) or not archive or len(archive) > 120:
        packed, archive = 0, None
    note = build(packed, archive, bool(archive) and value.get("archive_uploaded") is True, missing, uploading)
    reasons = value.get("reasons")
    return explain(note, reasons, value.get("station")) if isinstance(reasons, list) else note


def recovered(note: Optional[dict], name: str, last: bool) -> Optional[dict]:
    """The note after `name` reached the server late; last: nothing of this run is missing any more."""
    note = read(note)
    if not note:
        return None
    archive = bool(note["archive"]) and name == note["archive"] and not note["archive_uploaded"]
    left = 0 if last else max(1, note["not_uploaded"] - (note["packed"] if archive else 1))
    return build(note["packed"], note["archive"], note["archive_uploaded"] or archive, left,
                 note.get("uploading", 0))


def mentioned(text):
    """A reply pointing into outputs/ cannot count as a delivery by itself."""
    import re
    return isinstance(text, str) and bool(re.search(r"(?<![A-Za-z0-9_.-])outputs/[^\s`'\">，。；]+", text))


def describe(payload):
    name = payload.get("name") or "输出文件"
    if payload.get("folder"):
        name += " 文件夹"
    size = payload.get("size")
    if size and size >= 1 << 20:
        name += f" {size / (1 << 30):.1f} GB" if size >= 1 << 30 else f" {size / (1 << 20):.1f} MB"
    why = payload.get("skipped")
    reason = {"too large": "超过上限", "not a readable regular file": "没有权限或无法读取",
              "contains this worker's credential": "含工位凭据，已排除"}.get(why, why)
    return f"{name}，{reason or '上传被拒或连接中断'}"


def explain(note, reasons, station):
    if not note or not note["not_uploaded"]:
        return note
    reasons = [r[:240] for r in reasons if isinstance(r, str) and r.strip()][:3]
    if reasons:
        note["reasons"] = reasons
        note["station"] = str(station or "原工位")[:80]
        note["text"] += "。" + "；".join(reasons) + "。请在 " + note["station"] + " 的本机目录核对"
    return note
