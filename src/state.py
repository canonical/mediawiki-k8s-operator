# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""MediaWiki charm state."""

import contextlib
import csv
import dataclasses
import hashlib
import io
import ipaddress
import json
import logging
import os
import re
import typing
from typing import Any, Generator, Literal, Optional, TypeVar, overload
from urllib.parse import urlparse

import ops
from charmlibs.pathops import ContainerPath

# pylint: disable=no-name-in-module
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, ValidationError, field_validator

from exceptions import CharmConfigInvalidError

logger = logging.getLogger(__name__)


class CharmConfig(BaseModel):
    """Configuration schema for the MediaWiki charm, reflecting charmcraft.yaml."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    composer: dict[str, Any] = Field(default_factory=dict)
    ssh_key: Optional[ops.Secret] = Field(None)
    ssh_known_hosts: str = Field("")
    static_assets_git_repo: str = Field("")
    static_assets_git_ref: str = Field("")
    static_assets_git_sparse_checkout: str = Field("")
    tracing_sampling_probability: int = Field(ge=0, le=100, strict=True)
    url_origin: str = Field("")
    oauth_extra_scopes: str = Field("")
    local_settings: str = Field("")
    robots_txt: str = Field("")
    maintenance_script_threads: int = Field(2, ge=1)
    mediawiki_debug_log_groups: list[str] = Field(default_factory=list)
    mediawiki_debug_log: bool = Field(False)
    php_fpm_max_children: int = Field(16, ge=1)
    php_fpm_max_requests: int = Field(500, ge=0)

    @field_validator("composer", mode="before")
    @classmethod
    def validate_composer(cls, v: Any) -> dict[str, Any]:
        """Validate that the composer config is valid JSON and a dictionary."""
        if not isinstance(v, str):
            raise ValueError("Composer configuration must be a string containing a JSON object")

        if not v:
            return {}
        try:
            curr = json.loads(v)
            if not isinstance(curr, dict):
                raise ValueError("Composer configuration must be a JSON object")
            return curr
        except json.JSONDecodeError as e:
            raise ValueError(f"Composer configuration must be a JSON object: {e}")

    @field_validator("url_origin")
    @classmethod
    def validate_url_origin(cls, v: str) -> str:
        """Validate that url_origin is sensible. This is a relatively permissive validation.

        The URL must be protocol-relative or use http:// or https://. It can be an IP address or DNS name and may include a port.
        """
        v = v.strip()

        if not v:
            return ""

        # Require a scheme prefix
        parsed = urlparse(v)
        if not v.startswith("//") and parsed.scheme not in ("http", "https"):
            raise ValueError(
                "url-origin must be protocol relative or specify either http:// or https://"
            )

        if (
            parsed.path
            or parsed.params
            or parsed.query
            or parsed.fragment
            or parsed.username
            or parsed.password
        ):
            raise ValueError("url-origin has unexpected components")

        try:
            hostname = parsed.hostname
            _ = parsed.port  # Accessing the port property will trigger validation
        except ValueError as e:
            raise ValueError("Could not parse url-origin") from e

        if not hostname:
            raise ValueError("Could not parse url-origin")

        try:
            ipaddress.ip_address(hostname)
            return v.strip()
        except ValueError:
            # Might be a DNS name still
            pass
        # Regex adapted from: https://stackoverflow.com/questions/106179/regular-expression-to-match-dns-hostname-or-ip-address
        hostname_regex = re.compile(
            r"^(([a-zA-Z0-9]|[a-zA-Z0-9][a-zA-Z0-9\-]*[a-zA-Z0-9])\.)*([A-Za-z0-9]|[A-Za-z0-9][A-Za-z0-9\-]*[A-Za-z0-9])$"
        )

        if not hostname_regex.match(hostname):
            raise ValueError("url-origin hostname is not valid")

        return v.strip()

    @field_validator("mediawiki_debug_log_groups", mode="before")
    @classmethod
    def validate_mediawiki_debug_log_groups(cls, value: Any) -> list[str]:
        """Parse a CSV list of log groups without checking whether the groups exist."""
        error = "mediawiki-debug-log-groups must be a single CSV record"
        if not isinstance(value, str):
            raise ValueError(error)
        if not value.strip():
            return []
        try:
            records = list(csv.reader(io.StringIO(value), skipinitialspace=True, strict=True))
        except csv.Error as exc:
            raise ValueError(error) from exc
        if len(records) != 1:
            raise ValueError(error)
        return list(dict.fromkeys(group.strip() for group in records[0] if group.strip()))

    @property
    def state_hash(self) -> str:
        """Return a stable fingerprint for the user-controlled Composer and settings inputs."""
        canonical_composer = json.dumps(self.composer, sort_keys=True, separators=(",", ":"))
        fingerprint_input = f"{canonical_composer}\0{self.local_settings}".encode()
        return hashlib.blake2b(fingerprint_input).hexdigest()


class ProxyConfig(BaseModel):
    """Configuration for external access through proxy.

    Attributes:
        http_proxy: The http proxy URL.
        https_proxy: The https proxy URL.
        no_proxy: Comma separated list of hostnames to bypass proxy.
    """

    http_proxy: Optional[HttpUrl]
    https_proxy: Optional[HttpUrl]
    no_proxy: Optional[str]

    @classmethod
    def from_env(cls) -> Optional["ProxyConfig"]:
        """Instantiate ProxyConfig from juju charm environment.

        Returns:
            ProxyConfig if proxy configuration is provided, None otherwise.
        """
        http_proxy = os.environ.get("JUJU_CHARM_HTTP_PROXY")
        https_proxy = os.environ.get("JUJU_CHARM_HTTPS_PROXY")
        no_proxy = os.environ.get("JUJU_CHARM_NO_PROXY")

        if not http_proxy and not https_proxy:
            return None

        return cls(
            http_proxy=typing.cast(HttpUrl, http_proxy) if http_proxy else None,
            https_proxy=typing.cast(HttpUrl, https_proxy) if https_proxy else None,
            no_proxy=no_proxy,
        )

    @property
    def http_proxy_string(self) -> Optional[str]:
        """Http proxy URL as a string, or None if not set."""
        return self._http_url_to_string(self.http_proxy)

    @property
    def https_proxy_string(self) -> Optional[str]:
        """Https proxy URL as a string, or None if not set."""
        return self._http_url_to_string(self.https_proxy)

    @staticmethod
    def _http_url_to_string(http_url: Optional[HttpUrl]) -> Optional[str]:
        """Convert a pydantic HttpUrl to a string, or return None if input is None. This drops everything but the scheme, host, and port (if present)."""
        if http_url is None:
            return None

        out = f"{http_url.scheme}://{http_url.host}"
        if http_url.port:
            out += f":{http_url.port}"
        return out

    @property
    def as_dict(self) -> dict[str, str]:
        """Return the proxy configuration as a dictionary for use in environment variables.

        May set:
        - HTTP_PROXY
        - http_proxy (for libcurl, which ignores uppercase HTTP_PROXY)
        - CGI_HTTP_PROXY (for composer)
        - HTTPS_PROXY
        - NO_PROXY
        """
        out = {}
        if self.http_proxy_string:
            out["HTTP_PROXY"] = self.http_proxy_string
            out["http_proxy"] = self.http_proxy_string
            out["CGI_HTTP_PROXY"] = self.http_proxy_string

        if self.https_proxy_string:
            out["HTTPS_PROXY"] = self.https_proxy_string
        if self.no_proxy:
            out["NO_PROXY"] = self.no_proxy

        return out


@dataclasses.dataclass(frozen=True)
class State:
    """The MediaWiki k8s operator charm state.

    Attributes:
        proxy_config: Proxy configuration.
    """

    proxy_config: Optional[ProxyConfig]

    @classmethod
    def from_charm(cls, _: ops.CharmBase) -> "State":
        """Initialize the state from charm.

        Returns:
            Current state of the charm.

        Raises:
            CharmConfigInvalidError: if invalid state values were encountered.
        """
        try:
            proxy_config = ProxyConfig.from_env()
        except ValidationError as exc:
            logger.error("Invalid juju model proxy configuration, %s", exc)
            raise CharmConfigInvalidError("Invalid model proxy configuration.") from exc

        return cls(
            proxy_config=proxy_config,
        )

    @overload
    def get_proxy_env(self) -> dict[str, str] | None: ...
    @overload
    def get_proxy_env(self, default: dict[str, str]) -> dict[str, str]: ...

    def get_proxy_env(self, default: dict[str, str] | None = None) -> dict[str, str] | None:
        """Return proxy environment variables, or default if no proxy is configured."""
        if self.proxy_config is None:
            return default
        return self.proxy_config.as_dict


_T = TypeVar("_T")

# Generic status shown while reconciliation runs fast steps. Slow steps replace it with
# their own message, and the status manager restores it when such a step finishes.
RECONCILING_STATUS_MESSAGE = "Reconciling charm state"


class StatefulCharmBase(ops.CharmBase):
    """Charm base class with state management."""

    def __init__(self, *args: typing.Any):
        super().__init__(*args)
        self._maintenance_status_stack: list[str] = []

        try:
            self.state = State.from_charm(self)
        except CharmConfigInvalidError as exc:
            self.unit.status = ops.BlockedStatus(exc.msg)
            return

    @contextlib.contextmanager
    def maintenance_status(self, message: str) -> Generator[None, None, None]:
        """Show a maintenance message for the duration of a long-running step.

        Entering the context replaces the unit status with ``message``. Leaving it restores
        the message of the enclosing step, or the generic :data:`RECONCILING_STATUS_MESSAGE`
        at the top level, so a finished step never leaves a stale message on screen.

        The restore only happens if this step's message is still showing. A nested step
        restores its own parent in its own ``finally``, and a status set by something other
        than this manager (for example a ``WaitingStatus`` raised while waiting for the
        leader) is left untouched.

        Args:
            message: The maintenance message to show while the context is active.
        """
        self.unit.status = ops.MaintenanceStatus(message)
        self._maintenance_status_stack.append(message)
        try:
            yield
        finally:
            self._maintenance_status_stack.pop()
            if self.unit.status == ops.MaintenanceStatus(message):
                parent = (
                    self._maintenance_status_stack[-1] if self._maintenance_status_stack else None
                )
                self.unit.status = ops.MaintenanceStatus(parent or RECONCILING_STATUS_MESSAGE)

    def load_charm_config(
        self,
        *args: Any,
        errors: Literal["raise", "blocked"] = "raise",
        **kwargs: Any,
    ) -> CharmConfig:
        """Load the config into an instance of the CharmConfig class.

        Returns:
            An instance of the CharmConfig class with the loaded configuration.
        """
        try:
            return super().load_config(CharmConfig, *args, errors=errors, **kwargs)
        except ValueError as e:
            logger.error("Charm configuration error: %s", e)
            raise CharmConfigInvalidError("Invalid charm configuration.") from e

    def storage_is_ready(self, storage_name: str, mount_path: ContainerPath) -> bool:
        """Check whether a Juju storage is attached and mounted in a container.

        Args:
            storage_name: The name of the storage as declared in charmcraft.yaml.
            mount_path: The path where the storage is expected to be mounted in the container.

        Returns:
            True if the storage is attached, its location is available, and the
            mount path exists in the container.
        """
        if not self.model.storages[storage_name]:
            return False
        try:
            _ = self.model.storages[storage_name][0].location
        except ops.ModelError:
            return False
        return mount_path.exists()
