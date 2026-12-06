from .base import ProviderError, BaseProvider
from .meta import MetaProvider
from .taqnyat import TaqnyatProvider

PROVIDERS = {
    'meta': MetaProvider,
    'taqnyat': TaqnyatProvider,
}


def get_provider(account):
    """Return the provider implementation configured on ``account``."""
    account.ensure_one()
    return PROVIDERS[account.provider](account)
