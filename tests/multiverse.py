from aadiscordmultiverse.apps import DiscordMultiVerseServiceConfig


class LocalMultiverse(DiscordMultiVerseServiceConfig):
    def ready(self):
        # The real startup registers live guild services and expects Redis.
        pass
