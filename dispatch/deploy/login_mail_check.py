"""AR-LOGIN-EMAIL: send ONE test mail through SES with the scheduler's own mail settings, before go-live.

  ./.venv/bin/python deploy/login_mail_check.py you@example.com   (from the checkout)

Reads the same configuration as the server (AGENT_RUNTIME_SES_* / AGENT_RUNTIME_MAIL_FROM, credentials from
~/.config/agent-runtime/ses.env). Prints OK + SES's message id, or FAIL + the error code. Never prints a
key. In the SES sandbox the recipient must be a verified address."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from common import config  # noqa: E402
from server import mailer  # noqa: E402

config.load_env()
if len(sys.argv) != 2 or "@" not in sys.argv[1]:
    sys.exit("usage: login_mail_check.py <recipient email>")
s = mailer.settings()
print(f"SES region {s['region']}, from {s['from']}, credentials file {'present' if s['creds'].is_file() else 'MISSING'}")
try:
    mid = mailer.send(sys.argv[1], "测试邮件 · " + mailer.BRAND,
                      "这是调度中心发信测试。收到这封邮件说明登录验证码可以正常送达。\n\n— " + mailer.BRAND)
except mailer.MailError as e:
    sys.exit(f"FAIL {e.code}: {e}")
print(f"OK sent to {mailer.mask(sys.argv[1])}, message id {mid}")
