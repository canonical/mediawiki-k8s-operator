# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Functions for managing and interacting with the primary MediaWiki workload/container."""

import logging
import secrets
import time
from typing import TYPE_CHECKING, Optional

import ops
from charmlibs.pathops import ContainerPath
from ops import pebble

import utils
from egress import ProxyRouteResolver, TunnelServiceRegistry
from exceptions import (
    MediaWikiBlockedStatusException,
    MediaWikiInstallError,
    MediaWikiUnknownOperationModeError,
    MediaWikiWaitingStatusException,
)
from log_redaction import register_secrets
from mediawiki import constants
from mediawiki._base import _MediaWikiBase
from mediawiki._cache import _CacheMixin
from mediawiki._composer import _ComposerMixin
from mediawiki._database import _DatabaseMixin
from mediawiki._settings import _SettingsMixin
from mediawiki._tls import _TlsMixin
from mediawiki_peers import (
    MediaWikiPeers,
    MediaWikiPeerState,
)
from relations.auth import OAuth, Saml
from relations.certificate_transfer import CertificateTransfer
from relations.database import Database
from relations.metrics import Metrics
from relations.s3 import S3
from relations.smtp import Smtp
from relations.tls import Tls
from relations.tracing import Tracing
from relations.valkey import Valkey
from shellbox import Shellbox
from state import CharmConfig, StatefulCharmBase
from types_ import OperationMode

if TYPE_CHECKING:
    from types_ import CommandExecResult

logger = logging.getLogger(__name__)


