from django.apps import AppConfig as DjangoAppConfig

from .fixtures import PK

RULE_IDS = frozenset({PK})


class AppConfig(DjangoAppConfig):
    name = __name__
    label = "abx_whosampled"
