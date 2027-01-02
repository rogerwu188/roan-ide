def customer_routes(app):
    """Only an explicit administrator action can switch a local installation to the site link."""
    from fastapi import Body, Depends, HTTPException
    from common import config
    from server import site_link_client

    @app.app.post("/v1/settings/self-site/connect", dependencies=[Depends(app.admin_auth)])
    def connect(code: str = Body(embed=True, max_length=512)):
        if not config.standalone():
            raise HTTPException(404)
        try:
            site_link_client.connect(app.PRIMARY_HOST, code.strip())
        except (OSError, ValueError, KeyError, TypeError):
            raise HTTPException(400, {"error_code": "ACTIVATION_FAILED"}) from None
        # The service manager starts a new process with the new environment.
        if app.http_server is not None:
            app.http_server.should_exit = True
        return {"ok": True}
