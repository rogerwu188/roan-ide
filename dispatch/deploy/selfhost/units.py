"""Separate unit namespace. No cloud units, tunnel, SSH account, sudo rule or release watcher."""
from support import BASE, CLI, CURRENT, SITE, USER


def service(command, extra="", unit="", *, root=False, wanted=""):
    settings = "" if root else f"""User={USER}
Group={USER}
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ReadWritePaths={SITE} {BASE}/requests
"""
    return f"""[Unit]
After=network-online.target
Wants=network-online.target
{unit}
[Service]
WorkingDirectory={CURRENT}
UMask=0077
{settings}ExecStart={command}
{extra}
""" + (f"[Install]\nWantedBy={wanted}\n" if wanted else "")


def render(lang):
    py = f"{CURRENT}/.venv/bin/python"
    setup = f"{py} -I {CURRENT}/deploy/selfhost/onboarding.py"
    boot = "multi-user.target"
    bind = "AmbientCapabilities=CAP_NET_BIND_SERVICE\nCapabilityBoundingSet=CAP_NET_BIND_SERVICE\n"
    ready = f"ConditionPathExists={SITE}/server.env"
    units = {
        "roan-site.service": service(
            f"{py} {CURRENT}/ar.py server",
            f"Environment=AGENT_RUNTIME_ENV_FILE={SITE}/server.env\nEnvironment=AGENT_RUNTIME_SITE_MODE=self\n"
            "Restart=always\nRestartSec=3\nTimeoutStopSec=30", ready, wanted=boot),
        "roan-setup.service": service(
            setup, bind + f"Environment=ROAN_LANGUAGE={lang}\nType=exec",
            f"ConditionPathExists=!{SITE}/server.env\nOnSuccess=roan-site.service roan-https.service", wanted=boot),
        "roan-https.service": service(
            f"/usr/sbin/haproxy -Ws -f {SITE}/haproxy.cfg",
            bind + "Type=notify\nRestart=always\nRestartSec=3\nExecReload=/bin/kill -USR2 $MAINPID",
            ready, wanted=boot),
        "roan-renew.service": service(
            setup + " renew", "Type=oneshot\nExecStartPost=+/usr/bin/systemctl reload roan-https.service", ready),
        "roan-upgrade.path": f"""[Path]
PathExists={BASE}/requests/upgrade
[Install]
WantedBy=multi-user.target
""",
    }
    for name, cmd in (("check", "check"), ("backup", "backup"), ("upgrade", "upgrade --requested")):
        units[f"roan-{name}.service"] = service(f"{CLI} {cmd}", "Type=oneshot\nTimeoutStartSec=1h",
                                                ready + (f"\nConditionPathExists={SITE}/activation.json"
                                                         if name == "check" else ""), root=True)
    for name, calendar in (("backup", "*-*-* 03:00:00"), ("renew", "*-*-* 04,16:00:00"), ("check", "hourly")):
        units[f"roan-{name}.timer"] = f"""[Timer]
OnCalendar={calendar}
RandomizedDelaySec=10m
Persistent=true
[Install]
WantedBy=timers.target
"""
    return units
