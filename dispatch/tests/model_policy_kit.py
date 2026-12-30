"""tick models in a test site the way an administrator does, on top of what is ticked already."""


def tick(s, kind, *names, **change):
    g = s.model_policy.group(s, kind) or {"models": [], "default": None, "backup": None}
    fields = {"default": g["default"], "backup": g["backup"]} | change
    named = [m for m in (*g["models"], *names, fields["default"], fields["backup"]) if m]
    s.model_policy.change(s, "test", kind, named=named, **fields)
