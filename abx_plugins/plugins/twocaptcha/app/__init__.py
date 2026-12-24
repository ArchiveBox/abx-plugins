from django.apps import AppConfig as DjangoAppConfig

from .fixtures import QUERIES, TAG_RULES

RULE_IDS = frozenset(TAG_RULES)
RETRY_TAGS = frozenset(QUERIES)


class AppConfig(DjangoAppConfig):
    name = __name__
    label = "abx_twocaptcha"
