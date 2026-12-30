"""Admin rollout for local snapshots. Disabled on new and upgraded databases."""
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, StrictBool, ValidationError

KEY = "local-snapshot:rollout:"
DRAFT = "local-snapshot:project:"


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool
    projects: list[str]

    def allows(self, project):
        return self.enabled and (not self.projects or project in self.projects)


def read(s):
    row = s.db.one("SELECT value FROM meta WHERE key=?", KEY + s.project())
    if row:
        try:
            return Settings.model_validate_json(row["value"])
        except ValidationError:
            pass  # Never enable a feature based on unreadable settings.
    return Settings(enabled=False, projects=[])


def save(s, body):
    with s.db.conn.transaction():
        projects = list(dict.fromkeys(body.projects))
        for key in projects:
            if not key or key != key.strip():
                raise HTTPException(400, {"error_code": "BAD_PROJECT"})
            # Keep exact project keys. Never silently drop an invalid key and enable the whole site.
            s.project_get(key)
        settings = Settings(enabled=body.enabled, projects=projects)
        s.db.run("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", KEY + s.project(), settings.model_dump_json())
    return settings


def require(s, project):
    if not read(s).allows(project):
        raise HTTPException(403, {"error_code": "LOCAL_SNAPSHOT_DISABLED",
                                  "error_msg": "本地项目未开放，请联系管理员。"})


def upload_project(s, body):
    user = s.CUR_USER.get() or s.mcp_app.CURRENT_USER.get()
    key = body.snapshot_project
    # Older single-project clients have no project field on the attachment request.
    if key is None and (user or {}).get("via") == "client":
        key = s.key_project(user)
    require(s, key)
    s.require_submitter(user)
    if key is not None:
        if not key or key != key.strip():
            raise HTTPException(400, {"error_code": "BAD_PROJECT"})
        s.check_order_project(user, key)
        s.project_allowed(user, key)
        s.project_open(key)
    return key


def check_draft(s, aid, project):
    scope = s.db.one("SELECT value FROM meta WHERE key=?", DRAFT + aid)
    if scope and scope["value"] and scope["value"] != project:
        raise HTTPException(403, {"error_code": "PROJECT_MISMATCH", "error_msg": "请为当前项目重新上传快照。"})
