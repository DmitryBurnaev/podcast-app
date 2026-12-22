from litestar import Request, get
from litestar.di import NamedDependency
from litestar.response import Template

from src.modules.views.base import BaseViewController
from src.modules.services.ytdlp_version import get_ytdlp_version_info
from src.settings.app import AppSettings


class AboutController(BaseViewController):

    @get("/about")
    async def get(self, request: Request, settings: NamedDependency[AppSettings]) -> Template:
        """Render the about page."""
        ytdlp = await get_ytdlp_version_info()
        return self.get_response_template(
            template_name="about.html",
            context={
                "title": "About",
                "current": "about",
                "version": settings.app_version,
                "app_release_url": settings.app_release_url,
                "ytdlp": ytdlp,
                "proxy_configured": bool(settings.http_proxy_url),
            },
            request=request,
        )
