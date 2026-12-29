from allianceauth import hooks
from allianceauth.menu.hooks import MenuItemHook
from allianceauth.services.hooks import UrlHook


class MarketMenu(MenuItemHook):
    def render(self, request):
        if request.user.has_perm("aamazon.basic_access"):
            return super().render(request)
        return ""


@hooks.register("menu_item_hook")
def menu_item():
    return MarketMenu("AAmazon", "fa-solid fa-store", "aamazon:market", navactive=["aamazon:"])


@hooks.register("url_hook")
def url_hook():
    return UrlHook("aamazon.urls", "aamazon", r"^aamazon/")
