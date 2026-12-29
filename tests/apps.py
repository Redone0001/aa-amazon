from unittest.mock import patch

from allianceauth.apps import AllianceAuthConfig
from allianceauth.authentication.apps import AuthenticationConfig


class LocalAA(AllianceAuthConfig):
    def ready(self):
        # The SQLite fixture does not have production Redis or MariaDB services.
        pass


class LocalAuthentication(AuthenticationConfig):
    def ready(self):
        from allianceauth.authentication.task_statistics.helpers import _RedisStub

        with patch(
            "allianceauth.authentication.task_statistics.helpers.get_redis_client_or_stub",
            return_value=_RedisStub(),
        ):
            super().ready()
