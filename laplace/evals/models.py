"""Benchmark only the administrator's connected providers, never the process defaults."""

import os
import re

from laplace.accounts import Accounts
from laplace.llm.base import LLMProvider, get_provider
from laplace.llm.chatgpt_auth import ChatGPTError, ChatGPTStore
from laplace.llm.chatgpt_provider import ChatGPTProvider
from laplace.settings_store import SettingsStore, SettingsStoreError


class _PlanStore(ChatGPTStore):
    """Only the subprocess's synchronous token refresh can see the vault binding."""

    def __init__(self):
        super().__init__(os.environ['LAPLACE_CHATGPT_DIR'])
        self.root = os.environ['LAPLACE_ACCOUNTS_DIR']

    def access_token(self, account: str, *, timeout: float = 10) -> str:
        if 'LAPLACE_ACCOUNTS_DIR' in os.environ:
            return super().access_token(account, timeout=timeout)
        os.environ['LAPLACE_ACCOUNTS_DIR'] = self.root
        try:
            return super().access_token(account, timeout=timeout)
        finally:
            del os.environ['LAPLACE_ACCOUNTS_DIR']


def _plan_models(snapshot: dict, *, discover: bool) -> set[str]:
    account = snapshot['chatgpt_account']
    admin = Accounts().get(1)
    if not account or not admin.telegram_id or admin.telegram_id != snapshot['chatgpt_owner']:
        return set()
    store = ChatGPTStore(os.environ['LAPLACE_CHATGPT_DIR'])
    if not any(p['id'] == account and p['connected'] for p in store.accounts()):
        return set()
    available = {snapshot['chatgpt_model']}
    if discover:
        try:
            available.update(slug for slug in store.models(account)
                             if re.fullmatch(r'[a-zA-Z0-9._:/-]{1,128}', slug))
        except ChatGPTError:
            # The saved route is independent of the model directory endpoint.
            pass
    return available


def display_name(selection: str) -> str:
    """Separate a release date from the version number in preset labels."""
    return re.sub(r'-(\d{4}-\d{2}-\d{2})$', r' · \1', selection)


def choices(*, discover: bool = False) -> dict[str, str]:
    options = {'mock': 'Mô phỏng · Không dùng token'}
    try:
        snapshot = SettingsStore.for_agent(os.environ['LAPLACE_AI_CONFIG_DIR']).snapshot()
        for item in snapshot['providers']:
            if item['has_key']:
                for model in item['models']:
                    key = f"{item['name']}:{model}"
                    options[key] = f"{item['label']} · {display_name(model)}"
        for slug in sorted(_plan_models(snapshot, discover=discover)):
            options[f'chatgpt:{slug}'] = f'ChatGPT · {display_name(slug)}'
    except (KeyError, ChatGPTError, SettingsStoreError, OSError):
        # A broken connection must not prevent offline runs or reading old reports.
        pass
    return options


def prepare(selection: str) -> tuple[LLMProvider | None, int]:
    if selection == 'mock':
        return None, 0
    store = SettingsStore.for_agent(os.environ['LAPLACE_AI_CONFIG_DIR'])
    name, _, model = selection.partition(':')
    if name == 'chatgpt':
        snapshot = store.snapshot()
        if model not in _plan_models(snapshot, discover=model != snapshot['chatgpt_model']):
            raise ValueError('Disconnected plan')
        provider = ChatGPTProvider(_PlanStore(), snapshot['chatgpt_account'], model)
        return provider, snapshot['max_completion_tokens']
    settings = store.benchmark_settings(name, model)
    return get_provider(name, settings=settings), settings.llm_max_completion_tokens
