"""Secret-free settings projections, atomic dotenv updates and agent configuration."""

import hashlib
import hmac
import io
import os
import re
import secrets
import stat
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path

from dotenv.parser import Binding, parse_stream
from dotenv.variables import Variable, parse_variables

from laplace import config, vault
from laplace.accounts import configured
from laplace.llm.presets import PRESETS

_PROVIDER = "LAPLACE_LLM_PROVIDER"
_MODEL = "LAPLACE_LLM_MODEL"
_MAX_TOKENS = "LAPLACE_LLM_MAX_COMPLETION_TOKENS"
_TOKEN_TARGET = "LAPLACE_LLM_MONTHLY_TOKEN_TARGET"
_TELEGRAM = "LAPLACE_TELEGRAM_BOT_TOKEN"
_LLM_FIELDS = (_PROVIDER, _MODEL, _MAX_TOKENS, *(preset.env_key for preset in PRESETS.values()))
_ACCOUNT = "LAPLACE_CHATGPT_ACCOUNT"
_OWNER = "LAPLACE_CHATGPT_OWNER"
_PLAN_MODEL = "LAPLACE_CHATGPT_MODEL"
_PLAN_SCOPE = "LAPLACE_CHATGPT_SCOPE"
_PLAN_FIELDS = (_ACCOUNT, _OWNER, _PLAN_MODEL, _PLAN_SCOPE)
_AGENT_FIELDS = (*_LLM_FIELDS, _TOKEN_TARGET, *_PLAN_FIELDS)
_MANAGED = frozenset((*_LLM_FIELDS, _TELEGRAM))
_MAX_FILE_BYTES = 1024 * 1024
_MAX_VALUE_BYTES = 8192
_REVISION_KEY = secrets.token_bytes(32)
_LOCKS: dict[Path, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()
_ASSIGNMENT = re.compile(r"\A\s*(?:export[^\S\r\n]+)?(?:'[^']+'|[^=#\s]+)[^\S\r\n]*=[^\S\r\n]*")
_QUOTED_VALUE = re.compile(r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"", re.DOTALL)
_MESSAGES = {
    "stale": "The settings file changed. Reload the page before saving.",
    "overridden": "Process environment overrides this section. Remove the override at its source.",
    "invalid": "Invalid settings or ambiguous dotenv file. Check the local configuration.",
    "io": "The settings file could not be accessed or saved safely.",
}


class SettingsStoreError(Exception):
    """A stable error code and a message containing no user/file/OS values."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(_MESSAGES.get(code, "Settings could not be saved safely."))


def _validate_value(value: str) -> None:
    if not isinstance(value, str):
        raise SettingsStoreError("invalid")
    try:
        valid = len(value.encode("utf-8")) <= _MAX_VALUE_BYTES
    except UnicodeError:
        valid = False
    if not valid or any(char in value for char in ("\r", "\n", "\0")):
        raise SettingsStoreError("invalid")
    # Reject interpolation in either consumer: python-dotenv expands ${...},
    # while Compose also expands $NAME and collapses $$.
    if re.search(r"\$[$A-Za-z_{]", value) or any(
        isinstance(atom, Variable) for atom in parse_variables(value)
    ):
        raise SettingsStoreError("invalid")


def _checked_cap(value: int) -> int:
    if type(value) is not int or not 1 <= value <= config.MAX_COMPLETION_TOKENS:
        raise SettingsStoreError("invalid")
    return value


def _read_cap(values: Mapping[str, str]) -> int:
    raw = values.get(_MAX_TOKENS)
    if raw is None:
        return config.DEFAULT_COMPLETION_TOKENS
    if not re.fullmatch(r"[0-9]{1,4}", raw):
        raise SettingsStoreError("invalid")
    return _checked_cap(int(raw))


def _plan(values: Mapping[str, str]) -> dict:
    account, owner, model, scope = (values.get(field, "") for field in _PLAN_FIELDS)
    if scope not in {"", "private", "owner"}:
        raise SettingsStoreError("invalid")
    if any((account, owner, model)) and not (
        re.fullmatch(r"[a-f0-9]{32}", account)
        and re.fullmatch(r"[1-9][0-9]{0,15}", owner)
        and re.fullmatch(r"[A-Za-z0-9._:/-]{1,128}", model)
    ):
        raise SettingsStoreError("invalid")
    return {
        "chatgpt_account": account, "chatgpt_owner": int(owner or 0),
        "chatgpt_model": model, "chatgpt_scope": scope or "private",
    }


def _serialize(value: str) -> str:
    _validate_value(value)
    # Both consumers decode escaped backslashes only consistently in double quotes.
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _replace_value(binding: Binding, value: str) -> str:
    original = binding.original.string
    match = _ASSIGNMENT.match(original)
    if match is None:
        raise SettingsStoreError("invalid")
    rest = original[match.end():]
    if rest.startswith(("'", '"')):
        quoted = _QUOTED_VALUE.match(rest)
        if quoted is None:
            raise SettingsStoreError("invalid")
        end = quoted.end()
    else:
        comment = re.search(r"[^\S\r\n]+#|[\r\n]", rest)
        end = comment.start() if comment else len(rest)
        end = len(rest[:end].rstrip())
    return original[:match.end()] + _serialize(value) + rest[end:]


class SettingsStore:
    """Edit only registry-backed LLM fields and the Telegram token.

    Writes cooperate across store instances in this process. External changes
    are checked again before replace, but unrelated processes must not write
    concurrently: this is not a cross-process locking protocol.
    """

    def __init__(
        self, path: Path | None = None, environ: Mapping[str, str] | None = None,
        *, _agent_only: bool = False,
    ):
        self._agent_only = _agent_only
        target = Path(path) if path is not None else config._ENV_FILE
        try:
            self.path = target.parent.resolve() / target.name
        except (OSError, RuntimeError):
            raise SettingsStoreError("io") from None
        self.environ = os.environ if environ is None else environ
        with _LOCKS_GUARD:
            self._lock = _LOCKS.setdefault(self.path, threading.RLock())

    @classmethod
    def for_agent(cls, directory: str | Path) -> "SettingsStore":
        """Use the dedicated AI file, not the viewer's or bot's LLM environment."""
        if not directory:
            raise SettingsStoreError("invalid")
        return cls(Path(directory) / "agent.env", environ={}, _agent_only=True)

    def _read(self) -> tuple[str, list[Binding], dict[str, str], str]:
        try:
            try:
                before = self.path.lstat()
            except FileNotFoundError:
                raw, identity = b"", b"missing"
            else:
                if not stat.S_ISREG(before.st_mode):
                    raise SettingsStoreError("io")
                encrypted = self._agent_only and configured()
                limit = _MAX_FILE_BYTES + (vault.OVERHEAD if encrypted else 0)
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                with os.fdopen(os.open(self.path, flags), "rb") as stream:
                    opened = os.fstat(stream.fileno())
                    if not stat.S_ISREG(opened.st_mode) or (
                        before.st_dev, before.st_ino
                    ) != (opened.st_dev, opened.st_ino):
                        raise SettingsStoreError("io")
                    raw = stream.read(limit + 1)
                    after = os.fstat(stream.fileno())
                if len(raw) > limit:
                    raise SettingsStoreError("invalid")
                if (opened.st_mtime_ns, opened.st_ctime_ns, opened.st_size) != (
                    after.st_mtime_ns, after.st_ctime_ns, after.st_size
                ):
                    raise SettingsStoreError("stale")
                identity = repr((after.st_dev, after.st_ino, after.st_mtime_ns,
                                 after.st_ctime_ns, after.st_mode, after.st_size)).encode("ascii")
                if encrypted:
                    raw = vault.decrypt(self.path, raw)
            text = raw.decode("utf-8")
        except (OSError, UnicodeError):
            raise SettingsStoreError("io") from None
        if "\0" in text:
            raise SettingsStoreError("invalid")
        # The parser removes a UTF-8 BOM. Preserve it explicitly on merge.
        bindings = list(parse_stream(io.StringIO(text)))
        values: dict[str, str] = {}
        seen: set[str] = set()
        for binding in bindings:
            if binding.error:
                raise SettingsStoreError("invalid")
            if binding.key is None:
                continue
            canonical = binding.key.upper()
            if self._agent_only and canonical not in _AGENT_FIELDS:
                continue
            if canonical in seen:
                raise SettingsStoreError("invalid")
            seen.add(canonical)
            if canonical in _MANAGED or (self._agent_only and canonical in _AGENT_FIELDS):
                if binding.value is None:
                    raise SettingsStoreError("invalid")
                _validate_value(binding.value)
                values[canonical] = binding.value
        revision = hmac.new(_REVISION_KEY, identity + b"\0" + raw, hashlib.sha256).hexdigest()
        return text, bindings, values, revision

    def llm_secrets(self) -> tuple[str, ...]:
        """Include inactive credentials in redaction, never in the viewer snapshot."""
        with self._lock:
            _, _, values, _ = self._read()
        return tuple(values[p.env_key] for p in PRESETS.values() if values.get(p.env_key))

    def benchmark_settings(self, provider: str, model: str) -> config.Settings:
        """Select an available model for an isolated run, without changing the bot."""
        preset = PRESETS.get(provider)
        if not self._agent_only or not preset or model not in preset.pricing:
            raise SettingsStoreError("invalid")
        with self._lock:
            _, _, values, _ = self._read()
        key = values.get(preset.env_key, "")
        if not key.strip():
            raise SettingsStoreError("invalid")
        return config.Settings(
            _env_file=None, llm_provider=provider, llm_model=model,
            llm_max_completion_tokens=_read_cap(values), **{preset.settings_field: key},
        )

    def agent_settings(self, base: config.Settings) -> config.Settings:
        """Read one revision. Never fall back to process keys or import arbitrary fields."""
        with self._lock:
            _, _, values, _ = self._read()
        provider = values.get(_PROVIDER)
        model = values.get(_MODEL, "")
        plan = _plan(values)
        keys = {preset.settings_field: "" for preset in PRESETS.values()}
        if provider in PRESETS:
            preset = PRESETS[provider]
            model = model or preset.default_model
            key = values.get(preset.env_key, "")
            if model not in preset.pricing or not key.strip():
                raise SettingsStoreError("invalid")
            keys[preset.settings_field] = key
        elif provider is None and plan["chatgpt_account"] and not model and configured():
            # Only an authorized ChatGPT route can run; no generic provider fallback.
            provider = ""
        elif provider != "mock" or model:
            raise SettingsStoreError("invalid")
        return base.model_copy(update={
            "llm_provider": provider, "llm_model": model,
            "llm_max_completion_tokens": _read_cap(values), **keys, **plan,
        })

    def _overrides(self, fields: tuple[str, ...]) -> list[str]:
        inherited = {key.upper() for key in self.environ}
        return [key for key in fields if key in inherited]

    def snapshot(self) -> dict:
        with self._lock:
            _, _, values, revision = self._read()
            provider = values.get(_PROVIDER, "mock")
            if self._agent_only and configured() and _PROVIDER not in values:
                provider = ""
            elif provider not in PRESETS and provider != "mock":
                provider = "invalid"
            model = ""
            if provider in PRESETS:
                preset = PRESETS[provider]
                candidate = values.get(_MODEL, "") or preset.default_model
                if candidate in preset.pricing:
                    model = candidate
            providers = [{
                "name": "mock", "label": "Mock (offline)", "models": [],
                "default_model": "", "has_key": False,
            }]
            providers.extend({
                "name": preset.name, "label": preset.label, "models": list(preset.pricing),
                "default_model": preset.default_model, "has_key": bool(values.get(preset.env_key)),
            } for preset in PRESETS.values())
            target = values.get(_TOKEN_TARGET, "")
            if target and not re.fullmatch(r"[1-9][0-9]{0,11}", target):
                raise SettingsStoreError("invalid")
            return {
                "revision": revision, "provider": provider, "model": model,
                **_plan(values),
                "max_completion_tokens": _read_cap(values),
                "monthly_token_target": int(target) if target else None,
                "providers": providers, "telegram_configured": bool(values.get(_TELEGRAM)),
                "llm_overrides": self._overrides(_LLM_FIELDS),
                "telegram_overrides": self._overrides((_TELEGRAM,)),
            }

    def save_chatgpt(
        self, *, revision: str, account: str, owner: int, model: str, scope: str = "private",
    ) -> None:
        """Change the personal route, never the default provider or any credentials."""
        if not self._agent_only:
            raise SettingsStoreError("invalid")
        updates = {_ACCOUNT: account, _OWNER: str(owner) if owner else "", _PLAN_MODEL: model}
        updates[_PLAN_SCOPE] = scope if account else ""
        _plan(updates)
        with self._lock:
            text, bindings, _ = self._prepare(revision, _PLAN_FIELDS)
            self._save(text, bindings, updates, revision)

    def save_llm(
        self, *, revision: str, provider: str, model: str, api_key: str,
        max_completion_tokens: int | None = None,
        monthly_token_target: str | None = None,
    ) -> None:
        _validate_value(provider)
        _validate_value(model)
        _validate_value(api_key)
        if provider != "mock" and provider not in PRESETS:
            raise SettingsStoreError("invalid")
        if (provider == "mock" and model) or (
            provider in PRESETS and model not in PRESETS[provider].pricing
        ):
            raise SettingsStoreError("invalid")
        with self._lock:
            text, bindings, values = self._prepare(revision, _LLM_FIELDS)
            updates = {_PROVIDER: provider, _MODEL: model}
            if max_completion_tokens is not None:
                updates[_MAX_TOKENS] = str(_checked_cap(max_completion_tokens))
            if monthly_token_target is not None:
                if not self._agent_only or not re.fullmatch(
                    r"(?:[1-9][0-9]{0,11})?", monthly_token_target
                ):
                    raise SettingsStoreError("invalid")
                updates[_TOKEN_TARGET] = monthly_token_target
            if provider != "mock":
                key_field = PRESETS[provider].env_key
                key = api_key or values.get(key_field, "")
                if not key.strip():
                    raise SettingsStoreError("invalid")
                if api_key:
                    updates[key_field] = api_key
            self._save(text, bindings, updates, revision)

    def save_telegram(self, *, revision: str, token: str) -> None:
        if self._agent_only:
            raise SettingsStoreError("invalid")
        _validate_value(token)
        with self._lock:
            text, bindings, values = self._prepare(revision, (_TELEGRAM,))
            if not token and not values.get(_TELEGRAM):
                raise SettingsStoreError("invalid")
            self._save(text, bindings, {_TELEGRAM: token or values[_TELEGRAM]}, revision)

    def _prepare(
        self, revision: str, fields: tuple[str, ...],
    ) -> tuple[str, list[Binding], dict[str, str]]:
        text, bindings, values, current = self._read()
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision):
            raise SettingsStoreError("stale")
        if not hmac.compare_digest(revision, current):
            raise SettingsStoreError("stale")
        if self._overrides(fields):
            raise SettingsStoreError("overridden")
        return text, bindings, values

    def _save(
        self, text: str, bindings: list[Binding], updates: dict[str, str], revision: str,
    ) -> None:
        remaining = dict(updates)
        parts = ["\ufeff"] if text.startswith("\ufeff") else []
        for binding in bindings:
            key = binding.key.upper() if binding.key is not None else None
            if key in remaining:
                parts.append(_replace_value(binding, remaining.pop(key)))
            else:
                parts.append(binding.original.string)
        merged = "".join(parts)
        newline = "\r\n" if "\r\n" in text else "\n"
        for key, value in remaining.items():
            if merged and not merged.endswith(("\n", "\r")):
                merged += newline
            merged += f"{key}={_serialize(value)}{newline}"
        try:
            encoded = merged.encode("utf-8")
            if len(encoded) > _MAX_FILE_BYTES:
                raise SettingsStoreError("invalid")
            if self._agent_only and configured():
                encoded = vault.encrypt(self.path, encoded)
            temporary = None
            try:
                fd, temporary = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=self.path.parent)
                with os.fdopen(fd, "wb") as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(encoded)
                    stream.flush()
                    os.fsync(stream.fileno())
                if not hmac.compare_digest(self._read()[3], revision):
                    raise SettingsStoreError("stale")
                os.replace(temporary, self.path)
                temporary = None
            finally:
                if temporary is not None:
                    os.unlink(temporary)
        except (OSError, UnicodeError):
            raise SettingsStoreError("io") from None
