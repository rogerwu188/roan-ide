"""Shared validation at both ends of the mirror queue. Standard library only."""
import re

RESERVED = {"main", "www", "admin", "api", "agents", "ide", "mail", "smtp", "cdn", "static",
            "assets", "auth", "login", "status", "install", "mcp", "localhost"}
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
DOMAIN = re.compile(rf"(?:{LABEL}\.)+[a-z]{{2,63}}")
ID = re.compile("[0-9a-f]{32}")


def admin_email(value):
    local, _, domain = value.partition("@")
    if (len(value) > 254 or not re.fullmatch(r"[a-zA-Z0-9_%+.-]{1,64}", local)
            or local.startswith(".") or local.endswith(".") or ".." in local
            or not domain.isascii() or not DOMAIN.fullmatch(domain.lower())):
        raise ValueError("首位管理员邮箱格式不正确")
    return value.lower()