class MediaWiki(
    _ComposerMixin,
    _DatabaseMixin,
    _CacheMixin,
    _SettingsMixin,
    _TlsMixin,
    _MediaWikiBase,
):
    """Class to manage MediaWiki."""

    CONTAINER_NAME = "mediawiki"
    _SERVICE_NAME = "mediawiki"
    _PHP_FPM_SERVICE_NAME = "php-fpm"
    _PHP_FPM_COMMAND = "/usr/local/bin/mediawiki-php-fpm"
    _LOGROTATE_SERVICE_NAME = "logrotate"
    _APACHE_EXPORTER_SERVICE_NAME = "apache-exporter"
    _STATSD_EXPORTER_SERVICE_NAME = "statsd-exporter"
    _JOB_SERVICES = constants.JOB_SERVICES
    _APACHE_EXPORTER_PORT = 9117
    _APACHE_STATUS_PORT = 8090
    _FRESHCLAM_SERVICE_NAME = "freshclam"
    _CLAMD_SERVICE_NAME = "clamd"
    _MEDIAWIKI_API_READY_CHECK = "mediawiki-api-ready"
    _PHP_FPM_READY_CHECK = "php-fpm-ready"
    _STATSD_EXPORTER_CHECK = "statsd-exporter-up"
    _PHP_FPM_STATUS_PORT = 8091
    _MEDIAWIKI_CHECKS = (_MEDIAWIKI_API_READY_CHECK, _PHP_FPM_READY_CHECK)
    _SMTP_PROXY_SERVICE_NAME = "smtp-proxy"
    _SMTP_PROXY_PORT = 8125

    def __init__(
        self,
        charm: StatefulCharmBase,
        database: Database,
        oauth: OAuth,
        saml: Saml,
        valkey: Valkey,
        s3: S3,
        smtp: Smtp,
        peers: MediaWikiPeers,
        tls: Tls,
        certificate_transfer: CertificateTransfer,
        shellbox: Shellbox,
        tracing: Tracing,
        metrics: Metrics,
    ):
        super().__init__(charm.unit.get_container(self.CONTAINER_NAME))
        self._charm = charm
        self._database = database
        self._oauth = oauth
        self._saml = saml
        self._valkey = valkey
        self._s3 = s3
        self._smtp = smtp
        self._peers = peers
        self._tls = tls
        self._tunnel_services = TunnelServiceRegistry(ProxyRouteResolver(charm.state.proxy_config))
        self._certificate_transfer = certificate_transfer
        self._shellbox = shellbox
        self._tracing = tracing
        self._metrics = metrics

    @classmethod
    def metrics_scrape_jobs(cls) -> list[dict]:
        """Return the Prometheus scrape jobs for the MediaWiki container's exporters.

        Returns:
            A list of scrape job definitions to be advertised to Prometheus.
        """
        return [
            {
                "job_name": "mediawiki_stats",
                "metrics_path": "/metrics",
                "static_configs": [
                    {
                        "targets": [f"*:{constants.STATSD_EXPORTER_PORT}"],
                        "labels": {"container": cls.CONTAINER_NAME},
                    }
                ],
            },
            {
                "job_name": "mediawiki_apache_exporter",
                "static_configs": [
                    {
                        "targets": [f"*:{cls._APACHE_EXPORTER_PORT}"],
                        "labels": {"container": cls.CONTAINER_NAME},
                    }
                ],
            },
            {
                "job_name": "mediawiki_php_fpm",
                "metrics_path": "/php-fpm-status",
                "params": {"openmetrics": [""]},
                "static_configs": [
                    {
                        "targets": [f"*:{cls._PHP_FPM_STATUS_PORT}"],
                        "labels": {"container": cls.CONTAINER_NAME},
                    }
                ],
            },
        ]

    @property
    def _logs_path(self) -> ContainerPath:
        """The MediaWiki logs directory."""
        return ContainerPath(constants.LOGS_PATH, container=self._container)

    @property
    def _robots_txt_path(self) -> ContainerPath:
        """The robots.txt file served from the webroot."""
        return ContainerPath(constants.ROBOTS_TXT_PATH, container=self._container)

    @property
    def _webroot_owner_ssh_key(self) -> ContainerPath:
        """The webroot_owner user's SSH private key file."""
        return ContainerPath(constants.WEBROOT_OWNER_SSH_KEY, container=self._container)

    @property
    def _webroot_owner_ssh_config(self) -> ContainerPath:
        """The webroot_owner user's SSH config file."""
        return ContainerPath(constants.WEBROOT_OWNER_SSH_CONFIG, container=self._container)

    @property
    def _webroot_owner_known_hosts(self) -> ContainerPath:
        """The webroot_owner user's SSH known_hosts file."""
        return ContainerPath(constants.WEBROOT_OWNER_KNOWN_HOSTS, container=self._container)

    def ensure_ready(self) -> None:
        """Ensure the workload container and required relations are available for actions.

        Raises:
            MediaWikiWaitingStatusException: If Pebble or Valkey data is unavailable, or
                MediaWiki is not installed yet.
            MediaWikiBlockedStatusException: If a required relation is missing or the
                database relation is not ready.
        """
        if not self._container.can_connect():
            raise MediaWikiWaitingStatusException("Waiting for pebble")
        if not self._database.is_relation_ready():
            raise MediaWikiBlockedStatusException("Database relation is not ready")
        self._valkey.ensure_ready()
        if not self._is_database_initialized():
            raise MediaWikiWaitingStatusException("Waiting for MediaWiki to be installed")

    def reconciliation(
        self,
        ssh_key: Optional[str] = None,
        force: bool = False,
    ) -> OperationMode:
        """Reconcile MediaWiki configuration, peer state, database, and services.

        Args:
            ssh_key: Optional SSH private key content to write into the container for git access.
            force: Whether to force updates and rebuilds regardless of state. Defaults to False.

        Returns:
            The operational mode applied to MediaWiki.

        Raises:
            MediaWikiStatusException: If there is a potentially transient error stopping the
                reconciliation process.
            MediaWikiInstallError: If there is an error during installation that should be
                investigated by an operator.
        """
        if not self._container.can_connect():
            raise MediaWikiWaitingStatusException("Waiting for pebble")

        if not self._charm.storage_is_ready(constants.CACHE_STORAGE_NAME, self._cache_dir.parent):
            raise MediaWikiWaitingStatusException("Waiting for cache storage to be attached")

        try:
            if not self._database.has_relation():
                raise MediaWikiBlockedStatusException(
                    f"Waiting for relation {self._database.db.relation_name}."
                )
            self._valkey.ensure_ready()
            peer_state = self._peers.reconciliation_state()
        except MediaWikiUnknownOperationModeError:
            # Leave the workload as it is; stopping it is not known to be safer for a mode
            # this charm does not recognise.
            raise
        except (MediaWikiBlockedStatusException, MediaWikiWaitingStatusException):
            self._reconcile_services(workload_active=False, run_job_workers=False)
            raise

        mode = peer_state.operation_mode
        try:
            self._reconcile_configuration(
                peer_state,
                ssh_key=ssh_key,
                force=force,
            )
        except Exception:
            if mode is OperationMode.MAINTENANCE:
                self._stop_job_workers()
            raise

        self._reconcile_services(
            workload_active=True,
            run_job_workers=mode.allows_job_workers,
        )
        self._peers.acknowledge_operation_mode(mode)
        self._peers.reconcile_operation_mode(mode, self.update_database_schema)
        self._oauth.update_client_config()
        return mode

    def _reconcile_configuration(
        self,
        peer_state: MediaWikiPeerState,
        ssh_key: Optional[str] = None,
        force: bool = False,
    ) -> None:
        """Reconcile MediaWiki files, installation, and workload configuration.

        If this unit is the leader, the freshly reconciled Composer lock and state hash are
        published to peers before the localisation cache is rebuilt, so that secondary units
        aren't blocked on this potentially slow rebuild before they can start reconciling.

        Empty non-leader workloads of an initialized wiki may bootstrap in normal mode
        without synchronized leader inputs, then adopt the authoritative lock later.

        Args:
            peer_state: The current state of the MediaWiki peer relation.
            ssh_key: An optional SSH key for accessing private repositories.
            force: Whether to force a Composer update.

        Raises:
            MediaWikiWaitingStatusException: If we need to wait for the state to match the leader published state.
            MediaWikiBlockedStatusException: If the relations are not ready or an unexpected state was reached.
        """
        if not self._database.is_relation_ready():
            raise MediaWikiBlockedStatusException("Database relation is not ready")
        config = self._charm.load_charm_config()
        force = force or peer_state.operation_mode is OperationMode.FORCE_RECONCILIATION
        cache_connection = self._valkey.get_connection_info()
        additional_certificates = [cache_connection.tls_ca] if cache_connection.tls_ca else []
        certificate_transfer_changed = self._certificate_transfer.reconcile(
            additional_certificates=additional_certificates
        )
        if certificate_transfer_changed:
            # PHP-FPM workers load the trust store per connection; the long-lived job runners
            # are restarted so their connections are re-established against the new bundle.
            self.request_service_restart(*self._JOB_SERVICES)
        if self._tls_reconciliation():
            self.request_service_restart(self._SERVICE_NAME)
        self._logs_path.mkdir(
            exist_ok=True,
            parents=True,
            mode=0o700,
            user=constants.DAEMON_USER,
            group=constants.DAEMON_GROUP,
        )
        self._ensure_cache_dir()
        self._ensure_static_assets_symlink()
        self._ssh_config_reconciliation(config, ssh_key)

        is_leader = self._charm.unit.is_leader()
        leader_state_stale = peer_state.leader_state_hash != config.state_hash
        bootstrap = (
            not is_leader
            and leader_state_stale
            and self._can_recover_without_leader_state(peer_state.operation_mode)
        )
        if bootstrap:
            logger.warning(
                "Bootstrapping an empty non-leader workload with local dependency resolution; "
                "the unit will adopt the leader's lock once synchronized"
            )
        if not is_leader and leader_state_stale and not bootstrap:
            # To prevent any races, we need to ensure that the state we want to reconcile towards is compatible
            # with the composer lock that we were provided by the leader. If we don't match, we should wait for the leader
            # to reconcile, and potentially update the shared composer lock.
            raise MediaWikiWaitingStatusException(
                "Waiting for leader to reconcile Composer and local settings"
            )

        composer_ran = self._composer_reconciliation(
            config.composer,
            update_dependencies=is_leader or bootstrap,
            lock_content=peer_state.composer_lock,
            force=force,
        )
        if composer_ran:
            self.request_localisation_rebuild()
        self._robots_txt_reconciliation(config)

        settings_changed = False
        if not self._is_database_initialized():
            settings_changed = self._settings_reconciliation(
                config,
                peer_state.secrets,
                mode=OperationMode.DATABASE_UPDATE,
            )
            self._install(config)

        settings_changed |= self._settings_reconciliation(
            config,
            peer_state.secrets,
            mode=peer_state.operation_mode,
            maintenance_message=peer_state.maintenance_message,
        )

        if is_leader:
            if not self._composer_lock_file.exists():
                raise MediaWikiBlockedStatusException("Unable to fetch Composer lock file.")
            self._peers.publish_state(self._composer_lock_file.read_text())

        # Rebuild the localisation cache after the leader has published the Composer lock
        # and state, so that secondary units are not blocked on this potentially slow
        # rebuild before they can start their own reconciliation.
        self._localisation_cache_reconciliation(
            settings_changed,
            composer_ran,
            force=force,
        )

    def _can_recover_without_leader_state(self, mode: OperationMode) -> bool:
        """Allow recovery without synchronized leader state only for a pristine workload.

        This is to prevent wiki downtime where a refresh is done at the same time as a
        modification to synced components, and the leader is the last to refresh,
        potentially resulting in downtime.
        """
        if (
            mode is not OperationMode.NORMAL
            or self._local_settings_file.exists()
            or self._user_composer_file.exists()
        ):
            return False
        services = self._container.get_plan().services
        if any(
            service in services and self._container.get_service(service).is_running()
            for service in (self._SERVICE_NAME, self._PHP_FPM_SERVICE_NAME)
        ):
            return False
        return self._is_database_initialized()

    def _php_fpm_environment(self) -> dict[str, str]:
        """Build the FPM master environment that sizes the pool shipped in the rock."""
        config = self._charm.load_charm_config()
        return {
            **self._charm.state.get_proxy_env({}),
            "PHP_FPM_MAX_CHILDREN": str(config.php_fpm_max_children),
            "PHP_FPM_MIN_SPARE_SERVERS": str(max(1, config.php_fpm_max_children // 4)),
            "PHP_FPM_MAX_SPARE_SERVERS": str(max(1, config.php_fpm_max_children // 2)),
            "PHP_FPM_MAX_REQUESTS": str(config.php_fpm_max_requests),
        }

    def _pebble_layer(self) -> pebble.LayerDict:
        """Build the Pebble layer for the MediaWiki container."""
        health_check_timeout = 5
        php_path = "/usr/bin/php"
        job_runner_service_dir = "/opt/redis-job-runner-service"
        return {
            "summary": "mediawiki layer",
            "description": "Pebble layer configuration for MediaWiki",
            "services": {
                **self._tunnel_services.pebble_services(),
                self._PHP_FPM_SERVICE_NAME: {
                    "override": "replace",
                    "summary": "MediaWiki PHP-FPM workers",
                    "command": self._PHP_FPM_COMMAND,
                    "startup": "disabled",
                    "user": "root",
                    "group": "root",
                    "environment": self._php_fpm_environment(),
                },
                self._SERVICE_NAME: {
                    "override": "replace",
                    "summary": "MediaWiki service (apache)",
                    "command": "/usr/sbin/apache2ctl -D FOREGROUND",
                    "startup": "disabled",
                    "requires": ["mediawikiLogs", self._PHP_FPM_SERVICE_NAME],
                    "after": ["mediawikiLogs", self._PHP_FPM_SERVICE_NAME],
                    "environment": self._charm.state.get_proxy_env({}),
                },
                **{
                    service: {
                        "override": "replace",
                        "summary": f"MediaWiki {service}",
                        "command": f"{php_path} {job_runner_service_dir}/{service} --config-file={constants.JOB_RUNNER_CONFIG_PATH}",
                        "startup": "disabled",
                        "user": constants.DAEMON_USER,
                        "group": constants.DAEMON_GROUP,
                        "environment": self._charm.state.get_proxy_env({}),
                    }
                    for service in self._JOB_SERVICES
                },
                "mediawikiLogs": {
                    "override": "replace",
                    "summary": "MediaWiki logs",
                    "command": (
                        f"bash -c 'exec env LC_ALL=C tail -n0 -F {constants.LOGS_FILE_PATH} "
                        '2> >(grep --line-buffered -v ": No such file or directory$" >&2)\''
                    ),
                    "startup": "enabled",
                    "user": constants.DAEMON_USER,
                    "group": constants.DAEMON_GROUP,
                },
                self._LOGROTATE_SERVICE_NAME: {
                    "override": "replace",
                    "summary": "Logrotate service",
                    "command": 'bash -c "while :; do sleep 3600; logrotate /etc/logrotate.d/mediawiki/logrotate.conf; done"',
                    "startup": "enabled",
                },
                self._APACHE_EXPORTER_SERVICE_NAME: {
                    "override": "replace",
                    "summary": "Apache exporter for Prometheus",
                    "command": (
                        "/usr/bin/apache_exporter --scrape_uri="
                        f"http://127.0.0.1:{self._APACHE_STATUS_PORT}/server-status?auto"
                    ),
                    "startup": "enabled",
                    "user": constants.DAEMON_USER,
                    "group": constants.DAEMON_GROUP,
                },
                self._STATSD_EXPORTER_SERVICE_NAME: {
                    "override": "replace",
                    "summary": "Native MediaWiki metrics exporter",
                    "command": (
                        "/usr/bin/statsd_exporter"
                        f" --statsd.listen-udp=127.0.0.1:{constants.STATSD_PORT}"
                        " --statsd.listen-tcp= --statsd.listen-unixgram="
                        f" --web.listen-address=:{constants.STATSD_EXPORTER_PORT}"
                    ),
                    "startup": "disabled",
                    "user": constants.DAEMON_USER,
                    "group": constants.DAEMON_GROUP,
                },
                self._FRESHCLAM_SERVICE_NAME: {
                    "override": "replace",
                    "summary": "FreshClam service",
                    "command": "/usr/bin/freshclam --daemon --foreground",
                    "startup": "enabled",
                    "environment": self._charm.state.get_proxy_env({}),
                },
                self._CLAMD_SERVICE_NAME: {
                    "override": "replace",
                    "summary": "ClamAV Daemon service",
                    "command": "/usr/sbin/clamd --foreground",
                    "startup": "enabled",
                    "after": self._FRESHCLAM_SERVICE_NAME,
                },
            },
            "checks": {
                self._MEDIAWIKI_API_READY_CHECK: {
                    "override": "replace",
                    "level": "ready",
                    "startup": "disabled",
                    "http": {
                        "url": "http://localhost/w/api.php?action=query&format=json&prop=&meta=siteinfo&formatversion=2"
                    },
                    "period": f"{max(10, health_check_timeout * 2)}s",
                    "timeout": f"{health_check_timeout}s",
                },
                self._PHP_FPM_READY_CHECK: {
                    "override": "replace",
                    "level": "ready",
                    "startup": "disabled",
                    "http": {
                        "url": f"http://127.0.0.1:{self._PHP_FPM_STATUS_PORT}/php-fpm-status"
                    },
                    "period": f"{max(10, health_check_timeout * 2)}s",
                    "timeout": f"{health_check_timeout}s",
                },
                "apache-exporter-up": {
                    "override": "replace",
                    "level": "alive",
                    "http": {"url": f"http://localhost:{self._APACHE_EXPORTER_PORT}/metrics"},
                },
                self._STATSD_EXPORTER_CHECK: {
                    "override": "replace",
                    "level": "alive",
                    "startup": "disabled",
                    "http": {"url": f"http://127.0.0.1:{constants.STATSD_EXPORTER_PORT}/metrics"},
                },
            },
        }

    def _reconcile_checks(self, *, active: bool) -> None:
        """Start or stop MediaWiki health checks."""
        for check in self._MEDIAWIKI_CHECKS:
            self._reconcile_check(check, active=active)

    def _reconcile_check(self, check: str, *, active: bool) -> None:
        """Start or stop a health check when its desired state changes."""
        if check not in self._container.get_plan().checks:
            return
        status = self._container.get_check(check).status
        if active and status == pebble.CheckStatus.INACTIVE:
            self._container.start_checks(check)
        elif not active and status != pebble.CheckStatus.INACTIVE:
            self._container.stop_checks(check)

    def _reconcile_services(
        self,
        *,
        workload_active: bool = True,
        run_job_workers: bool,
    ) -> None:
        """Privately reconcile MediaWiki services and checks."""
        if not self._container.can_connect():
            raise MediaWikiWaitingStatusException("Waiting for pebble")
        if not workload_active:
            self._tunnel_services.register(self._SMTP_PROXY_SERVICE_NAME, self._SMTP_PROXY_PORT)
        self._container.add_layer(self._SERVICE_NAME, self._pebble_layer(), combine=True)
        self._container.replan()

        metrics_enabled = self._metrics.has_relation()
        all_conditional_services = {
            self._SERVICE_NAME,
            self._PHP_FPM_SERVICE_NAME,
            self._STATSD_EXPORTER_SERVICE_NAME,
            *self._JOB_SERVICES,
        }
        services_to_run = {self._SERVICE_NAME, self._PHP_FPM_SERVICE_NAME}
        previously_running = {
            service
            for service in all_conditional_services
            if service in self._container.get_plan().services
            and self._container.get_service(service).is_running()
        }
        if not workload_active:
            services_to_run.clear()
            self._reconcile_checks(active=False)
        elif run_job_workers:
            services_to_run.update(self._JOB_SERVICES)
        if metrics_enabled:
            services_to_run.add(self._STATSD_EXPORTER_SERVICE_NAME)

        services_to_stop = all_conditional_services - services_to_run
        services = self._container.get_plan().services
        running_to_stop = sorted(
            service
            for service in services_to_stop
            if service in services and self._container.get_service(service).is_running()
        )
        stopped_to_start = sorted(
            service
            for service in services_to_run
            if service in services and not self._container.get_service(service).is_running()
        )
        if running_to_stop:
            if self._STATSD_EXPORTER_SERVICE_NAME in running_to_stop:
                self._reconcile_check(self._STATSD_EXPORTER_CHECK, active=False)
            self._container.stop(*running_to_stop)
        if stopped_to_start:
            self._container.start(*stopped_to_start)
        self._reconcile_check(self._STATSD_EXPORTER_CHECK, active=metrics_enabled)
        if workload_active:
            self._finish_active_service_reconciliation(services_to_run & previously_running)

    def _stop_job_workers(self) -> None:
        """Stop job workers without changing the rest of the workload plan."""
        services = self._container.get_plan().services
        for service in self._JOB_SERVICES:
            if service in services and self._container.get_service(service).is_running():
                self._container.stop(service)

    def _finish_active_service_reconciliation(self, previously_running: set[str]) -> None:
        """Apply active-only service actions after the Pebble plan is reconciled.

        Services outside ``previously_running`` were either started fresh by this cycle or
        deliberately stopped, so both are already up to date with the workload state and the
        pending restart marker is cleared once the running ones have been restarted.
        """
        if pending := sorted(self.pending_service_restarts() & previously_running):
            self._container.restart(*pending)
        self.clear_service_restart()
        self._reconcile_checks(active=True)

    def create_and_promote_user(
        self,
        username: str,
        *,
        generate_password: bool = False,
        sysop: bool = False,
        bureaucrat: bool = False,
        interface_admin: bool = False,
        bot: bool = False,
        force: bool = False,
        custom_groups: Optional[str] = None,
        email: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> Optional[str]:
        """Create or promote a MediaWiki user, exposing the createAndPromote.php script.

        Mirrors the options of MediaWiki's ``createAndPromote.php`` maintenance
        script. If the user already exists, ``force`` must be set to promote it,
        otherwise the script fails.

        A password is only set when ``generate_password`` is ``True``, in which
        case a secure password is generated and returned. When ``False``, the
        password is left unchanged; this is only valid when promoting an existing
        user, as creating a new user without a password fails.

        Args:
            username: The username of the user to create or promote.
            generate_password: Whether to generate and set a new secure password.
            sysop: Promote the user to the ``sysop`` group.
            bureaucrat: Promote the user to the ``bureaucrat`` group.
            interface_admin: Promote the user to the ``interface-admin`` group.
            bot: Promote the user to the ``bot`` group.
            force: Update the user if it already exists.
            custom_groups: Comma-separated list of additional groups to promote the user to.
            email: Email address to set for the user.
            reason: Reason for the account creation, recorded in the logs.

        Returns:
            The generated password if ``generate_password`` is ``True``, otherwise ``None``.

        Raises:
            MediaWikiInstallError: If there was an error creating or promoting the user.
        """
        password = secrets.token_urlsafe(64) if generate_password else None
        register_secrets(password)

        args = ["createAndPromote"]
        if sysop:
            args.append("--sysop")
        if bureaucrat:
            args.append("--bureaucrat")
        if interface_admin:
            args.append("--interface-admin")
        if bot:
            args.append("--bot")
        if force:
            args.append("--force")
        if custom_groups:
            args.extend(["--custom-groups", custom_groups])
        if email:
            args.extend(["--email", email])
        if reason:
            args.extend(["--reason", reason])
        args.extend(["--", username])
        if password is not None:
            args.append(password)

        result = self._run_maintenance_script(args, sensitive=True)
        result.raise_for_status("Creating user", MediaWikiInstallError, include_stderr=True)
        logger.info("User creation output:\n%s", result.stdout)

        return password

    def run_maintenance_script(self, args: list[str]) -> "CommandExecResult":
        """Run an arbitrary MediaWiki maintenance script and return the result.

        The caller is responsible for validating ``args`` before invoking this
        method; in particular, blocked scripts and flags must be rejected
        before calling this.

        Args:
            args: The script name followed by any additional arguments, passed
                directly to ``php maintenance/run.php``.

        Returns:
            The result of the maintenance script execution.
        """
        return self._run_maintenance_script(args)

    def _ensure_static_assets_symlink(self) -> None:
        """Create or replace the symlink that exposes the git-sync storage under the webroot.

        The shared storage is mounted outside the document root at
        :attr:`constants.STATIC_ASSETS_MOUNT_POINT`. git-sync places its worktree at
        :attr:`constants.STATIC_ASSETS_REPO_PATH`. This creates a symlink at
        :attr:`constants.WEBROOT_STATIC_PATH` pointing directly to that worktree so that
        checked-out assets are served under ``/static`` without the extra
        ``/repo`` path component.

        Raises:
            MediaWikiInstallError: If the symlink could not be created.
        """
        result = self._run_cli(
            ["ln", "-sfn", constants.STATIC_ASSETS_REPO_PATH, constants.WEBROOT_STATIC_PATH]
        )
        result.raise_for_status("Creating symlink for static assets", MediaWikiInstallError)

    def _ssh_config_reconciliation(self, config: CharmConfig, ssh_key: Optional[str]) -> None:
        """Configure the SSH environment for the webroot_owner user.

        - Creates ~/.ssh/ with mode 700 if it does not exist.
        - Writes the provided SSH private key to ~/.ssh/id_charm if one is given,
          or removes any existing key if none is provided.
        - Writes ~/.ssh/config with StrictHostKeyChecking, an explicit IdentityFile
          directive if a key is present, and a socat ProxyCommand if an HTTP proxy
          is configured.

        This allows tools like composer and git to clone over SSH (git@host: or
        git+ssh://) without interactive prompts, tunnelling through the proxy when
        one is present.

        Args:
            config: The charm configuration, used to get the known hosts configuration.
            ssh_key: Optional SSH private key content to write into the container.
        """
        utils.ssh_reconcile_config(
            ssh_key=ssh_key,
            key_file=self._webroot_owner_ssh_key,
            config_file=self._webroot_owner_ssh_config,
            known_hosts_file=self._webroot_owner_known_hosts,
            known_hosts_content=config.ssh_known_hosts,
            proxy_config=self._charm.state.proxy_config,
            owner=constants.WEBROOT_OWNER_USER,
        )

    def _robots_txt_reconciliation(self, config: CharmConfig) -> None:
        """Push the robots.txt file to the container."""
        self._robots_txt_path.write_text(
            config.robots_txt,
            mode=0o640,
            user=constants.ROOT_USER_NAME,
            group=constants.DAEMON_GROUP,
        )

    def _install(self, config: CharmConfig) -> None:
        """Perform installation steps that should only be run by the leader unit.
        If the unit is not the leader, this method will wait until the database is marked as initialized by the leader, with a timeout.

        This includes running the MediaWiki installation script.
        The LocalSettings.php file must be in place before this method is called.

        User local settings are cleared during installation to avoid issues with extensions
        that behave badly during installation. A database upgrade is done separately after installation to finish setting up any user enabled extensions.
        """
        if not self._charm.unit.is_leader():
            logger.debug(
                f"Unit {self._charm.unit.name} is not leader; skipping leader-only installation steps."
            )
            self._charm.unit.status = ops.WaitingStatus(
                "Waiting for leader to perform installation"
            )

            deadline = time.time() + constants.LONG_TIMEOUT
            while time.time() < deadline:
                if self._is_database_initialized():
                    return
                time.sleep(constants.DB_CHECK_INTERVAL)
            else:
                raise MediaWikiBlockedStatusException(
                    "Timed out waiting for leader to perform installation"
                )

        database_empty_at_install_start = self._is_database_empty()

        # Blank the user settings file before installation so that extensions which behave
        # badly during install don't cause the installation script to fail.
        self._user_settings_file.write_text(
            "", mode=0o640, user=constants.ROOT_USER_NAME, group=constants.DAEMON_GROUP
        )
        logger.debug("User settings cleared for installation.")

        # The i18n cache needs to be at least initialized before installation
        # It can be updated later with the user settings if required
        self._localisation_cache_reconciliation()

        with self._charm.maintenance_status("Installing MediaWiki"):
            for attempt in range(1, constants.INSTALL_MAX_ATTEMPTS + 1):
                result = self._run_maintenance_script(["installPreConfigured"])
                if result.return_code == 0:
                    logger.info("MediaWiki installation script output:\n%s", result.stdout)
                    break
                logger.error(
                    "MediaWiki installation attempt %s of %s failed with return code %s\n"
                    "stdout: %s\nstderr: %s",
                    attempt,
                    constants.INSTALL_MAX_ATTEMPTS,
                    result.return_code,
                    result.stdout,
                    result.stderr,
                )
                if attempt < constants.INSTALL_MAX_ATTEMPTS:
                    if database_empty_at_install_start:
                        self._reset_partially_initialized_database()
                    else:
                        try:
                            self.update_database_schema()
                        except MediaWikiInstallError as e:
                            logger.warning("Database schema update before retry failed: %s", e)
                    time.sleep(constants.INSTALL_RETRY_INTERVAL)
            else:
                raise MediaWikiInstallError("MediaWiki installation failed; see logs for details.")
        logger.info("Completed MediaWiki install script")

        # Restore user settings and run the database upgrade to finish setting up user enabled extensions.
        # The localisation cache rebuilt above was built against the blanked settings, so it is
        # owed another rebuild once the real ones are back.
        self._push_user_settings(config)
        self._record_settings_change()
        logger.debug("User settings restored after installation.")
        self.update_database_schema()
        logger.info("Database schema updated after installation.")

        self._set_database_initialized()

        logger.info("Completed MediaWiki installation.")
