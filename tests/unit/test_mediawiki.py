# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.


import dataclasses
import json
import logging

import mysql.connector
import ops
import pytest
from charmlibs.pathops import ensure_contents
from charms.smtp_integrator.v0.smtp import AuthType, SmtpRelationData, TransportSecurity
from ops import MaintenanceStatus, pebble, testing
from pytest_mock import MockerFixture, MockType

import mediawiki_peers
from charm import Charm
from exceptions import (
    MediaWikiBlockedStatusException,
    MediaWikiInstallError,
    MediaWikiWaitingStatusException,
)
from mediawiki import MediaWiki, MediaWikiSecrets, constants
from mediawiki_api import SiteInfo
from mediawiki_peers import MediaWikiPeerState
from relations import auth, certificate_transfer, database, s3, smtp, tls, valkey
from relations.metrics import Metrics
from relations.tracing import Tracing
from relations.valkey import ValkeyConnectionInfo
from shellbox import SHELLBOX_URL, Shellbox
from state import RECONCILING_STATUS_MESSAGE, CharmConfigInvalidError, StatefulCharmBase
from tests.unit.conftest import (
    DEFAULT_TRACING_SAMPLING_PROBABILITY,
    MOCK_COMPOSER_LOCK,
    ExecCmd,
    FakeClock,
)
from types_ import (
    CommandExecResult,
    DatabaseConfig,
    DatabaseEndpoint,
    OperationMode,
    S3ConnectionInfo,
)


class WrapperCharm(StatefulCharmBase):
    """A minimal wrapper charm class to build a testing context with."""

    def __init__(self, *args):
        super().__init__(*args)
        self.database = database.Database(self, "database", Charm._CONTAINER_NAME)
        self.oauth = auth.OAuth(self, "oauth")
        self.saml = auth.Saml(self, "saml")
        self.valkey = valkey.Valkey(self, "valkey")
        self.s3 = s3.S3(self, "s3-parameters")
        self.smtp = smtp.Smtp(self, "smtp")
        self.peers = mediawiki_peers.MediaWikiPeers(self)
        self.tls = tls.Tls(self, "certificates")
        self.certificate_transfer = certificate_transfer.CertificateTransfer(
            self, "receive-ca-cert", self.unit.get_container("mediawiki")
        )
        self.shellbox = Shellbox(self)
        self.tracing = Tracing(self, "workload-tracing")
        self.metrics = Metrics(
            self, Charm._METRICS_RELATION_NAME, jobs=[], refresh_event=[self.on.config_changed]
        )
        self.mediawiki = MediaWiki(
            self,
            self.database,
            self.oauth,
            self.saml,
            self.valkey,
            self.s3,
            self.smtp,
            self.peers,
            self.tls,
            self.certificate_transfer,
            self.shellbox,
            self.tracing,
            self.metrics,
        )


def make_mediawiki_peer_state(
    *,
    database_update_requested: bool = False,
    maintenance_enabled: bool = False,
    maintenance_message: str | None = None,
    force_reconciliation: bool = False,
    composer_lock: str | None = None,
    leader_state_hash: str | None = None,
) -> MediaWikiPeerState:
    """Build peer state for direct MediaWiki reconciliation tests."""
    operation_mode = OperationMode.NORMAL
    if database_update_requested:
        operation_mode = OperationMode.DATABASE_UPDATE
    elif maintenance_enabled:
        operation_mode = OperationMode.MAINTENANCE
    elif force_reconciliation:
        operation_mode = OperationMode.FORCE_RECONCILIATION
    return MediaWikiPeerState(
        secrets=MediaWikiSecrets.generate(),
        operation_mode=operation_mode,
        maintenance_message=maintenance_message,
        composer_lock=composer_lock,
        leader_state_hash=leader_state_hash,
    )


@pytest.fixture(autouse=True)
def mock_database(mocker: MockerFixture) -> MockType:
    """Base database class mock."""
    mock_database_cls = mocker.patch("relations.database.Database", autospec=True)
    mock_instance = mock_database_cls.return_value

    mock_instance.get_relation_data.return_value = DatabaseConfig(
        endpoints=(DatabaseEndpoint.from_string("mocked-endpoint:2222"),),
        database="mocked-database",
        username="mocked-user",
        password="mocked-password",  # nosec: B106
    )
    mock_instance.is_relation_ready.return_value = True
    mock_instance.has_relation.return_value = True

    return mock_instance


@pytest.fixture(autouse=True)
def mock_site_info(mocker: MockerFixture) -> SiteInfo:
    """Return stable MediaWiki site information during service reconciliation."""
    info = SiteInfo(
        {
            "general": {"generator": "MediaWiki 1.46.0"},
            "namespaces": {"-1": {"name": "Special"}},
        }
    )
    mocker.patch.object(SiteInfo, "fetch", return_value=info)
    return info


@pytest.fixture(autouse=True)
def mock_oauth(mocker: MockerFixture) -> MockType:
    """Base OAuth class mock.

    By default, makes it so OAuth does nothing.
    """
    mock_oauth_cls = mocker.patch("relations.auth.OAuth", autospec=True)
    mock_instance = mock_oauth_cls.return_value

    mock_instance.update_client_config.return_value = None
    mock_instance.get_provider_info.return_value = None

    return mock_instance


@pytest.fixture(autouse=True)
def mock_saml(mocker: MockerFixture) -> MockType:
    """Base SAML class mock.

    By default, makes it so SAML does nothing.
    """
    mock_saml_cls = mocker.patch("relations.auth.Saml", autospec=True)
    mock_instance = mock_saml_cls.return_value

    mock_instance.get_relation_data.return_value = None

    return mock_instance


@pytest.fixture(autouse=True)
def mock_s3(mocker: MockerFixture) -> MockType:
    """Base s3 class mock."""
    mock_s3_cls = mocker.patch("relations.s3.S3", autospec=True)
    mock_instance = mock_s3_cls.return_value

    mock_instance.get_relation_data.return_value = S3ConnectionInfo.model_validate(
        {
            "endpoint": "mocked-s3-endpoint:9000",
            "access-key": "mocked-access-key",
            "secret-key": "mocked-secret-key",
            "bucket": "mocked-bucket",
        }
    )
    mock_instance.has_relation.return_value = True

    return mock_instance


@pytest.fixture(autouse=True)
def mock_valkey(mocker: MockerFixture, valkey_connection: ValkeyConnectionInfo) -> MockType:
    """Base Valkey class mock.

    By default, the required Valkey connection is ready.
    """
    mock_valkey_cls = mocker.patch("relations.valkey.Valkey", autospec=True)
    mock_instance = mock_valkey_cls.return_value
    mock_instance.get_connection_info.return_value = valkey_connection
    mock_instance.has_relation.return_value = True
    mock_instance.ensure_ready.return_value = None
    return mock_instance


@pytest.fixture
def valkey_connection() -> ValkeyConnectionInfo:
    """Return a complete authenticated Valkey connection without TLS."""
    return ValkeyConnectionInfo(
        host="valkey-host",
        port=6379,
        username="valkey-user",
        password="valkey-password",  # nosec: B106
        tls=False,
    )


@pytest.fixture(autouse=True)
def mock_smtp(mocker: MockerFixture) -> MockType:
    """Base SMTP class mock.

    By default, SMTP has no relation.
    """
    mock_smtp_cls = mocker.patch("relations.smtp.Smtp", autospec=True)
    mock_instance = mock_smtp_cls.return_value

    mock_instance.has_relation.return_value = False

    return mock_instance


@pytest.fixture(autouse=True)
def mock_database_cursor(mock_database: MockType) -> MockType:
    """Mock the database cursor to return expected values for SQL queries."""
    mock_cursor = mock_database.get_database_connection.return_value.__enter__.return_value.cursor.return_value
    mock_cursor.fetchone.return_value = None

    return mock_cursor


@pytest.fixture(autouse=True)
def mock_ensure_contents(mocker: MockerFixture) -> MockType:
    """Wrap pathops.ensure_contents, dropping the ownership check.

    The mocked ops.testing container ignores user/group on push, so files always read
    back with host ownership and the real ownership comparison would never settle.
    Everything else (content, mode, parent creation, bytes conversion) is delegated to
    the real implementation; ownership is still passed through on writes.
    """
    real_ensure_contents = ensure_contents

    def without_ownership_check(path, source, *, mode=0o644, user=None, group=None) -> bool:
        """Delegate to the real ensure_contents without checking ownership."""
        return real_ensure_contents(path, source, mode=mode)

    return mocker.patch("mediawiki._settings.ensure_contents", side_effect=without_ownership_check)


@pytest.fixture
def ctx(meta: dict) -> testing.Context:
    """Provide a Context with the charm root set."""
    meta = meta.copy()
    config = meta.pop("config", None)
    actions = meta.pop("actions", None)
    return testing.Context(WrapperCharm, meta=meta, config=config, actions=actions)


class TestNativeMetrics:
    """Tests for StatsLib settings and exporter lifecycle."""

    @pytest.mark.parametrize("related", [False, True])
    def test_settings_and_service(
        self, ctx: testing.Context, active_state: testing.State, related: bool
    ) -> None:
        """Reconcile the exporter and inline late settings with the workload."""
        relations = list(active_state.relations)
        if related:
            relations.append(testing.Relation(Charm._METRICS_RELATION_NAME))
        state = dataclasses.replace(active_state, relations=relations)
        with ctx(ctx.on.update_status(), state) as mgr:
            workload = mgr.charm.mediawiki
            workload.reconciliation()
            container = workload._container
            settings = workload._late_settings_file.read_text()
            assert "$wgStatsPrefix = 'mediawiki';" in settings
            if related:
                assert "$wgStatsFormat = 'dogstatsd';" in settings
                assert "$wgStatsTarget = 'udp://127.0.0.1:9125';" in settings
            else:
                assert "$wgStatsFormat = null;" in settings
                assert "$wgStatsTarget = null;" in settings
            assert "MetricsSettings.php" not in settings
            assert not container.exists("/etc/mediawiki/MetricsSettings.php")
            service_name = MediaWiki._STATSD_EXPORTER_SERVICE_NAME
            check_name = MediaWiki._STATSD_EXPORTER_CHECK
            assert container.get_service(service_name).is_running() == related
            assert (
                container.get_check(check_name).status != pebble.CheckStatus.INACTIVE
            ) == related
            service = container.get_plan().services[service_name]
            assert service.startup == "disabled"
            assert service.user == service.group == constants.DAEMON_USER
            assert service.command == (
                "/usr/bin/statsd_exporter --statsd.listen-udp=127.0.0.1:9125"
                " --statsd.listen-tcp= --statsd.listen-unixgram= --web.listen-address=:9102"
            )
            check = container.get_plan().checks[check_name]
            assert check.startup == pebble.CheckStartup.DISABLED
            assert check.http == {"url": "http://127.0.0.1:9102/metrics"}
            assert container.list_files(constants.LATE_SETTINGS_FILE)[0].permissions == 0o640
            state = mgr.run()

        layers = state.get_container("mediawiki").layers
        assert service_name in layers[MediaWiki._SERVICE_NAME].services
        assert check_name in layers[MediaWiki._SERVICE_NAME].checks
        assert "mediawiki-metrics" not in layers

    def test_enabled_reconciliation_is_idempotent(
        self, ctx: testing.Context, active_state: testing.State, mocker: MockerFixture
    ) -> None:
        """Do not restart exporters or unrelated services on repeated reconciliation."""
        relation = testing.Relation(Charm._METRICS_RELATION_NAME)
        state = dataclasses.replace(active_state, relations=[*active_state.relations, relation])
        with ctx(ctx.on.update_status(), state) as mgr:
            workload = mgr.charm.mediawiki
            mocker.patch.object(workload, "_is_database_initialized", return_value=True)
            workload.reconciliation()
            container = workload._container
            start = mocker.spy(container, "start")
            stop = mocker.spy(container, "stop")
            restart = mocker.spy(container, "restart")
            replan = mocker.spy(container, "replan")
            checks = mocker.spy(container, "start_checks")
            workload.reconciliation()
            replan.assert_called_once_with()
            start.assert_not_called()
            checks.assert_not_called()
            stop.assert_not_called()
            restart.assert_not_called()

    @pytest.mark.parametrize("remaining_consumer", [False, True])
    def test_removal(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mocker: MockerFixture,
        remaining_consumer: bool,
    ) -> None:
        """Only removing the final consumer disables emission and stops the exporter."""
        relation = testing.Relation(Charm._METRICS_RELATION_NAME)
        relations = [*active_state.relations, relation]
        if remaining_consumer:
            relations.append(testing.Relation(Charm._METRICS_RELATION_NAME))
        state = dataclasses.replace(active_state, relations=relations)
        with ctx(ctx.on.update_status(), state) as mgr:
            mgr.charm.mediawiki.reconciliation()
            state = mgr.run()

        relation = state.get_relation(relation.id)
        with ctx(ctx.on.relation_broken(relation), state) as mgr:
            workload = mgr.charm.mediawiki
            stop = mocker.spy(workload._container, "stop")
            workload.reconciliation()
            settings = workload._late_settings_file.read_text()
            if remaining_consumer:
                stop.assert_not_called()
                assert "$wgStatsFormat = 'dogstatsd';" in settings
                assert "$wgStatsTarget = 'udp://127.0.0.1:9125';" in settings
            else:
                stop.assert_called_once_with(MediaWiki._STATSD_EXPORTER_SERVICE_NAME)
                assert "$wgStatsFormat = null;" in settings
                assert "$wgStatsTarget = null;" in settings
            assert (
                workload._container.get_service(
                    MediaWiki._STATSD_EXPORTER_SERVICE_NAME
                ).is_running()
                == remaining_consumer
            )
            assert (
                workload._container.get_check(MediaWiki._STATSD_EXPORTER_CHECK).status
                != pebble.CheckStatus.INACTIVE
            ) == remaining_consumer

    @pytest.mark.parametrize("related", [False, True])
    def test_exporter_follows_relation_when_workload_is_inactive(
        self, ctx: testing.Context, active_state: testing.State, related: bool
    ) -> None:
        """Reconcile metrics independently of whether MediaWiki services are active."""
        relations = list(active_state.relations)
        if related:
            relations.append(testing.Relation(Charm._METRICS_RELATION_NAME))
        state = dataclasses.replace(active_state, relations=relations)
        with ctx(ctx.on.update_status(), state) as mgr:
            workload = mgr.charm.mediawiki
            workload._reconcile_services(workload_active=False, run_job_workers=False)
            container = workload._container
            assert not container.get_service(MediaWiki._SERVICE_NAME).is_running()
            assert container.get_service(MediaWiki._APACHE_EXPORTER_SERVICE_NAME).is_running()
            assert (
                container.get_service(MediaWiki._STATSD_EXPORTER_SERVICE_NAME).is_running()
                == related
            )
            assert (
                container.get_check(MediaWiki._STATSD_EXPORTER_CHECK).status
                != pebble.CheckStatus.INACTIVE
            ) == related

    def test_no_connection(self, ctx: testing.Context, active_state: testing.State) -> None:
        """Wait explicitly if Pebble cannot apply metrics changes."""
        state = dataclasses.replace(
            active_state,
            containers=[
                dataclasses.replace(container, can_connect=False)
                if container.name == "mediawiki"
                else container
                for container in active_state.containers
            ],
        )
        with (
            ctx(ctx.on.update_status(), state) as mgr,
            pytest.raises(MediaWikiWaitingStatusException, match="Waiting for pebble"),
        ):
            mgr.charm.mediawiki.reconciliation()

    @pytest.mark.parametrize("related", [False, True])
    def test_late_settings_override_user_metrics(
        self, ctx: testing.Context, active_state: testing.State, related: bool
    ) -> None:
        """Override user settings with inline managed values in both relation states."""
        relations = list(active_state.relations)
        if related:
            relations.append(testing.Relation(Charm._METRICS_RELATION_NAME))
        state = dataclasses.replace(
            active_state,
            relations=relations,
            config={
                "local-settings": "<?php\n$wgStatsFormat = 'dogstatsd';\n"
                "$wgStatsTarget = 'udp://other:8125';\n$wgStatsPrefix = 'other';\n"
            },
        )
        with ctx(ctx.on.update_status(), state) as mgr:
            workload = mgr.charm.mediawiki
            workload._settings_reconciliation(
                mgr.charm.load_charm_config(), MediaWikiSecrets.generate()
            )
            local = workload._local_settings_file.read_text()
            assert local.index(str(workload._user_settings_file)) < local.index(
                str(workload._late_settings_file)
            )
            settings = workload._late_settings_file.read_text()
            assert "$wgStatsPrefix = 'mediawiki';" in settings
            assert (
                "$wgStatsTarget = 'udp://127.0.0.1:9125';" if related else "$wgStatsTarget = null;"
            ) in settings
            assert "MetricsSettings.php" not in settings

    def test_metrics_settings_change_records_rebuild(
        self, ctx: testing.Context, active_state: testing.State, mocker: MockerFixture
    ) -> None:
        """Record a late-settings change using the existing workload bookkeeping."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            workload = mgr.charm.mediawiki
            config = mgr.charm.load_charm_config()
            secrets = MediaWikiSecrets.generate()
            enabled = mocker.patch.object(mgr.charm.metrics, "has_relation", return_value=False)
            workload._settings_reconciliation(config, secrets)
            workload.clear_service_restart()
            workload.clear_localisation_rebuild()

            enabled.return_value = True
            assert workload._settings_reconciliation(config, secrets) is True
            assert workload.localisation_rebuild_pending()
            assert not workload.service_restart_pending()
            assert workload._settings_reconciliation(config, secrets) is False


class TestPhpFpm:
    """Tests for the managed FPM pool and its lifecycle."""

    @pytest.mark.parametrize("children", [1, 2, 3, 5, 16, 17, 32])
    def test_pool_limits(
        self, ctx: testing.Context, active_state: testing.State, children: int
    ) -> None:
        """Derive valid spare counts even for small and non-divisible pools."""
        state = dataclasses.replace(active_state, config={"php-fpm-max-children": children})
        with ctx(ctx.on.update_status(), state) as mgr:
            mediawiki = mgr.charm.mediawiki
            environment = mediawiki._pebble_layer()["services"]["php-fpm"]["environment"]
            assert environment["PHP_FPM_MAX_CHILDREN"] == str(children)
            assert environment["PHP_FPM_MIN_SPARE_SERVERS"] == str(max(1, children // 4))
            assert environment["PHP_FPM_MAX_SPARE_SERVERS"] == str(max(1, children // 2))
            assert environment["PHP_FPM_MAX_REQUESTS"] == "500"

    def test_sizing_uses_replan_without_explicit_restart(
        self, ctx: testing.Context, active_state: testing.State, mocker: MockerFixture
    ) -> None:
        """A sizing change updates the service environment and relies on replan."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mediawiki = mgr.charm.mediawiki
            mediawiki._reconcile_services(run_job_workers=False)
            config = mgr.charm.load_charm_config().model_copy(
                update={"php_fpm_max_children": 8, "php_fpm_max_requests": 0}
            )
            mocker.patch.object(mgr.charm, "load_charm_config", return_value=config)
            restart = mocker.spy(mediawiki._container, "restart")
            start = mocker.spy(mediawiki._container, "start")
            original_replan = mediawiki._container.replan

            def replan_stopping_dependent() -> None:
                """Model Pebble stopping a disabled dependent when FPM's env changes."""
                original_replan()
                mediawiki._container.stop("mediawiki")

            replan = mocker.patch.object(
                mediawiki._container, "replan", side_effect=replan_stopping_dependent
            )
            mediawiki._reconcile_services(run_job_workers=False)
            replan.assert_called_once()
            start.assert_called_once_with("mediawiki")
            restart.assert_not_called()
            assert not mediawiki.service_restart_pending()
            service = mediawiki._container.get_plan().services["php-fpm"]
            assert service.environment["PHP_FPM_MAX_CHILDREN"] == "8"
            assert service.environment["PHP_FPM_MAX_REQUESTS"] == "0"

    def test_proxy_environment(
        self, ctx: testing.Context, active_state: testing.State, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Pass the configured proxy variables to the FPM master environment."""
        monkeypatch.setenv("JUJU_CHARM_HTTP_PROXY", "http://proxy.internal:3128")
        monkeypatch.setenv("JUJU_CHARM_HTTPS_PROXY", "http://proxy.internal:3129")
        monkeypatch.setenv("JUJU_CHARM_NO_PROXY", "localhost,127.0.0.1")
        with ctx(ctx.on.update_status(), active_state) as mgr:
            proxy_environment = mgr.charm.state.get_proxy_env({})
            environment = mgr.charm.mediawiki._pebble_layer()["services"]["php-fpm"]["environment"]
            assert proxy_environment
            assert proxy_environment.items() <= environment.items()

    def test_lifecycle(
        self, ctx: testing.Context, active_state: testing.State, mocker: MockerFixture
    ) -> None:
        """Start the dependent services together, restart Apache alone, and stop both."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mediawiki = mgr.charm.mediawiki
            restart = mocker.spy(mediawiki._container, "restart")
            mediawiki._reconcile_services(run_job_workers=False)
            restart.assert_not_called()
            layer = mediawiki._pebble_layer()
            assert "php-fpm" in layer["services"]["mediawiki"]["requires"]
            assert "php-fpm" in layer["services"]["mediawiki"]["after"]
            mediawiki._reconcile_services(run_job_workers=False)
            restart.assert_not_called()
            mediawiki.request_service_restart("mediawiki")
            mediawiki._reconcile_services(run_job_workers=False)
            restart.assert_called_once_with("mediawiki")
            assert not mediawiki.service_restart_pending()
            mediawiki._reconcile_services(workload_active=False, run_job_workers=False)
            assert not mediawiki._container.get_service("php-fpm").is_running()
            assert not mediawiki._container.get_service("mediawiki").is_running()

    def test_ready_check_follows_lifecycle(
        self, ctx: testing.Context, active_state: testing.State
    ) -> None:
        """Probe the loopback FPM status page only while MediaWiki is active."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mediawiki = mgr.charm.mediawiki
            mediawiki._reconcile_services(run_job_workers=False)
            check = mediawiki._container.get_plan().checks["php-fpm-ready"]
            assert check.level == pebble.CheckLevel.READY
            assert check.http == {"url": "http://127.0.0.1:8091/php-fpm-status"}
            assert (
                mediawiki._container.get_check("php-fpm-ready").status
                != pebble.CheckStatus.INACTIVE
            )
            mediawiki._reconcile_services(workload_active=False, run_job_workers=False)
            assert (
                mediawiki._container.get_check("php-fpm-ready").status
                == pebble.CheckStatus.INACTIVE
            )

    def test_restart_failure_preserves_marker(
        self, ctx: testing.Context, active_state: testing.State, mocker: MockerFixture
    ) -> None:
        """A later event can retry an interrupted service restart."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mediawiki = mgr.charm.mediawiki
            mediawiki._reconcile_services(run_job_workers=False)
            mediawiki.request_service_restart("mediawiki")
            mocker.patch.object(
                mediawiki._container, "restart", side_effect=RuntimeError("failed")
            )
            with pytest.raises(RuntimeError, match="failed"):
                mediawiki._reconcile_services(run_job_workers=False)
            assert mediawiki.service_restart_pending()


class TestReconciliation:
    def test_log_tail_filters_missing_file_diagnostics(
        self, ctx: testing.Context, active_state: testing.State
    ) -> None:
        """Filter missing-file diagnostics without suppressing other tail errors."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            layer = mgr.charm.mediawiki._pebble_layer()

        assert layer["services"]["mediawikiLogs"] == {
            "override": "replace",
            "summary": "MediaWiki logs",
            "command": (
                f"bash -c 'exec env LC_ALL=C tail -n0 -F {constants.LOGS_FILE_PATH} "
                '2> >(grep --line-buffered -v ": No such file or directory$" >&2)\''
            ),
            "startup": "enabled",
            "user": constants.DAEMON_USER,
            "group": constants.DAEMON_GROUP,
        }

    def test_certificate_transfer_change_requests_restart(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mocker: MockerFixture,
    ) -> None:
        """A changed workload trust store owes a restart to the long-lived job runners only."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mediawiki = mgr.charm.mediawiki
            mocker.patch.object(mediawiki._certificate_transfer, "reconcile", return_value=True)
            mediawiki._reconcile_configuration(make_mediawiki_peer_state())

            assert mediawiki.pending_service_restarts() == set(MediaWiki._JOB_SERVICES)

    def test_pending_restart_survives_tls_reconciliation_failure(
        self, ctx: testing.Context, configured_state: testing.State, mocker: MockerFixture
    ) -> None:
        """A trust store installed before failed TLS reconciliation still restarts services."""
        mocker.patch.object(
            MediaWiki, "_is_database_initialized", autospec=True, return_value=True
        )

        with ctx(ctx.on.update_status(), configured_state) as mgr:
            mediawiki = mgr.charm.mediawiki
            peer_state = make_mediawiki_peer_state()
            mediawiki._reconcile_services(workload_active=True, run_job_workers=True)
            restart = mocker.spy(mediawiki._container, "restart")

            mocker.patch.object(mediawiki._certificate_transfer, "reconcile", return_value=True)
            mocker.patch.object(
                mediawiki,
                "_tls_reconciliation",
                side_effect=MediaWikiBlockedStatusException("TLS relation data is unavailable"),
            )
            with pytest.raises(MediaWikiBlockedStatusException):
                mediawiki._reconcile_configuration(peer_state)
            assert mediawiki.service_restart_pending()
            restart.assert_not_called()

            mocker.patch.object(mediawiki._certificate_transfer, "reconcile", return_value=False)
            mocker.patch.object(mediawiki, "_tls_reconciliation", return_value=False)
            mocker.patch.object(mediawiki, "_settings_reconciliation", return_value=False)
            mediawiki._reconcile_configuration(peer_state)
            mediawiki._reconcile_services(workload_active=True, run_job_workers=True)

            restart.assert_called_once_with(*sorted(MediaWiki._JOB_SERVICES))
            assert not mediawiki.service_restart_pending()

    def test_pending_restart_survives_an_aborted_reconciliation(
        self, ctx: testing.Context, configured_state: testing.State, mocker: MockerFixture
    ) -> None:
        """A trust store installed by an aborted cycle still restarts the services later."""
        mocker.patch.object(
            MediaWiki, "_is_database_initialized", autospec=True, return_value=True
        )

        # All cycles run within a single event: ops.testing wipes unmounted container
        # filesystems between events, so cross-event marker state cannot be used here.
        with ctx(ctx.on.update_status(), configured_state) as mgr:
            mediawiki = mgr.charm.mediawiki
            peer_state = make_mediawiki_peer_state()
            mediawiki._reconcile_services(workload_active=True, run_job_workers=True)
            restart = mocker.spy(mediawiki._container, "restart")

            # The cycle that installs the CA bundle aborts before it can restart anything.
            mocker.patch.object(mediawiki._certificate_transfer, "reconcile", return_value=True)
            mocker.patch.object(
                mediawiki,
                "_settings_reconciliation",
                side_effect=MediaWikiBlockedStatusException("Waiting on an unrelated relation"),
            )
            with pytest.raises(MediaWikiBlockedStatusException):
                mediawiki._reconcile_configuration(peer_state)
            assert mediawiki.service_restart_pending()
            restart.assert_not_called()

            # The next cycle sees an unchanged bundle but still owes the restart.
            mocker.patch.object(mediawiki._certificate_transfer, "reconcile", return_value=False)
            mocker.patch.object(mediawiki, "_settings_reconciliation", return_value=False)
            mediawiki._reconcile_configuration(peer_state)
            mediawiki._reconcile_services(workload_active=True, run_job_workers=True)

            restart.assert_called_once_with(*sorted(MediaWiki._JOB_SERVICES))
            assert not mediawiki.service_restart_pending()

    def test_reconciliation_owns_services(
        self, ctx: testing.Context, active_state: testing.State
    ) -> None:
        """The public runtime loop applies the Pebble plan and starts MediaWiki."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            operation_mode = mgr.charm.mediawiki.reconciliation()
            state_out = mgr.run()

        assert operation_mode is OperationMode.NORMAL
        container = state_out.get_container(Charm._CONTAINER_NAME)
        assert container.service_statuses[MediaWiki._SERVICE_NAME] == pebble.ServiceStatus.ACTIVE
        assert MediaWiki._LOGROTATE_SERVICE_NAME in container.plan.services

    def test_generic_status_restored_before_settings_after_composer(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        mock_database_cursor: MockType,
        mocker: MockerFixture,
    ) -> None:
        """A finished Composer run does not leave its message on screen for the settings step."""
        mock_database_cursor.fetchone.return_value = ("installed_flag",)
        observed: dict[str, ops.StatusBase] = {}

        def fake_run_cli(self_, cmd, *_args, **_kwargs):
            if "composer" in cmd[0]:
                observed["composer"] = self_._charm.unit.status
            return CommandExecResult(return_code=0, stdout="ok", stderr="")

        def fake_settings(self_, *args, **kwargs):
            observed.setdefault("settings", self_._charm.unit.status)
            return False

        mocker.patch.object(MediaWiki, "_run_cli", autospec=True, side_effect=fake_run_cli)
        mocker.patch.object(
            MediaWiki, "_settings_reconciliation", autospec=True, side_effect=fake_settings
        )

        with ctx(ctx.on.update_status(), configured_state) as mgr:
            config = mgr.charm.load_charm_config()
            mgr.charm.mediawiki._reconcile_configuration(
                make_mediawiki_peer_state(
                    composer_lock=MOCK_COMPOSER_LOCK, leader_state_hash=config.state_hash
                )
            )

        # The Composer step owns its message; on exit the manager falls back to the generic
        # message before the settings step runs.
        assert observed["composer"] == ops.MaintenanceStatus("Updating Composer dependencies")
        assert observed["settings"] == ops.MaintenanceStatus(RECONCILING_STATUS_MESSAGE)

    def test_failed_maintenance_entry_stops_workers_without_acknowledging(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mediawiki_replica_relation: testing.PeerRelation,
        mocker: MockerFixture,
    ) -> None:
        """A failed maintenance transition stops workers but is not acknowledged."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mediawiki = mgr.charm.mediawiki
            mediawiki._reconcile_services(workload_active=True, run_job_workers=True)
            mocker.patch.object(
                mediawiki._peers,
                "reconciliation_state",
                return_value=make_mediawiki_peer_state(maintenance_enabled=True),
            )
            mocker.patch.object(
                mediawiki,
                "_reconcile_configuration",
                side_effect=MediaWikiBlockedStatusException("Configuration is incomplete"),
            )

            with pytest.raises(MediaWikiBlockedStatusException):
                mediawiki.reconciliation()
            state_out = mgr.run()

        container = state_out.get_container(Charm._CONTAINER_NAME)
        for service in MediaWiki._JOB_SERVICES:
            assert container.service_statuses[service] == pebble.ServiceStatus.INACTIVE
        relation = state_out.get_relation(mediawiki_replica_relation.id)
        assert mediawiki_peers.MediaWikiPeers.OPERATION_MODE_KEY not in relation.local_unit_data

    def test_failed_maintenance_exit_keeps_workers_stopped_and_acknowledged(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mediawiki_replica_relation: testing.PeerRelation,
        mocker: MockerFixture,
    ) -> None:
        """A failed maintenance exit retains the last successfully applied mode."""
        relation = dataclasses.replace(
            mediawiki_replica_relation,
            local_unit_data={
                mediawiki_peers.MediaWikiPeers.OPERATION_MODE_KEY: OperationMode.MAINTENANCE.value
            },
        )
        state_in = dataclasses.replace(
            active_state,
            relations=[
                relation,
                *(item for item in active_state.relations if item.id != relation.id),
            ],
        )
        with ctx(ctx.on.update_status(), state_in) as mgr:
            mediawiki = mgr.charm.mediawiki
            mediawiki._reconcile_services(workload_active=True, run_job_workers=False)
            mocker.patch.object(
                mediawiki._peers,
                "reconciliation_state",
                return_value=make_mediawiki_peer_state(),
            )
            mocker.patch.object(
                mediawiki,
                "_reconcile_configuration",
                side_effect=MediaWikiBlockedStatusException("Configuration is incomplete"),
            )

            with pytest.raises(MediaWikiBlockedStatusException):
                mediawiki.reconciliation()
            state_out = mgr.run()

        container = state_out.get_container(Charm._CONTAINER_NAME)
        for service in MediaWiki._JOB_SERVICES:
            assert (
                container.service_statuses.get(service, pebble.ServiceStatus.INACTIVE)
                == pebble.ServiceStatus.INACTIVE
            )
        out_relation = state_out.get_relation(relation.id)
        assert (
            out_relation.local_unit_data[mediawiki_peers.MediaWikiPeers.OPERATION_MODE_KEY]
            == OperationMode.MAINTENANCE.value
        )

    def test_reconciliation_publishes_composer_state(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        mediawiki_replica_relation: testing.PeerRelation,
    ) -> None:
        """The leader publishes Composer state from inside the MediaWiki loop."""
        with ctx(ctx.on.update_status(), configured_state) as mgr:
            mgr.charm.mediawiki.reconciliation()
            state_out = mgr.run()

        relation = state_out.get_relation(mediawiki_replica_relation.id)
        assert (
            relation.local_app_data[mediawiki_peers.MediaWikiPeers.COMPOSER_LOCK_KEY]
            == MOCK_COMPOSER_LOCK
        )
        assert relation.local_app_data[mediawiki_peers.MediaWikiPeers.LEADER_STATE_HASH_KEY]

    def test_initial(self, ctx: testing.Context, active_state: testing.State, meta: dict) -> None:
        """Test that reconciliation runs successfully as a leader unit with required relations."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())

            state_out = mgr.run()

        assert not any(
            "/usr/bin/composer" in cmd.command for cmd in ctx.exec_history[Charm._CONTAINER_NAME]
        ), "Did not expect composer command in exec history"

        history = ctx.exec_history[Charm._CONTAINER_NAME]
        for cmd in [
            ExecCmd.MAINTENANCE_INSTALL_PRE_CONFIGURED,
            ExecCmd.MAINTENANCE_UPDATE,
        ]:
            assert cmd.ran_in(history), f"{cmd.name} not found in exec history"

        assert not ExecCmd.MAINTENANCE_CREATE_AND_PROMOTE.ran_in(history), (
            "Did not expect createAndPromote to run during installation"
        )

        validate_container(ctx, state_out, meta=meta)

    def test_initial_with_valid_config(
        self, ctx: testing.Context, configured_state: testing.State
    ) -> None:
        """Test that reconciliation runs successfully with a valid config."""
        with ctx(ctx.on.update_status(), configured_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())

            state_out = mgr.run()

        history = ctx.exec_history[Charm._CONTAINER_NAME]
        for cmd in [
            ExecCmd.COMPOSER_UPDATE,
            ExecCmd.MAINTENANCE_INSTALL_PRE_CONFIGURED,
            ExecCmd.MAINTENANCE_UPDATE,
        ]:
            assert cmd.ran_in(history), f"{cmd.name} not found in exec history"

        assert not ExecCmd.MAINTENANCE_CREATE_AND_PROMOTE.ran_in(history), (
            "Did not expect createAndPromote to run during installation"
        )

        validate_container(ctx, state_out, expect_composer=True)

    def test_initial_with_invalid_config(
        self, ctx: testing.Context, active_state: testing.State, populated_config: dict
    ) -> None:
        """Test that reconciliation runs successfully with an invalid config."""
        invalid_config = dict(populated_config)
        invalid_config["composer"] = "invalid-json"

        state_in = dataclasses.replace(active_state, config=invalid_config)
        with (
            ctx(ctx.on.update_status(), state_in) as mgr,
            pytest.raises(CharmConfigInvalidError, match="Invalid charm configuration"),
        ):
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())

    def test_initial_not_leader(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        meta: dict,
        mock_database_cursor: MockType,
    ) -> None:
        """Test that install commands do not run when not a leader unit, and the leader is allowed to do the installation."""
        mock_database_cursor.fetchone.side_effect = [None, None, "mocked-return"]

        state_in = dataclasses.replace(active_state, leader=False)
        with ctx(ctx.on.update_status(), state_in) as mgr:
            config = mgr.charm.load_charm_config()
            mgr.charm.mediawiki._reconcile_configuration(
                make_mediawiki_peer_state(
                    composer_lock=MOCK_COMPOSER_LOCK,
                    leader_state_hash=config.state_hash,
                ),
            )

            state_out = mgr.run()

        ln_cmd = list(ExecCmd.SYMLINK_STATIC_ASSETS.value)
        default_threads = meta["config"]["options"]["maintenance-script-threads"]["default"]
        rebuild_cmd = [
            *ExecCmd.MAINTENANCE_REBUILD_L10N_CACHE.value,
            "--threads",
            str(default_threads),
        ]
        executed = [e.command for e in ctx.exec_history.get(Charm._CONTAINER_NAME, [])]
        assert executed == [ln_cmd, rebuild_cmd], (
            "Only the webroot symlink and localisation cache rebuild commands should have run"
        )

        validate_container(ctx, state_out, meta=meta)

    def test_read_only_database(
        self, ctx: testing.Context, active_state: testing.State, meta: dict
    ) -> None:
        """Test that reconciliation can run successfully with a read-only database."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(
                make_mediawiki_peer_state(database_update_requested=True)
            )

            state_out = mgr.run()

        validate_container(ctx, state_out, meta=meta, expect_read_only_db=True)

    def test_maintenance_mode_settings(
        self, ctx: testing.Context, active_state: testing.State
    ) -> None:
        """Maintenance mode blocks all MediaWiki contexts with the escaped reason."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(
                make_mediawiki_peer_state(
                    maintenance_enabled=True,
                    maintenance_message="Database move: today's snapshot",
                )
            )

            state_out = mgr.run()

        container_fs = state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
        late_settings = (container_fs / "etc/mediawiki/LateSettings.php").read_text()
        assert "$wgReadOnly = 'Database move: today\\'s snapshot';" in late_settings
        assert "$wgAllowSchemaUpdates = false;" in late_settings
        assert "$adminTask" not in late_settings

    def test_maintenance_mode_settings_with_empty_message(
        self, ctx: testing.Context, active_state: testing.State
    ) -> None:
        """An empty maintenance message enables MediaWiki's standard read-only message."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(
                make_mediawiki_peer_state(maintenance_enabled=True, maintenance_message="")
            )

            state_out = mgr.run()

        container_fs = state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
        late_settings = (container_fs / "etc/mediawiki/LateSettings.php").read_text()
        assert "$wgReadOnly = true;" in late_settings
        assert "$wgAllowSchemaUpdates = false;" in late_settings

    def test_initial_with_valid_proxy(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        monkeypatch: pytest.MonkeyPatch,
    ):
        proxy_host = "http://proxy.internal"
        proxy_port = "3128"
        no_proxy = "127.0.0.1,::1"

        proxy_url = f"{proxy_host}:{proxy_port}"
        monkeypatch.setenv("JUJU_CHARM_HTTP_PROXY", proxy_url)
        monkeypatch.setenv("JUJU_CHARM_HTTPS_PROXY", proxy_url)
        monkeypatch.setenv("JUJU_CHARM_NO_PROXY", no_proxy)

        with ctx(ctx.on.update_status(), configured_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())

        found_one = False
        for exec_event in ctx.exec_history[Charm._CONTAINER_NAME]:
            if "/usr/bin/composer" not in exec_event.command:
                continue
            found_one = True

            env = exec_event.environment
            assert env.get("HTTP_PROXY") == proxy_url, (
                "HTTP_PROXY was not set correctly in exec env"
            )
            assert env.get("http_proxy") == proxy_url
            assert env.get("HTTPS_PROXY") == proxy_url, (
                "HTTPS_PROXY was not set correctly in exec env"
            )
            assert env.get("NO_PROXY") == no_proxy, "NO_PROXY was not set correctly in exec env"

        assert found_one, "Expected at least one composer command in exec history"

    def test_ssh_key_written_when_provided(
        self,
        ctx: testing.Context,
        active_state: testing.State,
    ) -> None:
        """Test that a user-provided SSH key is written to id_charm in the container."""
        fake_key = "-----BEGIN OPENSSH PRIVATE KEY-----\nfake\n-----END OPENSSH PRIVATE KEY-----\n"
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(
                make_mediawiki_peer_state(), ssh_key=fake_key
            )
            state_out = mgr.run()

        container_fs = state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
        key_path = container_fs / "home/webroot_owner/.ssh/id_charm"
        assert key_path.exists(), "id_charm key file was not written"
        assert key_path.read_text() == fake_key
        assert key_path.stat().st_mode & 0o777 == 0o600, "id_charm must be 0o600"

        config_text = (container_fs / "home/webroot_owner/.ssh/config").read_text()
        assert "IdentityFile" in config_text, "Expected IdentityFile in SSH config when key is set"

    def test_composer_update_failure(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        mediawiki_container: testing.Container,
    ) -> None:
        """Test that when composer update fails, composer.user.json exists but does not match the config."""
        execs = {
            testing.Exec(
                ExecCmd.COMPOSER_UPDATE.value,
                return_code=1,
                stdout="",
                stderr="Mocked composer update failure",
            ),
            testing.Exec(
                ExecCmd.SYMLINK_STATIC_ASSETS.value,
                return_code=0,
            ),
        }
        mediawiki_container = dataclasses.replace(mediawiki_container, execs=execs)
        state_in = dataclasses.replace(configured_state, containers=[mediawiki_container])

        with (
            ctx(ctx.on.update_status(), state_in) as mgr,
            pytest.raises(Exception, match="Composer update failed"),
        ):
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())

        container_fs = state_in.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
        composer_file = container_fs / "var/www/html/w/composer.user.json"
        assert composer_file.exists(), "composer.user.json should exist even after a failed update"
        assert composer_file.stat().st_mode & 0o777 == 0o640, "composer.user.json must be 0o640"

        on_disk = json.loads(composer_file.read_text())
        config_composer = state_in.config.get("composer", {})
        if isinstance(config_composer, str):
            config_composer = json.loads(config_composer)
        assert on_disk != config_composer, (
            "composer.user.json should not match config after a failed update"
        )

    def test_ssh_key_not_written_when_absent(
        self,
        ctx: testing.Context,
        active_state: testing.State,
    ) -> None:
        """Test that no id_charm file is written when no SSH key is provided."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        container_fs = state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
        assert not (container_fs / "home/webroot_owner/.ssh/id_charm").exists(), (
            "id_charm should not be present when no SSH key is provided"
        )

        config_text = (container_fs / "home/webroot_owner/.ssh/config").read_text()
        assert "IdentityFile" not in config_text, "Did not expect IdentityFile without an SSH key"

    def test_apache_exporter_scrapes_dedicated_status_listener(
        self,
        ctx: testing.Context,
        active_state: testing.State,
    ) -> None:
        """Scrape the loopback status listener rather than MediaWiki's public listener."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_services(workload_active=False, run_job_workers=False)
            state_out = mgr.run()

        container = state_out.get_container(Charm._CONTAINER_NAME)
        assert container.plan.services["apache-exporter"].command == (
            "/usr/bin/apache_exporter --scrape_uri=http://127.0.0.1:8090/server-status?auto"
        )


class TestEnsureReady:
    @pytest.mark.parametrize(
        "error",
        [
            MediaWikiBlockedStatusException("Valkey relation is required."),
            MediaWikiWaitingStatusException("Valkey relation is not ready."),
        ],
    )
    def test_valkey_not_ready(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_valkey: MockType,
        error: MediaWikiBlockedStatusException | MediaWikiWaitingStatusException,
    ) -> None:
        """Actions cannot use an installed workload without its required Valkey data."""
        mock_valkey.ensure_ready.side_effect = error
        with (
            ctx(ctx.on.update_status(), active_state) as mgr,
            pytest.raises(type(error)),
        ):
            mgr.charm.mediawiki.ensure_ready()

    def test_ready(
        self, ctx: testing.Context, active_state: testing.State, mocker: MockerFixture
    ) -> None:
        """A reachable container, ready database relation and installed wiki pass the check."""
        mocker.patch.object(
            MediaWiki, "_is_database_initialized", autospec=True, return_value=True
        )
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki.ensure_ready()

    def test_not_installed(
        self, ctx: testing.Context, active_state: testing.State, mocker: MockerFixture
    ) -> None:
        """A database not yet initialized by the charm raises a waiting status."""
        mocker.patch.object(
            MediaWiki, "_is_database_initialized", autospec=True, return_value=False
        )
        with (
            ctx(ctx.on.update_status(), active_state) as mgr,
            pytest.raises(
                MediaWikiWaitingStatusException, match="Waiting for MediaWiki to be installed"
            ),
        ):
            mgr.charm.mediawiki.ensure_ready()

    def test_pebble_not_ready(self, ctx: testing.Context, active_state: testing.State) -> None:
        """An unreachable workload container raises a waiting status."""
        container = dataclasses.replace(
            active_state.get_container(Charm._CONTAINER_NAME), can_connect=False
        )
        state_in = dataclasses.replace(
            active_state,
            containers=[
                container,
                *(c for c in active_state.containers if c.name != container.name),
            ],
        )
        with (
            ctx(ctx.on.update_status(), state_in) as mgr,
            pytest.raises(MediaWikiWaitingStatusException, match="Waiting for pebble"),
        ):
            mgr.charm.mediawiki.ensure_ready()

    def test_database_not_ready(
        self, ctx: testing.Context, active_state: testing.State, mock_database: MockType
    ) -> None:
        """A database relation without usable data raises a blocked status."""
        mock_database.is_relation_ready.return_value = False
        with (
            ctx(ctx.on.update_status(), active_state) as mgr,
            pytest.raises(MediaWikiBlockedStatusException, match="Database relation is not ready"),
        ):
            mgr.charm.mediawiki.ensure_ready()


class TestCreateAndPromoteUser:
    @staticmethod
    def _create_and_promote_command(ctx: testing.Context) -> list[str]:
        """Return the recorded createAndPromote maintenance command."""
        for cmd in ctx.exec_history[Charm._CONTAINER_NAME]:
            if "createAndPromote" in cmd.command:
                return cmd.command
        raise AssertionError("createAndPromote was not executed")

    def test_success(self, ctx: testing.Context, active_state: testing.State) -> None:
        """A generated password is returned and set when generate_password is True."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            password = mgr.charm.mediawiki.create_and_promote_user(
                "alice", generate_password=True, bureaucrat=True
            )

            assert isinstance(password, str) and len(password) >= 64

        command = self._create_and_promote_command(ctx)
        separator = command.index("--")
        # The generated password follows the username after the ``--`` separator.
        assert command[separator + 1 :] == ["alice", password]

    def test_no_password(self, ctx: testing.Context, active_state: testing.State) -> None:
        """No password is returned or set when generate_password is False."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            password = mgr.charm.mediawiki.create_and_promote_user(
                "bob", generate_password=False, force=True, sysop=True
            )

            assert password is None

        command = self._create_and_promote_command(ctx)
        separator = command.index("--")
        # Only the username follows the ``--`` separator; no password is appended.
        assert command[separator + 1 :] == ["bob"]

    def test_failure(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mediawiki_container: testing.Container,
    ) -> None:
        """Test that the exception surfaces the script's stderr when createAndPromote fails."""
        execs = {
            testing.Exec(
                ExecCmd.MAINTENANCE_CREATE_AND_PROMOTE.value,
                return_code=1,
                stdout="",
                stderr="Mocked failure of createAndPromote",
            )
        }

        mediawiki_container = dataclasses.replace(mediawiki_container, execs=execs)
        state_in = dataclasses.replace(active_state, containers=[mediawiki_container])
        with (
            ctx(ctx.on.update_status(), state_in) as mgr,
            pytest.raises(
                MediaWikiInstallError,
                match="Creating user failed: Mocked failure of createAndPromote",
            ),
        ):
            mgr.charm.mediawiki.create_and_promote_user("alice", bureaucrat=True)


class TestUpdateDatabaseScheme:
    def test_success(self, ctx: testing.Context, active_state: testing.State) -> None:
        """Test that the database update method runs without error."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki.update_database_schema()

    def test_failure(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mediawiki_container: testing.Container,
    ) -> None:
        """Test that we get a correct exception when update-database fails."""
        execs = {
            testing.Exec(
                ExecCmd.MAINTENANCE_UPDATE.value,
                return_code=1,
                stdout="",
                stderr="Mocked failure of update-database",
            )
        }

        mediawiki_container = dataclasses.replace(mediawiki_container, execs=execs)
        state_in = dataclasses.replace(active_state, containers=[mediawiki_container])
        with (
            ctx(ctx.on.update_status(), state_in) as mgr,
            pytest.raises(MediaWikiInstallError, match="Database schema update failed"),
        ):
            mgr.charm.mediawiki.update_database_schema()


class TestPrimaryKeyCompatibility:
    """Tests for MediaWiki._reconcile_primary_key_compatibility."""

    @staticmethod
    def _executed_sql(mock_database_cursor: MockType) -> list[str]:
        """Return the SQL strings passed to cursor.execute."""
        return [call.args[0] for call in mock_database_cursor.execute.call_args_list]

    def test_adds_surrogate_key_when_missing(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_database_cursor: MockType,
        mocker: MockerFixture,
    ) -> None:
        """A surrogate unique key is added to an empty PK-less table that lacks one."""
        mocker.patch.object(constants, "PRIMARY_KEY_LESS_TABLES", ("querycachetwo",))
        # table exists, no surrogate column, table is empty.
        mock_database_cursor.fetchone.side_effect = [(1,), None, None]
        # no existing Group-Replication-compliant keys.
        mock_database_cursor.fetchall.return_value = []

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_primary_key_compatibility()

        executed = self._executed_sql(mock_database_cursor)
        assert any(
            "ADD COLUMN `mw_charm_gr_key`" in sql and "querycachetwo" in sql for sql in executed
        ), executed
        # The surrogate column itself is never dropped while it is the table's only compliant key.
        assert not any("DROP COLUMN `mw_charm_gr_key`" in sql for sql in executed)

    def test_adds_surrogate_in_three_metadata_steps_when_table_empty(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_database_cursor: MockType,
        mocker: MockerFixture,
    ) -> None:
        """The surrogate is added as three separate DDL statements on an empty table.

        The UUID default must not be part of the ADD COLUMN DDL (MySQL rejects it as
        replication-unsafe, error 1674), so the column, its unique key and the default are applied
        as three statements: add the bare NOT NULL column, add the unique key, then ALTER COLUMN
        SET DEFAULT.
        """
        mocker.patch.object(constants, "PRIMARY_KEY_LESS_TABLES", ("querycachetwo",))
        # table exists, no surrogate column, table is empty.
        mock_database_cursor.fetchone.side_effect = [(1,), None, None]
        # no existing Group-Replication-compliant keys.
        mock_database_cursor.fetchall.return_value = []

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_primary_key_compatibility()

        executed = self._executed_sql(mock_database_cursor)
        add_idx = next(
            i for i, sql in enumerate(executed) if "ADD COLUMN `mw_charm_gr_key`" in sql
        )
        unique_idx = next(
            i for i, sql in enumerate(executed) if "ADD UNIQUE KEY `mw_charm_gr_key_uniq`" in sql
        )
        default_idx = next(
            i
            for i, sql in enumerate(executed)
            if "ALTER COLUMN `mw_charm_gr_key` SET DEFAULT" in sql
        )
        # The three steps run in order as distinct statements.
        assert add_idx < unique_idx < default_idx, executed
        # The ADD COLUMN statement carries neither the default nor the unique key.
        assert "DEFAULT" not in executed[add_idx], executed
        assert "ADD UNIQUE KEY" not in executed[add_idx], executed
        # The default is the UUID expression, set as a standalone metadata change.
        assert "UUID_TO_BIN(UUID(), 1)" in executed[default_idx], executed
        # No AUTO_INCREMENT bootstrap column and no backfill UPDATE are used.
        assert not any("mw_charm_gr_bootstrap" in sql for sql in executed), executed
        assert not any("AUTO_INCREMENT" in sql for sql in executed), executed
        assert not any(sql.startswith("UPDATE") for sql in executed), executed

    def test_rejects_table_with_existing_rows(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_database_cursor: MockType,
        mocker: MockerFixture,
    ) -> None:
        """A PK-less table that already has rows is rejected.

        The surrogate's NOT NULL column is added without a default, which only succeeds on an
        empty table. Under Group Replication a PK-less table cannot accumulate rows, so a non-empty
        one indicates an unexpected state and the charm fails loudly rather than corrupting it with
        duplicate keys.
        """
        mocker.patch.object(constants, "PRIMARY_KEY_LESS_TABLES", ("querycachetwo",))
        # table exists, no surrogate column, table has rows.
        mock_database_cursor.fetchone.side_effect = [(1,), None, (1,)]
        # no existing Group-Replication-compliant keys.
        mock_database_cursor.fetchall.return_value = []

        with (
            ctx(ctx.on.update_status(), active_state) as mgr,
            pytest.raises(MediaWikiInstallError, match="rows"),
        ):
            mgr.charm.mediawiki._reconcile_primary_key_compatibility()

        executed = self._executed_sql(mock_database_cursor)
        # No surrogate column is added because the table is rejected first.
        assert not any("ADD COLUMN `mw_charm_gr_key`" in sql for sql in executed), executed

    def test_drops_surrogate_key_when_real_pk_added(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_database_cursor: MockType,
        mocker: MockerFixture,
    ) -> None:
        """The surrogate column is dropped once the table has its own primary key."""
        mocker.patch.object(constants, "PRIMARY_KEY_LESS_TABLES", ("querycachetwo",))
        # table exists, surrogate column still present.
        mock_database_cursor.fetchone.side_effect = [(1,), (1,)]
        # the table's own primary key plus the surrogate's unique key.
        mock_database_cursor.fetchall.return_value = [
            ("PRIMARY", "qc_id", "NO"),
            ("mw_charm_gr_key_uniq", "mw_charm_gr_key", "NO"),
        ]

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_primary_key_compatibility()

        executed = self._executed_sql(mock_database_cursor)
        drop_index_idx = next(
            i for i, sql in enumerate(executed) if "DROP INDEX `mw_charm_gr_key_uniq`" in sql
        )
        drop_column_idx = next(
            i for i, sql in enumerate(executed) if "DROP COLUMN `mw_charm_gr_key`" in sql
        )
        # The unique index is dropped in place before the column is dropped instantly.
        assert drop_index_idx < drop_column_idx, executed
        assert "querycachetwo" in executed[drop_column_idx]
        assert not any("ADD COLUMN" in sql for sql in executed)

    def test_drops_surrogate_key_when_real_unique_key_added(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_database_cursor: MockType,
        mocker: MockerFixture,
    ) -> None:
        """The surrogate is dropped once the table has its own non-null unique key."""
        mocker.patch.object(constants, "PRIMARY_KEY_LESS_TABLES", ("querycachetwo",))
        # table exists, surrogate column present.
        mock_database_cursor.fetchone.side_effect = [(1,), (1,)]
        # the surrogate's own key plus a MediaWiki-added non-null unique key on a real column.
        mock_database_cursor.fetchall.return_value = [
            ("mw_charm_gr_key_uniq", "mw_charm_gr_key", "NO"),
            ("qcc_type", "qcc_type", "NO"),
        ]

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_primary_key_compatibility()

        executed = self._executed_sql(mock_database_cursor)
        assert any(
            "DROP COLUMN `mw_charm_gr_key`" in sql and "querycachetwo" in sql for sql in executed
        ), executed
        assert any("DROP INDEX `mw_charm_gr_key_uniq`" in sql for sql in executed), executed
        assert not any("ADD COLUMN" in sql for sql in executed)

    def test_keeps_surrogate_when_instant_drop_unsupported(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_database_cursor: MockType,
        mocker: MockerFixture,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A redundant surrogate that cannot be cheaply dropped is left in place.

        The drop is optional cleanup, so if MySQL cannot drop the surrogate without an
        expensive rebuild (here the in-place index drop is rejected) it must be skipped.
        """
        mocker.patch.object(constants, "PRIMARY_KEY_LESS_TABLES", ("querycachetwo",))
        # table exists, surrogate column still present.
        mock_database_cursor.fetchone.side_effect = [(1,), (1,)]
        # the table's own primary key plus the surrogate's unique key make the surrogate redundant.
        mock_database_cursor.fetchall.return_value = [
            ("PRIMARY", "qc_id", "NO"),
            ("mw_charm_gr_key_uniq", "mw_charm_gr_key", "NO"),
        ]

        def _raise_on_index_drop(sql: str, *args: object, **kwargs: object) -> None:
            if "DROP INDEX" in sql:
                raise mysql.connector.Error("LOCK=NONE is not supported")
            return None

        mock_database_cursor.execute.side_effect = _raise_on_index_drop

        with (
            caplog.at_level(logging.WARNING),
            ctx(ctx.on.update_status(), active_state) as mgr,
        ):
            mgr.charm.mediawiki._reconcile_primary_key_compatibility()

        executed = self._executed_sql(mock_database_cursor)
        # The column is never dropped because the index drop failed first.
        assert not any("DROP COLUMN" in sql for sql in executed), executed
        assert any(
            "could not cheaply drop" in record.message.lower()
            and "querycachetwo" in record.message
            for record in caplog.records
        ), caplog.records

    def test_keeps_surrogate_when_it_is_the_only_compliant_key(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_database_cursor: MockType,
        mocker: MockerFixture,
    ) -> None:
        """The surrogate is kept when it is the only key keeping the table GR-compliant."""
        mocker.patch.object(constants, "PRIMARY_KEY_LESS_TABLES", ("querycachetwo",))
        # table exists, surrogate column present.
        mock_database_cursor.fetchone.side_effect = [(1,), (1,), ("uuid_to_bin(uuid(),1)",)]
        # only the surrogate's own unique key exists.
        mock_database_cursor.fetchall.return_value = [
            ("mw_charm_gr_key_uniq", "mw_charm_gr_key", "NO"),
        ]

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_primary_key_compatibility()

        executed = self._executed_sql(mock_database_cursor)
        assert not any("ALTER TABLE" in sql for sql in executed), executed

    def test_completes_partially_added_surrogate_key(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_database_cursor: MockType,
        mocker: MockerFixture,
    ) -> None:
        """A surrogate column left without its unique key or default is completed."""
        mocker.patch.object(constants, "PRIMARY_KEY_LESS_TABLES", ("querycachetwo",))
        # table exists, surrogate column present, surrogate default missing.
        mock_database_cursor.fetchone.side_effect = [(1,), (1,), (None,)]
        # no existing Group-Replication-compliant keys.
        mock_database_cursor.fetchall.return_value = []

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_primary_key_compatibility()

        executed = self._executed_sql(mock_database_cursor)
        unique_idx = next(
            i for i, sql in enumerate(executed) if "ADD UNIQUE KEY `mw_charm_gr_key_uniq`" in sql
        )
        default_idx = next(
            i
            for i, sql in enumerate(executed)
            if "ALTER COLUMN `mw_charm_gr_key` SET DEFAULT" in sql
        )
        assert unique_idx < default_idx, executed
        assert not any("ADD COLUMN `mw_charm_gr_key`" in sql for sql in executed), executed

    def test_completes_surrogate_key_missing_default_only(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_database_cursor: MockType,
        mocker: MockerFixture,
    ) -> None:
        """A surrogate column with its unique key but no default gets the default."""
        mocker.patch.object(constants, "PRIMARY_KEY_LESS_TABLES", ("querycachetwo",))
        # table exists, surrogate column present, surrogate default missing.
        mock_database_cursor.fetchone.side_effect = [(1,), (1,), (None,)]
        # only the surrogate's own unique key exists.
        mock_database_cursor.fetchall.return_value = [
            ("mw_charm_gr_key_uniq", "mw_charm_gr_key", "NO"),
        ]

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_primary_key_compatibility()

        executed = self._executed_sql(mock_database_cursor)
        assert not any("ADD UNIQUE KEY `mw_charm_gr_key_uniq`" in sql for sql in executed)
        assert any("ALTER COLUMN `mw_charm_gr_key` SET DEFAULT" in sql for sql in executed)

    def test_skips_table_with_existing_primary_key(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_database_cursor: MockType,
        mocker: MockerFixture,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A table that already has a primary key and no surrogate column is left untouched."""
        mocker.patch.object(constants, "PRIMARY_KEY_LESS_TABLES", ("querycachetwo",))
        # table exists, no surrogate column.
        mock_database_cursor.fetchone.side_effect = [(1,), None]
        # the table's own primary key already satisfies Group Replication.
        mock_database_cursor.fetchall.return_value = [("PRIMARY", "qc_id", "NO")]

        with (
            caplog.at_level(logging.WARNING),
            ctx(ctx.on.update_status(), active_state) as mgr,
        ):
            mgr.charm.mediawiki._reconcile_primary_key_compatibility()

        executed = self._executed_sql(mock_database_cursor)
        assert not any("ALTER TABLE" in sql for sql in executed), executed
        assert any(
            "already satisfies" in record.message and "querycachetwo" in record.message
            for record in caplog.records
        ), caplog.records

    def test_skips_table_with_nonnull_unique_key(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_database_cursor: MockType,
        mocker: MockerFixture,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A table with a non-null unique key already satisfies Group Replication."""
        mocker.patch.object(constants, "PRIMARY_KEY_LESS_TABLES", ("querycachetwo",))
        # table exists, no surrogate column.
        mock_database_cursor.fetchone.side_effect = [(1,), None]
        # a MediaWiki-owned non-null unique key already exists.
        mock_database_cursor.fetchall.return_value = [("qcc_type", "qcc_type", "NO")]

        with (
            caplog.at_level(logging.WARNING),
            ctx(ctx.on.update_status(), active_state) as mgr,
        ):
            mgr.charm.mediawiki._reconcile_primary_key_compatibility()

        executed = self._executed_sql(mock_database_cursor)
        assert not any("ALTER TABLE" in sql for sql in executed), executed
        assert any(
            "already satisfies" in record.message and "querycachetwo" in record.message
            for record in caplog.records
        ), caplog.records

    def test_skips_missing_table(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_database_cursor: MockType,
        mocker: MockerFixture,
    ) -> None:
        """A table that does not exist is skipped without further queries."""
        mocker.patch.object(constants, "PRIMARY_KEY_LESS_TABLES", ("querycachetwo",))
        # table does not exist.
        mock_database_cursor.fetchone.side_effect = [None]

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_primary_key_compatibility()

        executed = self._executed_sql(mock_database_cursor)
        assert not any("ALTER TABLE" in sql for sql in executed), executed


class TestStorageEngineCompatibility:
    """Tests for MediaWiki._reconcile_storage_engine."""

    @staticmethod
    def _executed_sql(mock_database_cursor: MockType) -> list[str]:
        """Return the SQL strings passed to cursor.execute."""
        return [call.args[0] for call in mock_database_cursor.execute.call_args_list]

    def test_converts_myisam_table_to_innodb(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_database_cursor: MockType,
        mocker: MockerFixture,
    ) -> None:
        """A table still reporting ENGINE=MyISAM is converted to InnoDB."""
        mocker.patch.object(constants, "MYISAM_TABLES", ("searchindex",))
        # table exists, engine is MyISAM.
        mock_database_cursor.fetchone.side_effect = [(1,), ("MyISAM",)]

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_storage_engine()

        executed = self._executed_sql(mock_database_cursor)
        assert any("ALTER TABLE `searchindex` ENGINE=InnoDB" in sql for sql in executed), executed

    def test_skips_table_already_innodb(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_database_cursor: MockType,
        mocker: MockerFixture,
    ) -> None:
        """A table already on InnoDB is left untouched (no-op once MediaWiki or a prior run fixed it)."""
        mocker.patch.object(constants, "MYISAM_TABLES", ("searchindex",))
        # table exists, engine is already InnoDB.
        mock_database_cursor.fetchone.side_effect = [(1,), ("InnoDB",)]

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_storage_engine()

        executed = self._executed_sql(mock_database_cursor)
        assert not any("ALTER TABLE" in sql for sql in executed), executed

    def test_skips_missing_table(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_database_cursor: MockType,
        mocker: MockerFixture,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A table that does not exist is skipped without attempting a conversion."""
        mocker.patch.object(constants, "MYISAM_TABLES", ("searchindex",))
        # table does not exist.
        mock_database_cursor.fetchone.side_effect = [None]

        with (
            caplog.at_level(logging.WARNING),
            ctx(ctx.on.update_status(), active_state) as mgr,
        ):
            mgr.charm.mediawiki._reconcile_storage_engine()

        executed = self._executed_sql(mock_database_cursor)
        assert not any("ALTER TABLE" in sql for sql in executed), executed
        assert any(
            "does not exist" in record.message and "searchindex" in record.message
            for record in caplog.records
        ), caplog.records

    def test_skips_when_engine_unknown(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_database_cursor: MockType,
        mocker: MockerFixture,
    ) -> None:
        """A table whose engine cannot be determined is left untouched rather than converted."""
        mocker.patch.object(constants, "MYISAM_TABLES", ("searchindex",))
        # table exists, but information_schema reports no engine row.
        mock_database_cursor.fetchone.side_effect = [(1,), None]

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_storage_engine()

        executed = self._executed_sql(mock_database_cursor)
        assert not any("ALTER TABLE" in sql for sql in executed), executed

    def test_conversion_failure_is_best_effort(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_database_cursor: MockType,
        mocker: MockerFixture,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A conversion that the server rejects is logged and skipped rather than blocking the unit.

        The engine conversion is best-effort remediation: a contended or rejected rebuild leaves
        the table on MyISAM to be retried on the next reconciliation run, instead of raising.
        """
        mocker.patch.object(constants, "MYISAM_TABLES", ("searchindex",))
        # table exists, engine is MyISAM.
        mock_database_cursor.fetchone.side_effect = [(1,), ("MyISAM",)]

        def _raise_on_alter(sql: str, *args: object, **kwargs: object) -> None:
            if "ALTER TABLE" in sql:
                raise mysql.connector.Error("Lock wait timeout exceeded")
            return None

        mock_database_cursor.execute.side_effect = _raise_on_alter

        with (
            caplog.at_level(logging.WARNING),
            ctx(ctx.on.update_status(), active_state) as mgr,
        ):
            # Must not raise: the failed conversion is swallowed and retried later.
            mgr.charm.mediawiki._reconcile_storage_engine()

        assert any(
            "could not convert" in record.message.lower() and "searchindex" in record.message
            for record in caplog.records
        ), caplog.records


class TestDatabaseRetry:
    def test_status_exception_is_retried_then_reraised(self, fake_db_clock: FakeClock) -> None:
        """A status exception is retried, then re-raised unchanged when retries run out.

        The exception already carries the state the unit should be in, so the retry loop must
        not replace it with a generic blocked status.
        """

        @MediaWiki._db_retry_deco
        def unreachable(self: MediaWiki) -> None:
            raise MediaWikiWaitingStatusException("Database cannot be reached", defer=True)

        with pytest.raises(MediaWikiWaitingStatusException, match="cannot be reached") as exc_info:
            unreachable(None)  # type: ignore[arg-type]

        assert exc_info.value.defer is True
        assert fake_db_clock.now >= constants.DB_CHECK_TIMEOUT


class TestInstall:
    def test_retries_then_raises_on_persistent_failure(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mediawiki_container: testing.Container,
        execs: set[testing.Exec],
        mocker: MockerFixture,
    ) -> None:
        """Test that a persistently failing install is retried the expected number of times before raising."""
        mock_sleep = mocker.patch("mediawiki._core.time.sleep")

        failing_execs = {
            e
            for e in execs
            if e.command_prefix != ExecCmd.MAINTENANCE_INSTALL_PRE_CONFIGURED.value
        }
        failing_execs.add(
            testing.Exec(
                ExecCmd.MAINTENANCE_INSTALL_PRE_CONFIGURED.value,
                return_code=1,
                stdout="",
                stderr="Mocked transient install failure",
            )
        )
        mediawiki_container = dataclasses.replace(mediawiki_container, execs=failing_execs)
        state_in = dataclasses.replace(active_state, containers=[mediawiki_container])
        with (
            ctx(ctx.on.update_status(), state_in) as mgr,
            pytest.raises(MediaWikiInstallError, match="MediaWiki installation failed"),
        ):
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())

        install_prefix = set(ExecCmd.MAINTENANCE_INSTALL_PRE_CONFIGURED.value)
        attempts = sum(
            1
            for cmd in ctx.exec_history[Charm._CONTAINER_NAME]
            if install_prefix <= set(cmd.command)
        )
        assert attempts == constants.INSTALL_MAX_ATTEMPTS
        # A short delay is taken between each attempt, but not after the final one.
        assert mock_sleep.call_count == constants.INSTALL_MAX_ATTEMPTS - 1

    def test_retries_then_succeeds(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mocker: MockerFixture,
    ) -> None:
        """Test that an install which fails before succeeding completes without raising."""
        mock_sleep = mocker.patch("mediawiki._core.time.sleep")

        install_attempts = 0

        def fake_run(self_, args, *_args, **_kwargs):
            nonlocal install_attempts
            if args and args[0] == "installPreConfigured":
                install_attempts += 1
                if install_attempts < constants.INSTALL_MAX_ATTEMPTS:
                    return CommandExecResult(
                        return_code=1, stdout="", stderr="Mocked transient install failure"
                    )
            return CommandExecResult(return_code=0, stdout="ok", stderr="")

        mocker.patch.object(
            MediaWiki, "_run_maintenance_script", autospec=True, side_effect=fake_run
        )

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())

        assert install_attempts == constants.INSTALL_MAX_ATTEMPTS
        assert mock_sleep.call_count == constants.INSTALL_MAX_ATTEMPTS - 1

    def test_resets_partial_schema_before_retry(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mocker: MockerFixture,
    ) -> None:
        """Test that a failed first-time install is cleaned up before retrying."""
        mock_sleep = mocker.patch("mediawiki._core.time.sleep")
        mocker.patch.object(MediaWiki, "_is_database_empty", autospec=True, return_value=True)
        mock_reset = mocker.patch.object(
            MediaWiki, "_reset_partially_initialized_database", autospec=True
        )
        install_attempts = 0

        def fake_run(self_, args, *_args, **_kwargs):
            nonlocal install_attempts
            if args and args[0] == "installPreConfigured":
                install_attempts += 1
                if install_attempts == 1:
                    return CommandExecResult(
                        return_code=1,
                        stdout="",
                        stderr="Mocked transient install failure",
                    )
            return CommandExecResult(return_code=0, stdout="ok", stderr="")

        mocker.patch.object(
            MediaWiki, "_run_maintenance_script", autospec=True, side_effect=fake_run
        )

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())

        assert install_attempts == 2
        mock_reset.assert_called_once()
        mock_sleep.assert_called_once()

    def test_does_not_reset_non_empty_database_before_retry(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mocker: MockerFixture,
    ) -> None:
        """Test that install retry does not reset a database that started non-empty."""
        mocker.patch("mediawiki._core.time.sleep")
        mocker.patch.object(MediaWiki, "_is_database_empty", autospec=True, return_value=False)
        mock_reset = mocker.patch.object(
            MediaWiki, "_reset_partially_initialized_database", autospec=True
        )
        mock_update = mocker.patch.object(MediaWiki, "update_database_schema", autospec=True)
        install_attempts = 0

        def fake_run(self_, args, *_args, **_kwargs):
            nonlocal install_attempts
            if args and args[0] == "installPreConfigured":
                install_attempts += 1
                if install_attempts == 1:
                    return CommandExecResult(
                        return_code=1,
                        stdout="",
                        stderr="Mocked transient install failure",
                    )
            return CommandExecResult(return_code=0, stdout="ok", stderr="")

        mocker.patch.object(
            MediaWiki, "_run_maintenance_script", autospec=True, side_effect=fake_run
        )

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())

        assert install_attempts == 2
        mock_reset.assert_not_called()
        assert mock_update.call_count == 2

    def test_status_during_install_then_generic_before_settings(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mocker: MockerFixture,
    ) -> None:
        """The unit reports the install while it runs, then the generic message before settings."""
        observed: dict[str, ops.StatusBase] = {}

        def fake_run(self_, args, *_args, **_kwargs):
            if args and args[0] == "installPreConfigured":
                observed["install"] = self_._charm.unit.status
            return CommandExecResult(return_code=0, stdout="ok", stderr="")

        mocker.patch.object(
            MediaWiki, "_run_maintenance_script", autospec=True, side_effect=fake_run
        )
        real_settings = MediaWiki._settings_reconciliation

        def fake_settings(self_, *args, **kwargs):
            # Only the pass after the install is of interest; the first pass precedes it.
            if "install" in observed and "after_install" not in observed:
                observed["after_install"] = self_._charm.unit.status
            return real_settings(self_, *args, **kwargs)

        mocker.patch.object(
            MediaWiki, "_settings_reconciliation", autospec=True, side_effect=fake_settings
        )

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())

        assert observed["install"] == ops.MaintenanceStatus("Installing MediaWiki")
        assert observed["after_install"] == ops.MaintenanceStatus(RECONCILING_STATUS_MESSAGE)


class TestStatusManager:
    """Tests for the scoped maintenance status manager on the charm base."""

    def test_top_level_step_falls_back_to_generic(
        self, ctx: testing.Context, active_state: testing.State
    ) -> None:
        """Leaving a top-level step restores the generic reconciling message."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            with mgr.charm.maintenance_status("Doing something slow"):
                assert mgr.charm.unit.status == ops.MaintenanceStatus("Doing something slow")
            assert mgr.charm.unit.status == ops.MaintenanceStatus(RECONCILING_STATUS_MESSAGE)

    def test_nested_step_restores_parent_message(
        self, ctx: testing.Context, active_state: testing.State
    ) -> None:
        """Leaving a nested step restores the enclosing step's message, not the generic one."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            with mgr.charm.maintenance_status("Outer step"):
                with mgr.charm.maintenance_status("Inner step"):
                    assert mgr.charm.unit.status == ops.MaintenanceStatus("Inner step")
                assert mgr.charm.unit.status == ops.MaintenanceStatus("Outer step")
            assert mgr.charm.unit.status == ops.MaintenanceStatus(RECONCILING_STATUS_MESSAGE)

    def test_foreign_status_set_inside_step_is_left_alone(
        self, ctx: testing.Context, active_state: testing.State
    ) -> None:
        """A status set by something other than the manager is not overwritten on exit.

        This covers the non-leader install wait, which sets a WaitingStatus directly.
        """
        with ctx(ctx.on.update_status(), active_state) as mgr:
            with mgr.charm.maintenance_status("Installing MediaWiki"):
                mgr.charm.unit.status = ops.WaitingStatus("Waiting for leader to do something")
            assert mgr.charm.unit.status == ops.WaitingStatus("Waiting for leader to do something")

    def test_status_restored_when_step_raises(
        self, ctx: testing.Context, active_state: testing.State
    ) -> None:
        """The manager restores the parent message even when the step raises."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            with (
                pytest.raises(ValueError, match="boom"),
                mgr.charm.maintenance_status("Failing step"),
            ):
                raise ValueError("boom")
            assert mgr.charm.unit.status == ops.MaintenanceStatus(RECONCILING_STATUS_MESSAGE)


class TestMediaWikiSecrets:
    def test_generate_returns_instance(self) -> None:
        """Test that generate() returns a MediaWikiSecrets instance."""
        result = MediaWikiSecrets.generate()
        assert isinstance(result, MediaWikiSecrets)

    def test_generate_fields_are_nonempty_strings(self) -> None:
        """Test that generated secrets are non-empty strings."""
        result = MediaWikiSecrets.generate()
        assert isinstance(result.secret_key, str) and len(result.secret_key) > 0
        assert isinstance(result.session_secret, str) and len(result.session_secret) > 0
        assert isinstance(result.authentication_token_version, str)
        assert len(result.authentication_token_version) > 0

    def test_generate_fields_have_sufficient_entropy(self) -> None:
        """Test that generated secrets are long enough to be considered secure."""
        result = MediaWikiSecrets.generate()
        # token_urlsafe(64) produces at least 64 bytes of entropy
        assert len(result.secret_key) >= 64
        assert len(result.session_secret) >= 64
        assert len(result.authentication_token_version) >= 64

    def test_generate_fields_differ_from_each_other(self) -> None:
        """Test that secret_key and session_secret are not the same value."""
        result = MediaWikiSecrets.generate()
        assert result.secret_key != result.session_secret

    def test_generate_produces_unique_secrets_on_each_call(self) -> None:
        """Test that two calls to generate() return different values."""
        first = MediaWikiSecrets.generate()
        second = MediaWikiSecrets.generate()
        assert first.secret_key != second.secret_key
        assert first.session_secret != second.session_secret
        assert first.authentication_token_version != second.authentication_token_version

    def test_to_local_settings_values_match_fields(self) -> None:
        """Test that to_local_settings() values correspond to the dataclass fields."""
        result = MediaWikiSecrets(
            secret_key="test-key",
            session_secret="test-session",
            saml_secret_salt="test-salt",
            authentication_token_version="test-token-version",
        )  # nosec: B106
        settings = result.to_local_settings()
        assert settings["$wgSecretKey"] == "test-key"
        assert settings["$wgSessionSecret"] == "test-session"
        assert settings["$wgAuthenticationTokenVersion"] == "test-token-version"

    def test_juju_secret_round_trip(self) -> None:
        """Test that all generated fields survive storage in the shared secret."""
        generated = MediaWikiSecrets.generate()
        assert MediaWikiSecrets.from_juju_secret(generated.to_juju_secret()) == generated


class TestS3Settings:
    def test_no_s3_relation_disables_uploads(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_s3: MockType,
    ) -> None:
        """Test that uploads are disabled when no S3 relation exists."""
        mock_s3.has_relation.return_value = False

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        late_settings = (
            state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
            / "etc/mediawiki/LateSettings.php"
        ).read_text()

        assert "$wgEnableUploads = false;" in late_settings
        assert "wfLoadExtension( 'AWS' );" not in late_settings

    def test_s3_relation_loads_aws_extension_with_credentials(
        self,
        ctx: testing.Context,
        active_state: testing.State,
    ) -> None:
        """Test that the AWS extension and credentials are rendered in LateSettings.php when S3 is configured."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        late_settings = (
            state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
            / "etc/mediawiki/LateSettings.php"
        ).read_text()

        assert "wfLoadExtension( 'AWS' );" in late_settings
        assert "'key' => 'mocked-access-key'" in late_settings
        assert "'secret' => 'mocked-secret-key'" in late_settings
        assert "$wgAWSBucketName = 'mocked-bucket'" in late_settings
        assert "$wgFileBackends['s3']['endpoint'] = 'mocked-s3-endpoint:9000'" in late_settings
        assert "$wgEnableUploads = false;" not in late_settings

    def test_s3_defaults_to_eu_west_1_region_when_none_set(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_s3: MockType,
    ) -> None:
        """Test that eu-west-1 is used as the default region when none is specified in the S3 relation data."""
        mock_s3.get_relation_data.return_value = S3ConnectionInfo.model_validate(
            {
                "endpoint": "mocked-s3-endpoint:9000",
                "access-key": "mocked-access-key",
                "secret-key": "mocked-secret-key",
                "bucket": "mocked-bucket",
            }
        )

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        late_settings = (
            state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
            / "etc/mediawiki/LateSettings.php"
        ).read_text()

        assert "$wgAWSRegion = 'eu-west-1'" in late_settings

    def test_s3_custom_region_is_used(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_s3: MockType,
    ) -> None:
        """Test that a custom region from the S3 relation data is written to LateSettings.php."""
        mock_s3.get_relation_data.return_value = S3ConnectionInfo.model_validate(
            {
                "endpoint": "mocked-s3-endpoint:9000",
                "access-key": "mocked-access-key",
                "secret-key": "mocked-secret-key",
                "bucket": "mocked-bucket",
                "region": "us-east-1",
            }
        )

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        late_settings = (
            state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
            / "etc/mediawiki/LateSettings.php"
        ).read_text()

        assert "$wgAWSRegion = 'us-east-1'" in late_settings
        assert "$wgAWSRegion = 'eu-west-1'" not in late_settings

    def test_s3_path_style_endpoint_is_set(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_s3: MockType,
    ) -> None:
        """Test that path-style endpoint is configured in LateSettings.php when s3-uri-style is 'path'."""
        mock_s3.get_relation_data.return_value = S3ConnectionInfo.model_validate(
            {
                "endpoint": "mocked-s3-endpoint:9000",
                "access-key": "mocked-access-key",
                "secret-key": "mocked-secret-key",
                "bucket": "mocked-bucket",
                "s3-uri-style": "path",
            }
        )

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        late_settings = (
            state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
            / "etc/mediawiki/LateSettings.php"
        ).read_text()

        assert "$wgFileBackends['s3']['use_path_style_endpoint'] = true;" in late_settings

    def test_s3_host_style_does_not_set_path_style_endpoint(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_s3: MockType,
    ) -> None:
        """Test that use_path_style_endpoint is not set when s3-uri-style is 'host'."""
        mock_s3.get_relation_data.return_value = S3ConnectionInfo.model_validate(
            {
                "endpoint": "mocked-s3-endpoint:9000",
                "access-key": "mocked-access-key",
                "secret-key": "mocked-secret-key",
                "bucket": "mocked-bucket",
                "s3-uri-style": "host",
            }
        )

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        late_settings = (
            state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
            / "etc/mediawiki/LateSettings.php"
        ).read_text()

        assert "use_path_style_endpoint" not in late_settings

    def test_incomplete_s3_relation_data_disables_uploads(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_s3: MockType,
    ) -> None:
        """Test that uploads are disabled when S3 relation data is incomplete, and a block is raised."""
        # Mock get relation data to raise block status
        mock_s3.get_relation_data.side_effect = MediaWikiBlockedStatusException(
            "Mocked block status"
        )

        with ctx(ctx.on.update_status(), active_state) as mgr:
            with pytest.raises(MediaWikiBlockedStatusException, match="Mocked block status"):
                mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        late_settings = (
            state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
            / "etc/mediawiki/LateSettings.php"
        ).read_text()

        assert "$wgEnableUploads = false;" in late_settings
        assert "wfLoadExtension( 'AWS' );" not in late_settings


class TestCacheSettings:
    """Tests for Valkey cache and job runner configuration in LateSettings.php."""

    def _get_late_settings(self, ctx: testing.Context, state_out: testing.State) -> str:
        return (
            state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
            / "etc/mediawiki/LateSettings.php"
        ).read_text()

    @pytest.mark.parametrize(
        "error",
        [
            MediaWikiBlockedStatusException("Valkey relation is required."),
            MediaWikiWaitingStatusException("Valkey relation is not ready."),
        ],
    )
    @pytest.mark.parametrize(
        "mode", [OperationMode.NORMAL, OperationMode.MAINTENANCE, OperationMode.DATABASE_UPDATE]
    )
    def test_unavailable_valkey_preserves_settings_and_stops_services(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_valkey: MockType,
        error: MediaWikiBlockedStatusException | MediaWikiWaitingStatusException,
        mode: OperationMode,
        mocker: MockerFixture,
    ) -> None:
        """Losing Valkey stops the workload without switching storage backends."""
        state = dataclasses.replace(
            active_state, unit_status=MaintenanceStatus(RECONCILING_STATUS_MESSAGE)
        )
        with ctx(ctx.on.update_status(), state) as mgr:
            mediawiki = mgr.charm.mediawiki
            mocker.patch.object(
                mediawiki._peers,
                "reconciliation_state",
                autospec=True,
                return_value=make_mediawiki_peer_state(
                    maintenance_enabled=mode is OperationMode.MAINTENANCE,
                    database_update_requested=mode is OperationMode.DATABASE_UPDATE,
                ),
            )
            mediawiki.reconciliation()
            settings = mediawiki._late_settings_file.read_text()
            runner_config = mediawiki._job_runner_config.read_text()
            mock_valkey.ensure_ready.side_effect = error

            with pytest.raises(type(error)):
                mediawiki.reconciliation()
            assert mediawiki._late_settings_file.read_text() == settings
            assert mediawiki._job_runner_config.read_text() == runner_config
            for service in (
                MediaWiki._SERVICE_NAME,
                MediaWiki._PHP_FPM_SERVICE_NAME,
                *MediaWiki._JOB_SERVICES,
            ):
                assert not mediawiki._container.get_service(service).is_running()
            for check in mediawiki._MEDIAWIKI_CHECKS:
                assert mediawiki._container.get_check(check).status == pebble.CheckStatus.INACTIVE

            mock_valkey.ensure_ready.side_effect = None
            mediawiki.reconciliation()
            state_out = mgr.run()

        container = state_out.get_container(Charm._CONTAINER_NAME)
        for service in (
            MediaWiki._SERVICE_NAME,
            MediaWiki._PHP_FPM_SERVICE_NAME,
        ):
            assert container.service_statuses[service] == pebble.ServiceStatus.ACTIVE
        for service in MediaWiki._JOB_SERVICES:
            assert container.service_statuses.get(service, pebble.ServiceStatus.INACTIVE) == (
                pebble.ServiceStatus.ACTIVE
                if mode.allows_job_workers
                else pebble.ServiceStatus.INACTIVE
            )

    def test_valkey_available_sets_valkey_cache(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_valkey: MockType,
        valkey_connection: ValkeyConnectionInfo,
    ) -> None:
        """Test that Valkey cache settings are rendered when Valkey is available."""
        mock_valkey.get_connection_info.return_value = valkey_connection

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        late_settings = self._get_late_settings(ctx, state_out)
        assert "$wgMainCacheType = 'redis';" in late_settings
        assert "$wgSessionCacheType = 'redis';" in late_settings
        assert "'servers'              => [ 'valkey-host:6379' ]" in late_settings

    def test_valkey_available_sets_job_queue(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_valkey: MockType,
        valkey_connection: ValkeyConnectionInfo,
    ) -> None:
        """Test that the Valkey job queue settings are rendered in LateSettings.php."""
        mock_valkey.get_connection_info.return_value = valkey_connection

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        late_settings = self._get_late_settings(ctx, state_out)
        assert "$wgJobRunRate = 0;" in late_settings
        assert "$wgJobTypeConf['default']" in late_settings
        assert "'class'          => 'JobQueueRedis'" in late_settings
        assert "'redisServer'    => 'valkey-host:6379'" in late_settings

    def test_valkey_available_writes_job_runner_config(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_valkey: MockType,
        valkey_connection: ValkeyConnectionInfo,
    ) -> None:
        """Test that the job runner config JSON file is written when Valkey is available."""
        mock_valkey.get_connection_info.return_value = valkey_connection

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        container_fs = state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
        config_path = container_fs / constants.JOB_RUNNER_CONFIG_PATH.lstrip("/")
        assert config_path.exists(), (
            "JobRunnerConfig.json should be written when Valkey is available"
        )

        config = json.loads(config_path.read_text())
        assert config["redis"]["aggregators"] == ["valkey-host:6379"]
        assert config["redis"]["queues"] == ["valkey-host:6379"]
        assert config["redis"]["password"] == ["valkey-user", "valkey-password"]
        assert "tls" not in config["redis"]

    @pytest.mark.parametrize(
        "changes",
        [
            {"host": "other-valkey-host"},
            {"username": "other-valkey-user"},
            {"password": "other-valkey-password"},  # nosec: B105
            {"tls": True},
        ],
    )
    def test_job_runner_config_change_restarts_runners(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_valkey: MockType,
        valkey_connection: ValkeyConnectionInfo,
        changes: dict,
    ) -> None:
        """Only a changed job runner configuration owes the runners a restart."""
        mock_valkey.get_connection_info.return_value = valkey_connection

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mediawiki = mgr.charm.mediawiki
            config = mgr.charm.load_charm_config()
            secrets = MediaWikiSecrets.generate()
            mediawiki._settings_reconciliation(config, secrets)
            assert set(MediaWiki._JOB_SERVICES) <= mediawiki.pending_service_restarts()

            mediawiki.clear_service_restart()
            changed_config = config.model_copy(update={"mediawiki_debug_log": True})
            assert mediawiki._settings_reconciliation(changed_config, secrets) is True
            assert not mediawiki.service_restart_pending()

            mediawiki.clear_service_restart()
            mock_valkey.get_connection_info.return_value = dataclasses.replace(
                valkey_connection, **changes
            )
            mediawiki._settings_reconciliation(changed_config, secrets)
            assert set(MediaWiki._JOB_SERVICES) <= mediawiki.pending_service_restarts()

    def test_valkey_available_sets_authenticated_tls_cache(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_valkey: MockType,
    ) -> None:
        """Valkey credentials and TLS transport are rendered for every consumer."""
        mock_valkey.get_connection_info.return_value = ValkeyConnectionInfo(
            host="valkey-primary",
            port=6380,
            username="valkey-user",
            password="valkey-password",  # nosec: B106
            tls=True,
            tls_ca="valkey-ca",
        )

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        container_fs = state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
        late_settings = self._get_late_settings(ctx, state_out)
        assert "tls://valkey-primary:6380" in late_settings
        assert "'password'             => [ 'valkey-user', 'valkey-password' ]" in late_settings
        assert "'username'" not in late_settings

        ca_path = (
            container_fs / certificate_transfer.CertificateTransfer.CA_CERTIFICATE_PATH.lstrip("/")
        )
        assert ca_path.read_text() == "valkey-ca\n"

        runner_config = json.loads(
            (container_fs / constants.JOB_RUNNER_CONFIG_PATH.lstrip("/")).read_text()
        )
        assert runner_config["redis"]["aggregators"] == ["valkey-primary:6380"]
        assert runner_config["redis"]["password"] == ["valkey-user", "valkey-password"]
        assert runner_config["redis"]["tls"] == {}

    def test_valkey_credentials_are_escaped(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_valkey: MockType,
    ) -> None:
        """Valkey credentials are escaped before entering PHP settings."""
        mock_valkey.get_connection_info.return_value = ValkeyConnectionInfo(
            host="valkey-primary",
            port=6379,
            username="user'\\name",
            password="pass'\\word",  # nosec: B106
            tls=False,
        )

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        late_settings = self._get_late_settings(ctx, state_out)
        assert "user\\'\\\\name" in late_settings
        assert "pass\\'\\\\word" in late_settings


class TestSamlSettings:
    """Tests for SAML configuration using the required Valkey session store."""

    def _get_late_settings(self, ctx: testing.Context, state_out: testing.State) -> str:
        return (
            state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
            / "etc/mediawiki/LateSettings.php"
        ).read_text()

    @pytest.fixture(autouse=True)
    def saml_relation_data(self, mock_saml: MockType) -> MockType:
        """Configure the SAML mock to return valid relation data with endpoints."""
        from unittest.mock import MagicMock

        saml_data = MagicMock()
        saml_data.entity_id = "https://login.example.com"
        saml_data.endpoints = [
            MagicMock(
                name="SingleSignOnService",
                url="https://login.example.com/sso",
                binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect",
                response_url=None,
            )
        ]
        saml_data.certificates = ("FAKECERT",)
        mock_saml.get_relation_data.return_value = saml_data
        return mock_saml

    def test_saml_with_valkey_available_writes_config_files(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_valkey: MockType,
        valkey_connection: ValkeyConnectionInfo,
    ) -> None:
        """Test that SimpleSAMLphp config files are written when SAML and Valkey are both available."""
        mock_valkey.get_connection_info.return_value = valkey_connection

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        container_fs = state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)

        authsources = container_fs / "etc/simplesamlphp/authsources.php"
        assert authsources.exists(), "authsources.php should be written when SAML is configured"
        assert "'default-sp'" in authsources.read_text()

        config_php = container_fs / "etc/simplesamlphp/charm-config.php"
        assert config_php.exists(), "charm-config.php should be written when Valkey is available"
        config_content = config_php.read_text()
        assert "$config['store.type'] = 'redis';" in config_content
        assert "$config['store.redis.host'] = 'valkey-host';" in config_content
        assert "$config['store.redis.port'] = 6379;" in config_content
        assert "$config['store.redis.prefix'] = 'SimpleSAMLphp';" in config_content
        assert "$config['application'] = [ 'baseURL' =>" in config_content
        assert "store.redis.tls" not in config_content
        assert "store.redis.ca_certificate" not in config_content

        metadata = container_fs / "etc/simplesamlphp/metadata/saml20-idp-remote.php"
        assert metadata.exists(), "saml20-idp-remote.php should be written"

    def test_saml_with_tls_valkey_writes_verified_tls_configuration(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_valkey: MockType,
    ) -> None:
        """Test that SimpleSAMLphp verifies a TLS-enabled Valkey store."""
        mock_valkey.get_connection_info.return_value = ValkeyConnectionInfo(
            host="valkey-primary",
            port=6380,
            username="valkey-user",
            password="valkey-password",  # nosec: B106
            tls=True,
        )

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        container_fs = state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
        config_content = (container_fs / "etc/simplesamlphp/charm-config.php").read_text()
        assert "$config['store.redis.host'] = 'valkey-primary';" in config_content
        assert "$config['store.redis.port'] = 6380;" in config_content
        assert "$config['store.redis.username'] = 'valkey-user';" in config_content
        assert "$config['store.redis.password'] = 'valkey-password';" in config_content
        assert "$config['store.redis.tls'] = true;" in config_content

    def test_saml_with_valkey_available_loads_extension(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_valkey: MockType,
        valkey_connection: ValkeyConnectionInfo,
    ) -> None:
        """Test that SimpleSAMLphp extension is loaded in LateSettings when SAML and Valkey are available."""
        mock_valkey.get_connection_info.return_value = valkey_connection

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        late_settings = self._get_late_settings(ctx, state_out)
        assert "wfLoadExtension( 'SimpleSAMLphp' );" in late_settings
        assert "wfLoadExtension( 'PluggableAuth' );" in late_settings

    @pytest.mark.parametrize(
        "url_origin, expected_base_url",
        [
            # Protocol-neutral origins are interpreted as HTTPS.
            ("//wiki.example.com", "https://wiki.example.com"),
            ("//wiki.example.com:8443", "https://wiki.example.com:8443"),
            # Explicit HTTPS origins are used as-is.
            ("https://wiki.example.com", "https://wiki.example.com"),
        ],
    )
    def test_saml_with_https_url_origin_writes_config(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_valkey: MockType,
        valkey_connection: ValkeyConnectionInfo,
        url_origin: str,
        expected_base_url: str,
    ) -> None:
        """Test that an HTTPS (or protocol-neutral) url-origin yields an HTTPS SimpleSAMLphp config."""
        mock_valkey.get_connection_info.return_value = valkey_connection
        state_in = dataclasses.replace(
            active_state, config={**active_state.config, "url-origin": url_origin}
        )

        with ctx(ctx.on.update_status(), state_in) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        container_fs = state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
        config_php = container_fs / "etc/simplesamlphp/charm-config.php"
        assert config_php.exists(), "charm-config.php should be written for an HTTPS url-origin"
        config_content = config_php.read_text()
        assert (
            f"$config['application'] = [ 'baseURL' => '{expected_base_url}' ];" in config_content
        )
        assert f"$config['baseurlpath'] = '{expected_base_url}/w/simplesaml/';" in config_content

        # The SP entityID must use the normalized origin, never the raw (possibly
        # protocol-relative) url-origin value.
        authsources = container_fs / "etc/simplesamlphp/authsources.php"
        assert f"'entityID' => '{expected_base_url}'," in authsources.read_text()

    @pytest.mark.parametrize(
        "url_origin",
        [
            "http://wiki.example.com",
            "http://wiki.example.com:8080",
        ],
    )
    def test_saml_with_non_https_url_origin_raises_blocked(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_valkey: MockType,
        valkey_connection: ValkeyConnectionInfo,
        url_origin: str,
    ) -> None:
        """Test that a non-HTTPS url-origin blocks SAML and does not write charm-config.php."""
        mock_valkey.get_connection_info.return_value = valkey_connection
        state_in = dataclasses.replace(
            active_state, config={**active_state.config, "url-origin": url_origin}
        )

        with ctx(ctx.on.update_status(), state_in) as mgr:
            with pytest.raises(MediaWikiBlockedStatusException, match="HTTPS"):
                mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        container_fs = state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
        config_php = container_fs / "etc/simplesamlphp/charm-config.php"
        assert not config_php.exists(), (
            "charm-config.php should not be written for a non-HTTPS url-origin"
        )

    def test_saml_settings_preserved_without_valkey(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_valkey: MockType,
        valkey_connection: ValkeyConnectionInfo,
    ) -> None:
        """Losing Valkey leaves the SAML configuration unchanged."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mock_valkey.get_connection_info.return_value = valkey_connection
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            with mgr.charm.mediawiki._container.pull(
                "/etc/simplesamlphp/charm-config.php"
            ) as config:
                original_config = config.read()
                assert "store.redis.host" in original_config
            mock_valkey.ensure_ready.side_effect = MediaWikiBlockedStatusException(
                "Valkey relation is required."
            )
            with pytest.raises(MediaWikiBlockedStatusException):
                mgr.charm.mediawiki.reconciliation()
            state_out = mgr.run()

        container_fs = state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
        config_php = container_fs / "etc/simplesamlphp/charm-config.php"
        assert config_php.read_text() == original_config

    def test_no_saml_no_simplesamlphp(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_saml: MockType,
        mock_valkey: MockType,
        valkey_connection: ValkeyConnectionInfo,
    ) -> None:
        """Test that no SimpleSAMLphp config is written when SAML is not configured."""
        mock_saml.get_relation_data.return_value = None
        mock_valkey.get_connection_info.return_value = valkey_connection

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        container_fs = state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
        late_settings = self._get_late_settings(ctx, state_out)

        assert "wfLoadExtension( 'SimpleSAMLphp' )" not in late_settings
        assert not (container_fs / "etc/simplesamlphp/authsources.php").exists()


def validate_container(
    ctx: testing.Context,
    state_out: testing.State,
    expect_composer: bool = False,
    meta: dict | None = None,
    expect_read_only_db: bool = False,
) -> None:
    """Helper function to validate the container state.

    Args:
        state_out: The state output from the charm.
        expect_composer: Whether the composer.user.json file is expected to be present.
    """
    if meta is None:
        meta = {}

    container_fs = state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)

    # Octal mode overrides for files that differ from the default 0o640.
    mode_overrides = {"home/webroot_owner/.ssh/config": 0o600}
    files = [
        "var/www/html/robots.txt",
        "var/www/html/w/LocalSettings.php",
        "etc/mediawiki/UserSettings.php",
        "etc/mediawiki/LateSettings.php",
        "home/webroot_owner/.ssh/config",
    ]

    if expect_composer:
        files.append("var/www/html/w/composer.user.json")

    for file in files:
        assert (container_fs / file).exists(), f"{file} does not exist in container filesystem"
        assert (container_fs / file).stat().st_mode & 0o777 == mode_overrides.get(file, 0o640), (
            f"{file} does not have correct permissions"
        )

    # Revert to metadata defaults for config values if not provided in state_out
    config = meta.get("config", {}).get("options", {})
    assert (container_fs / "var/www/html/robots.txt").read_text() == state_out.config.get(
        "robots-txt", config.get("robots-txt", {}).get("default", "")
    ), "robots.txt content does not match config"
    assert (container_fs / "etc/mediawiki/UserSettings.php").read_text() == state_out.config.get(
        "local-settings", config.get("local-settings", {}).get("default", "")
    ), "UserSettings.php content does not match config"

    ro_db_settings = [
        "$adminTask = ( PHP_SAPI === 'cli' || defined( 'MEDIAWIKI_INSTALL' ) );",
        "$wgReadOnly = $adminTask ? false : 'Ongoing database update';",
    ]

    if expect_read_only_db:
        for setting in ro_db_settings:
            assert setting in (container_fs / "etc/mediawiki/LateSettings.php").read_text(), (
                f"Expected read-only database setting not found in LateSettings.php: {setting}"
            )
    else:
        late_settings_content = (container_fs / "etc/mediawiki/LateSettings.php").read_text()
        for setting in ro_db_settings:
            assert setting not in late_settings_content, (
                f"Did not expect read-only database setting in LateSettings.php: {setting}"
            )

    try:
        composer_content = (container_fs / "var/www/html/w/composer.user.json").read_text()
    except FileNotFoundError:
        composer_content = "{}"
    raw_composer = state_out.config.get("composer", "{}")
    assert isinstance(raw_composer, str), "Expected composer config to be a string"
    expected_composer = json.loads(raw_composer) if raw_composer else {}
    assert json.loads(composer_content) == expected_composer, (
        "composer.user.json content does not match config"
    )


class TestComposerLockSync:
    """Tests for composer lock file synchronisation between leader and non-leader units."""

    @pytest.fixture(autouse=True)
    def _database_initialized(self, mock_database_cursor: MockType) -> None:
        """Pretend the database is already initialized so _install() is never entered."""
        mock_database_cursor.fetchone.return_value = ("installed_flag",)

    @pytest.mark.parametrize("leader_inputs", ["stale", "no-hash", "neither"])
    @pytest.mark.parametrize(
        "config",
        [
            {},
            {"composer": '{"require": {"mediawiki/example": "^1.0"}}'},
            {"local-settings": "<?php\n$wgSitename = 'Changed';\n"},
        ],
    )
    def test_non_leader_refresh_recovers_before_leader_publication(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        mediawiki_replica_relation: testing.PeerRelation,
        mocker: MockerFixture,
        leader_inputs: str,
        config: dict,
    ) -> None:
        """An empty replacement starts serving before the leader reconciles new config."""
        app_data = {}
        if leader_inputs in ("stale", "no-hash"):
            app_data[mediawiki_peers.MediaWikiPeers.COMPOSER_LOCK_KEY] = MOCK_COMPOSER_LOCK
        if leader_inputs == "stale":
            app_data[mediawiki_peers.MediaWikiPeers.LEADER_STATE_HASH_KEY] = "stale"
        relation = dataclasses.replace(mediawiki_replica_relation, local_app_data=app_data)
        state_in = dataclasses.replace(
            configured_state,
            leader=False,
            config=config,
            relations=[
                relation,
                *(item for item in configured_state.relations if item.id != relation.id),
            ],
        )
        with ctx(ctx.on.update_status(), state_in) as mgr:
            mediawiki = mgr.charm.mediawiki
            assert not mediawiki._local_settings_file.exists()
            composer = mocker.spy(mediawiki, "_run_cli")
            assert mediawiki.reconciliation() is OperationMode.NORMAL
            assert mediawiki._local_settings_file.exists()
            assert any(
                call.args[0] == list(ExecCmd.COMPOSER_UPDATE.value)
                for call in composer.call_args_list
            ) == bool(json.loads(config.get("composer", "{}")))
            state_out = mgr.run()

        container = state_out.get_container(Charm._CONTAINER_NAME)
        for service in (MediaWiki._SERVICE_NAME, MediaWiki._PHP_FPM_SERVICE_NAME):
            assert container.service_statuses[service] == pebble.ServiceStatus.ACTIVE
        assert state_out.get_relation(relation.id).local_app_data == app_data

    def test_non_leader_refresh_waits_for_missing_lock_with_matching_hash(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        mocker: MockerFixture,
    ) -> None:
        """A missing lock alone must not opt an empty workload into local resolution."""
        state_in = dataclasses.replace(configured_state, leader=False)
        with ctx(ctx.on.update_status(), state_in) as mgr:
            mediawiki = mgr.charm.mediawiki
            peer_state = dataclasses.replace(
                mediawiki._peers.reconciliation_state(),
                leader_state_hash=mgr.charm.load_charm_config().state_hash,
                composer_lock=None,
            )
            mocker.patch.object(
                mediawiki._peers, "reconciliation_state", autospec=True, return_value=peer_state
            )
            with pytest.raises(MediaWikiWaitingStatusException, match="composer lock"):
                mediawiki.reconciliation()
            assert not mediawiki._user_composer_file.exists()
            assert not mediawiki._local_settings_file.exists()

    @pytest.mark.parametrize(
        ("existing_file", "running_service"),
        [("settings", None), ("composer", None), (None, "mediawiki"), (None, "php-fpm")],
    )
    def test_non_leader_refresh_keeps_configured_or_running_units_gated(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        existing_file: str | None,
        running_service: str | None,
        mocker: MockerFixture,
    ) -> None:
        """Recovery requires missing settings and Composer config with stopped web services."""
        state_in = dataclasses.replace(configured_state, leader=False)
        with ctx(ctx.on.update_status(), state_in) as mgr:
            mediawiki = mgr.charm.mediawiki
            if existing_file == "settings":
                mediawiki._local_settings_file.write_text("<?php\n")
            elif existing_file == "composer":
                mediawiki._user_composer_file.write_text("{}")
            elif running_service is not None:
                mediawiki._container.add_layer(
                    "existing",
                    {
                        "services": {
                            running_service: {
                                "override": "replace",
                                "command": "unused",
                                "startup": "disabled",
                            }
                        }
                    },
                )
                mediawiki._container.start(running_service)
            composer = mocker.spy(mediawiki, "_composer_reconciliation")
            with pytest.raises(MediaWikiWaitingStatusException, match="local settings"):
                mediawiki.reconciliation()
            composer.assert_not_called()
            if running_service is not None:
                assert mediawiki._container.get_service(running_service).is_running()

    @pytest.mark.parametrize(
        "mode",
        [
            OperationMode.MAINTENANCE,
            OperationMode.DATABASE_UPDATE,
            OperationMode.FORCE_RECONCILIATION,
        ],
    )
    def test_non_leader_refresh_preserves_coordinated_modes(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        mode: OperationMode,
        mocker: MockerFixture,
    ) -> None:
        """An empty workload must not bypass an application-wide operation."""
        state_in = dataclasses.replace(configured_state, leader=False)
        with ctx(ctx.on.update_status(), state_in) as mgr:
            mediawiki = mgr.charm.mediawiki
            peer_state = dataclasses.replace(
                mediawiki._peers.reconciliation_state(), operation_mode=mode
            )
            mocker.patch.object(
                mediawiki._peers, "reconciliation_state", autospec=True, return_value=peer_state
            )
            composer = mocker.spy(mediawiki, "_composer_reconciliation")
            with pytest.raises(MediaWikiWaitingStatusException, match="local settings"):
                mediawiki.reconciliation()
            composer.assert_not_called()

    @pytest.mark.parametrize("prerequisite", ["installation", "database", "peers", "secrets"])
    def test_non_leader_refresh_requires_existing_prerequisites(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        mock_database_cursor: MockType,
        mock_database: MockType,
        prerequisite: str,
        mocker: MockerFixture,
    ) -> None:
        """Bootstrap cannot bypass installation, relation, or secret requirements."""
        state_in = dataclasses.replace(configured_state, leader=False)
        if prerequisite == "installation":
            mock_database_cursor.fetchone.return_value = None
        elif prerequisite == "database":
            mock_database.is_relation_ready.return_value = False
        elif prerequisite == "peers":
            state_in = dataclasses.replace(
                state_in,
                relations=[r for r in state_in.relations if r.endpoint != "mediawiki-replica"],
            )
        else:
            state_in = dataclasses.replace(state_in, secrets=[])
        with ctx(ctx.on.update_status(), state_in) as mgr:
            mediawiki = mgr.charm.mediawiki
            composer = mocker.spy(mediawiki, "_composer_reconciliation")
            with pytest.raises((MediaWikiBlockedStatusException, MediaWikiWaitingStatusException)):
                mediawiki.reconciliation()
            composer.assert_not_called()

    def test_non_leader_refresh_converges_to_leader_lock(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        mediawiki_replica_relation: testing.PeerRelation,
        mocker: MockerFixture,
    ) -> None:
        """Recovery is temporary; a running replica later installs the authoritative lock."""
        state_in = dataclasses.replace(configured_state, leader=False)
        leader_lock = '{"packages": [], "_readme": ["Authoritative lock"]}'
        with ctx(ctx.on.update_status(), state_in) as mgr:
            mediawiki = mgr.charm.mediawiki
            cli = mocker.spy(mediawiki, "_run_cli")
            mediawiki.reconciliation()
            assert mediawiki._container.get_service("mediawiki").is_running()

            cli.reset_mock()
            with pytest.raises(MediaWikiWaitingStatusException, match="local settings"):
                mediawiki.reconciliation()
            assert not any(
                call.args[0] == list(ExecCmd.COMPOSER_UPDATE.value) for call in cli.call_args_list
            )
            assert mediawiki._container.get_service("mediawiki").is_running()

            peer_state = dataclasses.replace(
                mediawiki._peers.reconciliation_state(),
                composer_lock=leader_lock,
                leader_state_hash=mgr.charm.load_charm_config().state_hash,
            )
            mocker.patch.object(
                mediawiki._peers, "reconciliation_state", autospec=True, return_value=peer_state
            )
            mediawiki.reconciliation()
            assert mediawiki._composer_lock_file.read_text() == leader_lock
            assert any(
                call.args[0] == list(ExecCmd.COMPOSER_INSTALL.value) for call in cli.call_args_list
            )
            assert not any(
                call.args[0] == list(ExecCmd.COMPOSER_UPDATE.value) for call in cli.call_args_list
            )
            assert not mediawiki.localisation_rebuild_pending()
            for service in ("mediawiki", "php-fpm"):
                assert mediawiki._container.get_service(service).is_running()
            state_out = mgr.run()

        assert state_out.get_relation(mediawiki_replica_relation.id).local_app_data == {}

    def test_non_leader_refresh_waits_for_leader_after_failed_local_resolution(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        mocker: MockerFixture,
    ) -> None:
        """A failed recovery waits for leader state instead of retrying local resolution."""
        state_in = dataclasses.replace(configured_state, leader=False)
        with ctx(ctx.on.update_status(), state_in) as mgr:
            mediawiki = mgr.charm.mediawiki
            real_run_cli = mediawiki._run_cli

            def fail_composer(command, **kwargs):
                if command == list(ExecCmd.COMPOSER_UPDATE.value):
                    return CommandExecResult(
                        return_code=1, stdout="", stderr="Composer resolution failed"
                    )
                return real_run_cli(command, **kwargs)

            cli = mocker.patch.object(
                mediawiki,
                "_run_cli",
                autospec=True,
                side_effect=fail_composer,
            )
            with pytest.raises(MediaWikiBlockedStatusException, match="Composer update failed"):
                mediawiki.reconciliation()
            assert "_charm_error" in json.loads(mediawiki._user_composer_file.read_text())
            assert not mediawiki._local_settings_file.exists()

            cli.side_effect = real_run_cli
            cli.reset_mock()
            with pytest.raises(MediaWikiWaitingStatusException, match="local settings"):
                mediawiki.reconciliation()
            assert not any(
                call.args[0] == list(ExecCmd.COMPOSER_UPDATE.value) for call in cli.call_args_list
            )
            assert "_charm_error" in json.loads(mediawiki._user_composer_file.read_text())
            assert not mediawiki._local_settings_file.exists()

            peer_state = dataclasses.replace(
                mediawiki._peers.reconciliation_state(),
                composer_lock=MOCK_COMPOSER_LOCK,
                leader_state_hash=mgr.charm.load_charm_config().state_hash,
            )
            mocker.patch.object(
                mediawiki._peers, "reconciliation_state", autospec=True, return_value=peer_state
            )
            mediawiki.reconciliation()
            assert "_charm_error" not in json.loads(mediawiki._user_composer_file.read_text())
            assert mediawiki._container.get_service("mediawiki").is_running()
            assert any(
                call.args[0] == list(ExecCmd.COMPOSER_INSTALL.value) for call in cli.call_args_list
            )

    def test_leader_update_returns_lock_content(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        mediawiki_replica_relation: testing.PeerRelation,
    ) -> None:
        """Leader path: reconciliation publishes the composer.lock content after a successful update."""
        with ctx(ctx.on.update_status(), configured_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        relation = state_out.get_relation(mediawiki_replica_relation.id)
        assert relation.local_app_data[mediawiki_peers.MediaWikiPeers.COMPOSER_LOCK_KEY] == (
            MOCK_COMPOSER_LOCK
        ), "_reconcile_configuration() should publish lock content on the leader path"

    def test_leader_returns_lock_when_no_composer_config(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mediawiki_replica_relation: testing.PeerRelation,
    ) -> None:
        """Leader path: reconciliation publishes the existing composer.lock even when no user
        composer config is set, so that non-leaders can always sync from the peer relation.
        """
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        relation = state_out.get_relation(mediawiki_replica_relation.id)
        assert relation.local_app_data[mediawiki_peers.MediaWikiPeers.COMPOSER_LOCK_KEY] == (
            MOCK_COMPOSER_LOCK
        ), (
            "_reconcile_configuration() should publish the existing lock on the leader path "
            "even with no user composer config"
        )

    def test_non_leader_waits_when_no_lock_provided(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
    ) -> None:
        """Non-leader path: raises MediaWikiWaitingStatusException when no peer data is provided."""
        state_in = dataclasses.replace(configured_state, leader=False)
        with (
            ctx(ctx.on.update_status(), state_in) as mgr,
            pytest.raises(MediaWikiWaitingStatusException, match="local settings"),
        ):
            mgr.charm.mediawiki._local_settings_file.write_text("<?php\n")
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())

    @pytest.mark.parametrize(
        ("config_key", "stale_value"),
        [
            ("composer", '{"require": {"mediawiki/example": "^1.0"}}'),
            ("local-settings", "<?php\n$wgSitename = 'Stale';\n?>"),
        ],
    )
    def test_non_leader_waits_when_synchronised_config_is_stale(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        config_key: str,
        stale_value: str,
    ) -> None:
        """Non-leader path: waits when Composer or local settings differ from the leader."""
        with ctx(ctx.on.update_status(), configured_state) as manager:
            leader_config = manager.charm.load_charm_config()
        stale_config = {**configured_state.config, config_key: stale_value}
        state_in = dataclasses.replace(configured_state, leader=False, config=stale_config)

        with (
            ctx(ctx.on.update_status(), state_in) as mgr,
            pytest.raises(MediaWikiWaitingStatusException, match="local settings"),
        ):
            mgr.charm.mediawiki._local_settings_file.write_text("<?php\n")
            mgr.charm.mediawiki._reconcile_configuration(
                make_mediawiki_peer_state(
                    composer_lock=MOCK_COMPOSER_LOCK,
                    leader_state_hash=leader_config.state_hash,
                ),
            )

    def test_non_leader_waits_when_hash_provided_but_no_lock(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        populated_config: dict,
    ) -> None:
        """Non-leader path: raises MediaWikiWaitingStatusException when hash is present but lock is not."""
        state_in = dataclasses.replace(configured_state, leader=False)
        with (
            ctx(ctx.on.update_status(), state_in) as mgr,
            pytest.raises(MediaWikiWaitingStatusException, match="composer lock"),
        ):
            mgr.charm.mediawiki._local_settings_file.write_text("<?php\n")
            mgr.charm.mediawiki._reconcile_configuration(
                make_mediawiki_peer_state(
                    leader_state_hash=mgr.charm.load_charm_config().state_hash,
                ),
            )

    def test_non_leader_uses_composer_install(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        populated_config: dict,
    ) -> None:
        """Non-leader path: reconciliation runs composer install when lock is provided."""
        # Use a different lock than pre-created to force the non-leader to run install.
        new_lock = '{"packages": [], "_readme": ["Different lock"]}'
        state_in = dataclasses.replace(configured_state, leader=False)
        with ctx(ctx.on.update_status(), state_in) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(
                make_mediawiki_peer_state(
                    composer_lock=new_lock,
                    leader_state_hash=mgr.charm.load_charm_config().state_hash,
                ),
            )

        history = ctx.exec_history[Charm._CONTAINER_NAME]
        assert ExecCmd.COMPOSER_INSTALL.ran_in(history), (
            "Expected composer install to run on non-leader path"
        )
        assert not ExecCmd.COMPOSER_UPDATE.ran_in(history), (
            "Did not expect composer update on non-leader path"
        )

    def test_non_leader_writes_lock_file_to_container(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        populated_config: dict,
    ) -> None:
        """Non-leader path: composer.lock is written to the container from peer data."""
        new_lock = '{"packages": [], "_readme": ["Peer lock"]}'
        state_in = dataclasses.replace(configured_state, leader=False)
        with ctx(ctx.on.update_status(), state_in) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(
                make_mediawiki_peer_state(
                    composer_lock=new_lock,
                    leader_state_hash=mgr.charm.load_charm_config().state_hash,
                ),
            )
            state_out = mgr.run()

        container_fs = state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
        lock_path = container_fs / "var/www/html/w/composer.lock"
        assert lock_path.exists(), (
            "composer.lock should be written to container on non-leader path"
        )
        assert lock_path.read_text() == new_lock

    def test_non_leader_skips_install_when_unchanged(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        container_mounts: dict,
        populated_config: dict,
    ) -> None:
        """Non-leader path: composer install is skipped when json and lock already match."""
        import json as _json

        # Pre-populate composer.user.json and composer.lock in the container mount source so
        # that the reconcile sees no change and skips the install entirely.
        install_src = container_mounts["install_location"].source
        composer = _json.loads(populated_config["composer"])
        (install_src / "composer.user.json").write_text(_json.dumps(composer))
        # MOCK_COMPOSER_LOCK is already pre-created in install_src/composer.lock by conftest.

        state_in = dataclasses.replace(configured_state, leader=False)
        with ctx(ctx.on.update_status(), state_in) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(
                make_mediawiki_peer_state(
                    composer_lock=MOCK_COMPOSER_LOCK,
                    leader_state_hash=mgr.charm.load_charm_config().state_hash,
                ),
            )

        install_count = sum(
            1
            for cmd in ctx.exec_history.get(Charm._CONTAINER_NAME, [])
            if set(ExecCmd.COMPOSER_INSTALL.value) <= set(cmd.command)
        )
        assert install_count == 0, (
            f"Expected composer install to be skipped (unchanged), ran {install_count} times"
        )

    def test_non_leader_install_failure_raises_blocked(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        mediawiki_container: testing.Container,
        populated_config: dict,
    ) -> None:
        """Non-leader path: a failed composer install raises MediaWikiBlockedStatusException."""
        new_lock = '{"packages": [], "_readme": ["Different lock"]}'
        failing_execs = {
            testing.Exec(
                ExecCmd.COMPOSER_INSTALL.value,
                return_code=1,
                stdout="",
                stderr="Mocked composer install failure",
            ),
            testing.Exec(
                ExecCmd.SYMLINK_STATIC_ASSETS.value,
                return_code=0,
            ),
        }
        mediawiki_container = dataclasses.replace(mediawiki_container, execs=failing_execs)
        state_in = dataclasses.replace(
            configured_state, leader=False, containers=[mediawiki_container]
        )

        with (
            ctx(ctx.on.update_status(), state_in) as mgr,
            pytest.raises(MediaWikiBlockedStatusException, match="Composer install failed"),
        ):
            mgr.charm.mediawiki._reconcile_configuration(
                make_mediawiki_peer_state(
                    composer_lock=new_lock,
                    leader_state_hash=mgr.charm.load_charm_config().state_hash,
                ),
            )

    def test_leader_update_failure_does_not_return_lock(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        mediawiki_container: testing.Container,
    ) -> None:
        """Leader path: a failed composer update raises MediaWikiBlockedStatusException."""
        failing_execs = {
            testing.Exec(
                ExecCmd.COMPOSER_UPDATE.value,
                return_code=1,
                stdout="",
                stderr="Mocked composer update failure",
            ),
            testing.Exec(
                ExecCmd.SYMLINK_STATIC_ASSETS.value,
                return_code=0,
            ),
        }
        mediawiki_container = dataclasses.replace(mediawiki_container, execs=failing_execs)
        state_in = dataclasses.replace(configured_state, containers=[mediawiki_container])

        with (
            ctx(ctx.on.update_status(), state_in) as mgr,
            pytest.raises(MediaWikiBlockedStatusException, match="Composer update failed"),
        ):
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())


class TestSmtpSettings:
    """Tests for SMTP settings rendering in LateSettings.php."""

    @pytest.fixture(autouse=True)
    def _smtp_relation_active(self, mock_smtp: MockType) -> None:
        """Enable SMTP relation for tests in this class."""
        mock_smtp.has_relation.return_value = True

    @pytest.fixture()
    def smtp_data_starttls(self, mock_smtp: MockType):
        """Provide SMTP relation data with STARTTLS transport."""
        data = SmtpRelationData(
            host="mail.example.com",
            port=587,
            user="wiki@example.com",
            password="smtp-pass",  # nosec: B106
            auth_type=AuthType.PLAIN,
            transport_security=TransportSecurity.STARTTLS,
        )
        mock_smtp.get_relation_data.return_value = data
        return data

    @pytest.fixture()
    def smtp_data_tls(self, mock_smtp: MockType):
        """Provide SMTP relation data with TLS transport."""
        data = SmtpRelationData(
            host="mail.example.com",
            port=465,
            auth_type=AuthType.PLAIN,
            transport_security=TransportSecurity.TLS,
            user="wiki@example.com",
            password="smtp-pass",  # nosec: B106
        )
        mock_smtp.get_relation_data.return_value = data
        return data

    def test_no_smtp_relation_produces_no_settings(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_smtp: MockType,
    ) -> None:
        """Test that no SMTP settings are rendered when no relation exists."""
        mock_smtp.has_relation.return_value = False

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        late_settings = (
            state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
            / "etc/mediawiki/LateSettings.php"
        ).read_text()

        assert "$wgSMTP" not in late_settings
        assert "$wgEnableEmail = false" not in late_settings

    @pytest.mark.usefixtures("smtp_data_starttls")
    def test_smtp_starttls_renders_host_without_ssl_prefix(
        self,
        ctx: testing.Context,
        active_state: testing.State,
    ) -> None:
        """Test that STARTTLS transport does not add ssl:// prefix to host."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        late_settings = (
            state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
            / "etc/mediawiki/LateSettings.php"
        ).read_text()

        assert "'host' => 'mail.example.com'" in late_settings
        assert "'port' => 587" in late_settings
        assert "'auth' => true" in late_settings
        assert "'username' => 'wiki@example.com'" in late_settings
        assert "'password' => 'smtp-pass'" in late_settings
        assert (
            "$wgSMTP = [\n"
            "    'host' => 'mail.example.com',\n"
            "    'port' => 587,\n"
            "    'auth' => true,\n"
            "    'username' => 'wiki@example.com',\n"
            "    'password' => 'smtp-pass',\n"
            "];\n"
        ) in late_settings

    @pytest.mark.usefixtures("smtp_data_tls")
    def test_smtp_tls_renders_host_with_ssl_prefix(
        self,
        ctx: testing.Context,
        active_state: testing.State,
    ) -> None:
        """Test that TLS transport adds ssl:// prefix to host."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        late_settings = (
            state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
            / "etc/mediawiki/LateSettings.php"
        ).read_text()

        assert "'host' => 'ssl://mail.example.com'" in late_settings
        assert "'port' => 465" in late_settings

    @pytest.mark.usefixtures("smtp_data_tls")
    def test_smtp_uses_proxy_tunnel_and_preserves_tls_peer_name(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Test that proxied SMTP uses a loopback tunnel and the relay TLS name."""
        proxy_url = "http://proxy.internal:3128"
        monkeypatch.setenv("JUJU_CHARM_HTTP_PROXY", proxy_url)

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            layer = mgr.charm.mediawiki._pebble_layer()

            state_out = mgr.run()

        late_settings = (
            state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
            / "etc/mediawiki/LateSettings.php"
        ).read_text()

        assert "'host' => 'ssl://127.0.0.1'" in late_settings
        assert "'port' => 8125" in late_settings
        assert "'peer_name' => 'mail.example.com'" in late_settings
        assert layer["services"]["smtp-proxy"] == {
            "override": "replace",
            "summary": "HTTP CONNECT proxy tunnel",
            "command": (
                "/usr/bin/socat TCP-LISTEN:8125,bind=127.0.0.1,reuseaddr,fork,keepalive "
                "PROXY:proxy.internal:mail.example.com:465,proxyport=3128,keepalive"
            ),
            "startup": "enabled",
        }

    @pytest.mark.usefixtures("smtp_data_starttls")
    def test_smtp_bypasses_proxy_for_no_proxy_relay(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Test that a relay in no_proxy keeps the direct SMTP endpoint."""
        monkeypatch.setenv("JUJU_CHARM_HTTP_PROXY", "http://proxy.internal:3128")
        monkeypatch.setenv("JUJU_CHARM_NO_PROXY", "mail.example.com")

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            layer = mgr.charm.mediawiki._pebble_layer()
            state_out = mgr.run()

        late_settings = (
            state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
            / "etc/mediawiki/LateSettings.php"
        ).read_text()

        assert "'host' => 'mail.example.com'" in late_settings
        assert "'port' => 587" in late_settings
        assert layer["services"]["smtp-proxy"]["startup"] == "disabled"

    def test_running_tunnel_remains_active_when_relation_goes_away(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mediawiki_container: testing.Container,
        mock_smtp: MockType,
    ) -> None:
        """Test that losing the SMTP relation replaces a running tunnel service definition."""
        mock_smtp.has_relation.return_value = False
        tunnel_command = (
            "/usr/bin/socat TCP-LISTEN:8125,bind=127.0.0.1,reuseaddr,fork PROXY:proxy:relay:465"
        )
        running_tunnel = dataclasses.replace(
            mediawiki_container,
            layers={
                "mediawiki": pebble.Layer(
                    {
                        "services": {
                            "smtp-proxy": {
                                "override": "replace",
                                "command": tunnel_command,
                                "startup": "enabled",
                            }
                        }
                    }
                )
            },
            service_statuses={"smtp-proxy": pebble.ServiceStatus.ACTIVE},
        )
        state_in = dataclasses.replace(
            active_state,
            containers=[running_tunnel, active_state.get_container("git-sync")],
        )

        with ctx(ctx.on.update_status(), state_in) as mgr:
            mgr.charm.mediawiki._get_smtp_settings()
            mgr.charm.mediawiki._reconcile_services(
                workload_active=True,
                run_job_workers=True,
            )
            plan = mgr.charm.unit.get_container(Charm._CONTAINER_NAME).get_plan()
            is_running = (
                mgr.charm.unit.get_container(Charm._CONTAINER_NAME)
                .get_service("smtp-proxy")
                .is_running()
            )

        assert is_running
        assert plan.services["smtp-proxy"].command != tunnel_command
        assert plan.services["smtp-proxy"].startup == "disabled"

    def test_inactive_reconciliation_does_not_read_smtp_data(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_smtp: MockType,
    ) -> None:
        """Test that malformed SMTP data cannot prevent service shutdown."""
        mock_smtp.get_relation_data.side_effect = MediaWikiBlockedStatusException(
            "Error fetching smtp relation data."
        )

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_services(
                workload_active=False,
                run_job_workers=False,
            )

        mock_smtp.get_relation_data.assert_not_called()

    def test_smtp_no_auth(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_smtp: MockType,
    ) -> None:
        """Test that auth is false when auth_type is not PLAIN."""
        mock_smtp.get_relation_data.return_value = SmtpRelationData(
            host="mail.example.com",
            port=25,
            auth_type=AuthType.NONE,
            transport_security=TransportSecurity.NONE,
        )

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        late_settings = (
            state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
            / "etc/mediawiki/LateSettings.php"
        ).read_text()

        assert "'auth' => false" in late_settings
        assert "'username'" not in late_settings.split("$wgSMTP")[1]
        assert "'password'" not in late_settings.split("$wgSMTP")[1]

    def test_smtp_skip_ssl_verify(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_smtp: MockType,
    ) -> None:
        """Test that socket_options are set when skip_ssl_verify is True."""
        mock_smtp.get_relation_data.return_value = SmtpRelationData(
            host="mail.example.com",
            port=465,
            auth_type=AuthType.PLAIN,
            transport_security=TransportSecurity.TLS,
            user="user",
            password="pass",  # nosec: B106
            skip_ssl_verify=True,
        )

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        late_settings = (
            state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
            / "etc/mediawiki/LateSettings.php"
        ).read_text()

        assert "'verify_peer_name' => false" in late_settings

    def test_smtp_sender_is_rendered(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_smtp: MockType,
    ) -> None:
        """Test that $wgPasswordSender is set when smtp_sender is provided."""
        mock_smtp.get_relation_data.return_value = SmtpRelationData(
            host="mail.example.com",
            port=587,
            auth_type=AuthType.PLAIN,
            transport_security=TransportSecurity.STARTTLS,
            smtp_sender="noreply@example.com",
        )

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        late_settings = (
            state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
            / "etc/mediawiki/LateSettings.php"
        ).read_text()

        assert "$wgPasswordSender = 'noreply@example.com'" in late_settings

    def test_smtp_error_disables_email(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mock_smtp: MockType,
    ) -> None:
        """Test that email is disabled when SMTP relation data is malformed."""
        mock_smtp.get_relation_data.side_effect = MediaWikiBlockedStatusException(
            "Error fetching smtp relation data."
        )

        with (
            pytest.raises(MediaWikiBlockedStatusException),
            ctx(ctx.on.update_status(), active_state) as mgr,
        ):
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            mgr.run()

        late_settings = (
            active_state.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
            / "etc/mediawiki/LateSettings.php"
        ).read_text()

        assert "$wgEnableEmail = false;" in late_settings
        assert "$wgSMTP" not in late_settings


class TestMediaWikiVersion:
    """Tests for _MediaWikiBase.version()."""

    @staticmethod
    def _state_with_defines(
        active_state: testing.State,
        mediawiki_container: testing.Container,
        tmp_path,
        defines_content: str | None,
    ) -> testing.State:
        """Return a state whose mediawiki webroot mount contains (or lacks) a Defines.php."""
        webroot = tmp_path / "webroot"
        install_dir = webroot / "w" / "includes"
        install_dir.mkdir(parents=True)
        (webroot / "w" / "composer.lock").write_text(MOCK_COMPOSER_LOCK)
        if defines_content is not None:
            (install_dir / "Defines.php").write_text(defines_content)
        mounts = {
            "install_location": testing.Mount(location="/var/www/html/w", source=webroot / "w")
        }
        container = dataclasses.replace(mediawiki_container, mounts=mounts)
        return dataclasses.replace(active_state, containers=[container])

    def test_reads_version_from_defines(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mediawiki_container: testing.Container,
        tmp_path,
    ) -> None:
        """Test that the MW_VERSION constant is read from Defines.php."""
        state_in = self._state_with_defines(
            active_state,
            mediawiki_container,
            tmp_path,
            "<?php\ndefine( 'MW_VERSION', '1.46.0' );\n",
        )
        with ctx(ctx.on.update_status(), state_in) as mgr:
            assert mgr.charm.mediawiki.version() == "1.46.0"

    def test_missing_defines_raises_install_error(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mediawiki_container: testing.Container,
        tmp_path,
    ) -> None:
        """Test that a missing Defines.php raises an install error."""
        state_in = self._state_with_defines(
            active_state, mediawiki_container, tmp_path, defines_content=None
        )
        with (
            ctx(ctx.on.update_status(), state_in) as mgr,
            pytest.raises(MediaWikiInstallError),
        ):
            mgr.charm.mediawiki.version()

    def test_unparseable_defines_raises_install_error(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mediawiki_container: testing.Container,
        tmp_path,
    ) -> None:
        """Test that a Defines.php without MW_VERSION raises an install error."""
        state_in = self._state_with_defines(
            active_state, mediawiki_container, tmp_path, "<?php\n// no version here\n"
        )
        with (
            ctx(ctx.on.update_status(), state_in) as mgr,
            pytest.raises(MediaWikiInstallError),
        ):
            mgr.charm.mediawiki.version()


class TestTracingSettings:
    """Native tracing settings use relation data and effective charm configuration."""

    @pytest.mark.parametrize("probability", [None, 0, 100])
    def test_native_settings(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        tracing_relation: testing.Relation,
        probability: int | None,
    ) -> None:
        """Render native tracing configuration with the unit's resource topology."""
        state = dataclasses.replace(
            active_state,
            relations=[*active_state.relations, tracing_relation],
            config={} if probability is None else {"tracing-sampling-probability": probability},
        )
        with ctx(ctx.on.update_status(), state) as manager:
            config = manager.charm.load_charm_config()
            workload = manager.charm.mediawiki
            workload._settings_reconciliation(config, MediaWikiSecrets.generate())
            late = workload._late_settings_file.read_text()
            expected_probability = (
                DEFAULT_TRACING_SAMPLING_PROBABILITY if probability is None else probability
            )
            assert workload._get_tracing_settings(config) == (
                "$wgOpenTelemetryConfig = [\n"
                f"    'samplingProbability' => {expected_probability},\n"
                f"    'serviceName' => '{manager.charm.app.name}',\n"
                "    'endpoint' => 'http://collector:4318/v1/traces',\n"
                "];\n"
                "\\Wikimedia\\Telemetry\\OtlpHttpExporter::setResourceAttributes([\n"
                f"    'juju_model' => '{manager.charm.model.name}',\n"
                f"    'juju_model_uuid' => '{manager.charm.model.uuid}',\n"
                f"    'juju_application' => '{manager.charm.app.name}',\n"
                f"    'juju_unit' => '{manager.charm.unit.name}',\n"
                f"    'juju_charm' => '{manager.charm.meta.name}',\n"
                "]);\n"
            )
            assert workload._get_tracing_settings(config) in late

    @pytest.mark.parametrize(
        ("model_name", "model_uuid", "app_name", "unit_id"),
        [
            ("testing", "11111111-1111-4111-8111-111111111111", "wiki", 0),
            ("production", "22222222-2222-4222-8222-222222222222", "public-wiki", 7),
        ],
    )
    def test_topology_uses_originating_unit(
        self,
        meta: dict,
        active_state: testing.State,
        tracing_relation: testing.Relation,
        model_name: str,
        model_uuid: str,
        app_name: str,
        unit_id: int,
    ) -> None:
        """Identify the sender independently of collector identity and deployment names."""
        meta = meta.copy()
        config = meta.pop("config", None)
        actions = meta.pop("actions", None)
        ctx = testing.Context(
            WrapperCharm,
            meta=meta,
            config=config,
            actions=actions,
            app_name=app_name,
            unit_id=unit_id,
        )
        state = dataclasses.replace(
            active_state,
            model=testing.Model(name=model_name, uuid=model_uuid),
            relations=[*active_state.relations, tracing_relation],
        )
        with ctx(ctx.on.update_status(), state) as manager:
            settings = manager.charm.mediawiki._get_tracing_settings(
                manager.charm.load_charm_config()
            )
            assert (
                "\\Wikimedia\\Telemetry\\OtlpHttpExporter::setResourceAttributes([\n"
                f"    'juju_model' => '{model_name}',\n"
                f"    'juju_model_uuid' => '{model_uuid}',\n"
                f"    'juju_application' => '{app_name}',\n"
                f"    'juju_unit' => '{app_name}/{unit_id}',\n"
                "    'juju_charm' => 'mediawiki-k8s',\n"
                "]);\n"
            ) in settings

    def test_disabled_settings_override_user_settings(
        self, ctx: testing.Context, active_state: testing.State
    ) -> None:
        """No tracing relation disables even user-configured tracing."""
        state = dataclasses.replace(
            active_state,
            config={"local-settings": "<?php\n$wgOpenTelemetryConfig = ['endpoint' => 'old'];"},
        )
        with ctx(ctx.on.update_status(), state) as manager:
            workload = manager.charm.mediawiki
            workload._settings_reconciliation(
                manager.charm.load_charm_config(), MediaWikiSecrets.generate()
            )
            assert "$wgOpenTelemetryConfig = null;\n" in workload._late_settings_file.read_text()
            assert "setResourceAttributes" not in workload._late_settings_file.read_text()
            early = workload._local_settings_file.read_text()
            assert early.index(str(workload._user_settings_file)) < early.index(
                str(workload._late_settings_file)
            )

    def test_unready_relation_stops_settings_reconciliation(
        self, ctx: testing.Context, active_state: testing.State
    ) -> None:
        """Wait for provider data instead of writing disabled tracing settings."""
        state = dataclasses.replace(
            active_state,
            relations=[
                *active_state.relations,
                testing.Relation("workload-tracing"),
            ],
        )
        with ctx(ctx.on.update_status(), state) as manager:
            workload = manager.charm.mediawiki
            with pytest.raises(MediaWikiWaitingStatusException, match="tracing relation data"):
                workload._settings_reconciliation(
                    manager.charm.load_charm_config(), MediaWikiSecrets.generate()
                )
            assert not workload._late_settings_file.exists()

    def test_endpoint_is_escaped(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        tracing_relation: testing.Relation,
    ) -> None:
        """Escape receiver path characters before inserting into PHP."""
        relation = dataclasses.replace(
            tracing_relation,
            remote_app_data={
                "receivers": json.dumps(
                    [
                        {
                            "protocol": {"name": "otlp_http", "type": "http"},
                            "url": "https://collector:4318/quote'and\\slash",
                        }
                    ]
                )
            },
        )
        state = dataclasses.replace(active_state, relations=[*active_state.relations, relation])
        with ctx(ctx.on.update_status(), state) as manager:
            settings = manager.charm.mediawiki._get_tracing_settings(
                manager.charm.load_charm_config()
            )
            assert "https://collector:4318/quote\\'and\\\\slash/v1/traces" in settings

    def test_removal_clears_settings(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        tracing_relation: testing.Relation,
    ) -> None:
        """Overwrite a previously enabled configuration when the relation disappears."""
        state = dataclasses.replace(
            active_state, relations=[*active_state.relations, tracing_relation]
        )
        secrets = MediaWikiSecrets.generate()
        with ctx(ctx.on.update_status(), state) as manager:
            workload = manager.charm.mediawiki
            workload._settings_reconciliation(manager.charm.load_charm_config(), secrets)
            assert "'endpoint'" in workload._late_settings_file.read_text()
        with ctx(ctx.on.relation_broken(tracing_relation), state) as manager:
            workload = manager.charm.mediawiki
            workload._settings_reconciliation(manager.charm.load_charm_config(), secrets)
            late = workload._late_settings_file.read_text()
            assert "$wgOpenTelemetryConfig = null;" in late
            assert "collector:4318" not in late
            assert "setResourceAttributes" not in late


class TestSettingsChangeDetection:
    """Tests for the change indicator returned by settings reconciliation."""

    def test_logging_defaults_are_applied_in_late_settings(
        self, ctx: testing.Context, active_state: testing.State
    ) -> None:
        """Render metadata defaults after user settings, without early log assignments."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            config = mgr.charm.load_charm_config()
            mediawiki = mgr.charm.mediawiki
            mediawiki._settings_reconciliation(config, MediaWikiSecrets.generate())
            early = mediawiki._local_settings_file.read_text()
            late = mediawiki._late_settings_file.read_text()

            assert early.index(str(mediawiki._user_settings_file)) < early.index(
                str(mediawiki._late_settings_file)
            )

        assert config.mediawiki_debug_log_groups == [
            "exception",
            "error",
            "fatal",
            "HttpError",
            "ratelimit",
            "throttler",
        ]
        assert "$wgDebugLogGroups" not in early
        assert "$wgDebugLogFile" not in early
        for group in config.mediawiki_debug_log_groups:
            assert f"'{group}' => '/var/log/mediawiki/logs.log'" in late

    @pytest.mark.parametrize("enabled", [False, True])
    def test_debug_log_file_setting(
        self, ctx: testing.Context, active_state: testing.State, enabled: bool
    ) -> None:
        """Emit an explicit general log destination or disabled value."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            config = mgr.charm.load_charm_config().model_copy(
                update={"mediawiki_debug_log": enabled}
            )
            mediawiki = mgr.charm.mediawiki
            mediawiki._settings_reconciliation(config, MediaWikiSecrets.generate())
            late = mediawiki._late_settings_file.read_text()

        destination = "/var/log/mediawiki/logs.log" if enabled else ""
        assert f"$wgDebugLogFile = '{destination}';" in late

    @pytest.mark.parametrize(
        "groups, expected",
        [
            ([], "$wgDebugLogGroups = [];"),
            (
                ["My Extension", "custom,channel", "quote'and\\slash"],
                "$wgDebugLogGroups = [\n"
                "    'My Extension' => '/var/log/mediawiki/logs.log',\n"
                "    'custom,channel' => '/var/log/mediawiki/logs.log',\n"
                "    'quote\\'and\\\\slash' => '/var/log/mediawiki/logs.log'\n];",
            ),
        ],
    )
    def test_custom_log_groups_replace_defaults(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        groups: list[str],
        expected: str,
    ) -> None:
        """Replace the whole group mapping and safely escape PHP string keys."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            config = mgr.charm.load_charm_config().model_copy(
                update={"mediawiki_debug_log_groups": groups}
            )
            mediawiki = mgr.charm.mediawiki
            mediawiki._settings_reconciliation(config, MediaWikiSecrets.generate())
            late = mediawiki._late_settings_file.read_text()

        assert expected in late
        assert "'exception' =>" not in late

    @pytest.mark.parametrize(
        "updates",
        [{"mediawiki_debug_log_groups": []}, {"mediawiki_debug_log": True}],
    )
    def test_logging_change_records_rebuild(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        updates: dict[str, list[str] | bool],
    ) -> None:
        """Logging changes owe a rebuild but no restart, and identical settings do not change."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mediawiki = mgr.charm.mediawiki
            config = mgr.charm.load_charm_config()
            secrets = MediaWikiSecrets.generate()
            mediawiki._settings_reconciliation(config, secrets)
            mediawiki.clear_localisation_rebuild()
            mediawiki.clear_service_restart()
            changed_config = config.model_copy(update=updates)

            assert mediawiki._settings_reconciliation(changed_config, secrets) is True
            assert mediawiki.localisation_rebuild_pending()
            assert not mediawiki.service_restart_pending()
            assert mediawiki._settings_reconciliation(changed_config, secrets) is False

    def test_shellbox_settings_are_part_of_late_settings(
        self, ctx: testing.Context, active_state: testing.State
    ) -> None:
        """Write client settings inline."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mediawiki = mgr.charm.mediawiki
            key = mgr.charm.shellbox.authentication_key()
            mediawiki._settings_reconciliation(
                mgr.charm.load_charm_config(),
                MediaWikiSecrets.generate(),
            )
            content = mediawiki._late_settings_file.read_text()
            # Keep other Shellbox routes from the user's settings.
            assert f"$wgShellboxUrls['syntaxhighlight'] = '{SHELLBOX_URL}';" in content
            assert f"$wgShellboxSecretKey = '{key}';" in content
            assert "$wgPygmentizePath = '/usr/bin/pygmentize';" in content

    def test_shellbox_change_records_rebuild_without_restart(
        self, ctx: testing.Context, active_state: testing.State, mocker: MockerFixture
    ) -> None:
        """Detect changed Shellbox credentials without restarting services."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mediawiki = mgr.charm.mediawiki
            config = mgr.charm.load_charm_config()
            secrets = MediaWikiSecrets.generate()
            mocker.patch.object(
                mediawiki._shellbox,
                "authentication_key",
                side_effect=["shellbox-key", "changed-shellbox-key"],
                autospec=True,
            )
            mediawiki._settings_reconciliation(config, secrets)
            mediawiki.clear_service_restart()
            mediawiki.clear_localisation_rebuild()
            assert mediawiki._settings_reconciliation(config, secrets) is True
            assert not mediawiki.service_restart_pending()
            assert mediawiki.localisation_rebuild_pending()

    def test_first_run_reports_change_second_run_does_not(
        self, ctx: testing.Context, active_state: testing.State
    ) -> None:
        """Test that the first settings write reports a change and a repeat run does not."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            config = mgr.charm.load_charm_config()
            secrets = MediaWikiSecrets.generate()
            first = mgr.charm.mediawiki._settings_reconciliation(config, secrets)
            second = mgr.charm.mediawiki._settings_reconciliation(config, secrets)

        assert first is True
        assert second is False

    def test_user_settings_change_detected(
        self, ctx: testing.Context, active_state: testing.State
    ) -> None:
        """Test that a local settings change is reported by settings reconciliation."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            config = mgr.charm.load_charm_config()
            secrets = MediaWikiSecrets.generate()
            mgr.charm.mediawiki._settings_reconciliation(config, secrets)

            new_config = config.model_copy(
                update={"local_settings": "$wgDummySettingForTesting = true;"}
            )
            changed = mgr.charm.mediawiki._settings_reconciliation(new_config, secrets)

        assert changed is True

    def test_deferred_error_still_records_pending_work(
        self, ctx: testing.Context, active_state: testing.State, mocker: MockerFixture
    ) -> None:
        """Settings written before a deferred error still owe a rebuild."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mediawiki = mgr.charm.mediawiki
            mocker.patch.object(
                mediawiki,
                "_get_smtp_settings",
                side_effect=MediaWikiBlockedStatusException("SMTP relation data is malformed"),
            )
            with pytest.raises(MediaWikiBlockedStatusException):
                mediawiki._settings_reconciliation(
                    mgr.charm.load_charm_config(),
                    MediaWikiSecrets.generate(),
                )

            assert mediawiki.localisation_rebuild_pending()

    def test_user_settings_change_survives_unchanged_late_settings_error(
        self, ctx: testing.Context, active_state: testing.State, mocker: MockerFixture
    ) -> None:
        """A user settings change remains pending when unchanged late settings fail."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mediawiki = mgr.charm.mediawiki
            config = mgr.charm.load_charm_config()
            secrets = MediaWikiSecrets.generate()
            mediawiki._settings_reconciliation(config, secrets)
            mediawiki.clear_service_restart()
            mediawiki.clear_localisation_rebuild()

            changed_config = config.model_copy(
                update={"local_settings": "$wgDummySettingForTesting = true;"}
            )
            mocker.patch.object(
                mediawiki,
                "_get_smtp_settings",
                side_effect=MediaWikiBlockedStatusException("SMTP relation data is malformed"),
            )
            with pytest.raises(MediaWikiBlockedStatusException):
                mediawiki._settings_reconciliation(changed_config, secrets)

            assert mediawiki.localisation_rebuild_pending()


class TestComposerChangeDetection:
    """Tests for the "composer ran" indicator returned by composer reconciliation."""

    @pytest.mark.parametrize("leader", [True, False], ids=["leader", "replica"])
    @pytest.mark.parametrize("peer_force", [False, True], ids=["explicit-force", "peer-force"])
    def test_forced_reconciliation_clears_cache_before_composer(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        leader: bool,
        peer_force: bool,
        monkeypatch: pytest.MonkeyPatch,
        mock_database_cursor: MockType,
    ) -> None:
        """Both force paths clear the Composer user's cache before updating or installing."""
        mock_database_cursor.fetchone.return_value = ("installed_flag",)
        proxy = "http://proxy.internal:3128"
        monkeypatch.setenv("JUJU_CHARM_HTTP_PROXY", proxy)
        state_in = dataclasses.replace(configured_state, leader=leader)
        with ctx(ctx.on.update_status(), state_in) as mgr:
            config = mgr.charm.load_charm_config()
            mgr.charm.mediawiki._user_composer_file.write_text(json.dumps(config.composer))
            mgr.charm.mediawiki._reconcile_configuration(
                make_mediawiki_peer_state(
                    force_reconciliation=peer_force,
                    composer_lock=MOCK_COMPOSER_LOCK,
                    leader_state_hash=config.state_hash,
                ),
                force=not peer_force,
            )

        commands = [
            event
            for event in ctx.exec_history[Charm._CONTAINER_NAME]
            if event.command[0] == constants.COMPOSER_PATH
        ]
        dependency_command = ExecCmd.COMPOSER_UPDATE if leader else ExecCmd.COMPOSER_INSTALL
        assert [tuple(event.command) for event in commands] == [
            ExecCmd.COMPOSER_CLEAR_CACHE.value,
            dependency_command.value,
        ]
        clear, dependency = commands
        assert clear.user == dependency.user == constants.WEBROOT_OWNER_USER
        assert clear.group == dependency.group == constants.DAEMON_GROUP
        assert clear.working_dir == dependency.working_dir == constants.MEDIAWIKI_PATH
        assert clear.environment == dependency.environment
        assert clear.environment["HTTP_PROXY"] == proxy
        assert clear.environment["COMPOSER_DISCARD_CHANGES"] == "true"

    @pytest.mark.parametrize("update_dependencies", [True, False], ids=["update", "install"])
    def test_cache_clear_failure_preserves_composer_state(
        self,
        ctx: testing.Context,
        configured_state: testing.State,
        mediawiki_container: testing.Container,
        update_dependencies: bool,
    ) -> None:
        """A failed cache clear blocks dependency commands without recording unapplied state."""
        execs = {
            entry
            for entry in mediawiki_container.execs
            if entry.command_prefix != ExecCmd.COMPOSER_CLEAR_CACHE.value
        }
        execs.add(
            testing.Exec(
                ExecCmd.COMPOSER_CLEAR_CACHE.value,
                return_code=1,
                stderr="Cache directory is not writable",
            )
        )
        failing_container = dataclasses.replace(mediawiki_container, execs=execs)
        state_in = dataclasses.replace(configured_state, containers=[failing_container])
        with ctx(ctx.on.update_status(), state_in) as mgr:
            mediawiki = mgr.charm.mediawiki
            mediawiki._user_composer_file.write_text("{}")
            with pytest.raises(
                MediaWikiBlockedStatusException, match="Composer cache clearing failed"
            ):
                mediawiki._composer_reconciliation(
                    {"require": {"mediawiki/semantic-media-wiki": "^3.2"}},
                    update_dependencies=update_dependencies,
                    lock_content='{"packages": [], "_readme": ["New lock"]}',
                    force=True,
                )
            assert mediawiki._user_composer_file.read_text() == "{}"
            assert mediawiki._composer_lock_file.read_text() == MOCK_COMPOSER_LOCK

        history = ctx.exec_history[Charm._CONTAINER_NAME]
        assert ExecCmd.COMPOSER_CLEAR_CACHE.ran_in(history)
        assert not ExecCmd.COMPOSER_UPDATE.ran_in(history)
        assert not ExecCmd.COMPOSER_INSTALL.ran_in(history)

    @pytest.mark.parametrize("leader", [True, False])
    def test_local_resolution_reports_run_when_config_changes(
        self, ctx: testing.Context, active_state: testing.State, leader: bool
    ) -> None:
        """The caller can request local resolution regardless of leadership."""
        state_in = dataclasses.replace(active_state, leader=leader)
        with ctx(ctx.on.update_status(), state_in) as mgr:
            ran = mgr.charm.mediawiki._composer_reconciliation(
                {"require": {"mediawiki/semantic-media-wiki": "^3.2"}},
                update_dependencies=True,
            )

        assert ran is True
        history = ctx.exec_history.get(Charm._CONTAINER_NAME, [])
        assert ExecCmd.COMPOSER_UPDATE.ran_in(history)
        assert not ExecCmd.COMPOSER_INSTALL.ran_in(history)
        assert not ExecCmd.COMPOSER_CLEAR_CACHE.ran_in(history)

    @pytest.mark.parametrize("leader", [True, False])
    def test_local_resolution_skip_reports_no_run(
        self, ctx: testing.Context, active_state: testing.State, leader: bool
    ) -> None:
        """Repeated local resolution skips matching config regardless of leadership."""
        composer_json = {"require": {"mediawiki/semantic-media-wiki": "^3.2"}}
        state_in = dataclasses.replace(active_state, leader=leader)
        with ctx(ctx.on.update_status(), state_in) as mgr:
            first = mgr.charm.mediawiki._composer_reconciliation(
                composer_json, update_dependencies=True
            )
            second = mgr.charm.mediawiki._composer_reconciliation(
                composer_json, update_dependencies=True
            )

        assert first is True
        assert second is False
        composer_runs = sum(
            1
            for exec_event in ctx.exec_history[Charm._CONTAINER_NAME]
            if set(ExecCmd.COMPOSER_UPDATE.value) <= set(exec_event.command)
        )
        assert composer_runs == 1, "Expected the second reconciliation to skip composer update"
        assert not ExecCmd.COMPOSER_CLEAR_CACHE.ran_in(ctx.exec_history[Charm._CONTAINER_NAME])

    @pytest.mark.parametrize("leader", [True, False])
    def test_install_reports_run_on_new_lock(
        self, ctx: testing.Context, active_state: testing.State, leader: bool
    ) -> None:
        """The caller can request install regardless of leadership."""
        state_in = dataclasses.replace(active_state, leader=leader)
        with ctx(ctx.on.update_status(), state_in) as mgr:
            ran = mgr.charm.mediawiki._composer_reconciliation(
                {"require": {"mediawiki/semantic-media-wiki": "^3.2"}},
                update_dependencies=False,
                lock_content='{"changed": "lock"}',
            )

        assert ran is True
        history = ctx.exec_history.get(Charm._CONTAINER_NAME, [])
        assert ExecCmd.COMPOSER_INSTALL.ran_in(history)
        assert not ExecCmd.COMPOSER_UPDATE.ran_in(history)
        assert not ExecCmd.COMPOSER_CLEAR_CACHE.ran_in(history)

    @pytest.mark.parametrize("leader", [True, False])
    def test_install_skip_reports_no_run(
        self, ctx: testing.Context, active_state: testing.State, leader: bool
    ) -> None:
        """Repeated install skips matching config and lock regardless of leadership."""
        composer_json = {"require": {"mediawiki/semantic-media-wiki": "^3.2"}}
        state_in = dataclasses.replace(active_state, leader=leader)
        with ctx(ctx.on.update_status(), state_in) as mgr:
            first = mgr.charm.mediawiki._composer_reconciliation(
                composer_json, update_dependencies=False, lock_content=MOCK_COMPOSER_LOCK
            )
            second = mgr.charm.mediawiki._composer_reconciliation(
                composer_json, update_dependencies=False, lock_content=MOCK_COMPOSER_LOCK
            )

        assert first is True
        assert second is False

        assert not ExecCmd.COMPOSER_CLEAR_CACHE.ran_in(ctx.exec_history[Charm._CONTAINER_NAME])

    @pytest.mark.parametrize(
        ("update_dependencies", "expected_message"),
        [
            (True, "Updating Composer dependencies"),
            (False, "Installing Composer dependencies"),
        ],
        ids=["update", "install"],
    )
    def test_status_during_composer_run(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        update_dependencies: bool,
        expected_message: str,
        mocker: MockerFixture,
    ) -> None:
        """The unit reports which Composer operation is running while it runs."""
        observed: list[ops.StatusBase] = []

        def fake_run(self_, cmd, *_args, **_kwargs):
            if "composer" in cmd[0]:
                observed.append(self_._charm.unit.status)
            return CommandExecResult(return_code=0, stdout="ok", stderr="")

        mocker.patch.object(MediaWiki, "_run_cli", autospec=True, side_effect=fake_run)

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._composer_reconciliation(
                {"require": {"mediawiki/semantic-media-wiki": "^3.2"}},
                update_dependencies=update_dependencies,
                lock_content=MOCK_COMPOSER_LOCK,
            )

        assert observed == [ops.MaintenanceStatus(expected_message)]

    def test_skipped_composer_run_leaves_status_unchanged(
        self, ctx: testing.Context, active_state: testing.State
    ) -> None:
        """A skipped Composer run does not replace the status with a Composer message."""
        composer_json = {"require": {"mediawiki/semantic-media-wiki": "^3.2"}}
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._composer_reconciliation(
                composer_json, update_dependencies=False, lock_content=MOCK_COMPOSER_LOCK
            )
            # Use a unique message: the manager restores the generic one when it exits.
            sentinel = ops.MaintenanceStatus("sentinel")
            mgr.charm.unit.status = sentinel
            ran = mgr.charm.mediawiki._composer_reconciliation(
                composer_json, update_dependencies=False, lock_content=MOCK_COMPOSER_LOCK
            )

        assert ran is False
        assert mgr.charm.unit.status == sentinel

    @pytest.mark.parametrize("leader", [True, False])
    @pytest.mark.parametrize("force", [True, False])
    def test_install_requires_lock(
        self, ctx: testing.Context, active_state: testing.State, leader: bool, force: bool
    ) -> None:
        """Install requires a supplied lock even when invoked on the leader."""
        state_in = dataclasses.replace(active_state, leader=leader)
        with ctx(ctx.on.update_status(), state_in) as mgr:
            with pytest.raises(MediaWikiWaitingStatusException, match="composer lock"):
                mgr.charm.mediawiki._composer_reconciliation(
                    {}, update_dependencies=False, force=force
                )
            assert not mgr.charm.mediawiki._user_composer_file.exists()

        assert not ExecCmd.COMPOSER_CLEAR_CACHE.ran_in(
            ctx.exec_history.get(Charm._CONTAINER_NAME, [])
        )


class TestCacheDirectory:
    """Tests for cache directory provisioning and the cache storage readiness guard."""

    def test_cache_dir_created(self, ctx: testing.Context, active_state: testing.State) -> None:
        """Test that configuration reconciliation creates the cache directory."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._reconcile_configuration(make_mediawiki_peer_state())
            state_out = mgr.run()

        filesystem = state_out.get_container(Charm._CONTAINER_NAME).get_filesystem(ctx)
        assert (filesystem / "mnt/cache/mediawiki").is_dir()

    def test_reconciliation_waits_for_cache_storage(
        self, ctx: testing.Context, active_state: testing.State
    ) -> None:
        """Test that reconciliation waits when the cache storage is not attached."""
        state_in = dataclasses.replace(
            active_state,
            storages=[
                storage
                for storage in active_state.storages
                if storage.name != constants.CACHE_STORAGE_NAME
            ],
        )
        with (
            ctx(ctx.on.update_status(), state_in) as mgr,
            pytest.raises(MediaWikiWaitingStatusException, match="cache storage"),
        ):
            mgr.charm.mediawiki.reconciliation()


class TestLocalisationCacheRebuild:
    """Tests for the localisation cache rebuild trigger."""

    @staticmethod
    def _state_with_l10n_version(
        active_state: testing.State,
        mediawiki_replica_relation: testing.PeerRelation,
        version: str,
    ) -> testing.State:
        """Return a state with the peer unit databag recording the given rebuild version."""
        peer = dataclasses.replace(
            mediawiki_replica_relation,
            local_unit_data={mediawiki_peers.MediaWikiPeers.L10N_CACHE_VERSION_KEY: version},
        )
        return dataclasses.replace(
            active_state,
            relations=[
                relation
                for relation in active_state.relations
                if relation.endpoint != "mediawiki-replica"
            ]
            + [peer],
        )

    def test_rebuilds_when_no_version_recorded(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mediawiki_replica_relation: testing.PeerRelation,
    ) -> None:
        """Test that the cache rebuilds and records the version when none was recorded."""
        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._localisation_cache_reconciliation(False, False)
            state_out = mgr.run()

        history = ctx.exec_history[Charm._CONTAINER_NAME]
        assert ExecCmd.MAINTENANCE_REBUILD_L10N_CACHE.ran_in(history)
        relation = state_out.get_relation(mediawiki_replica_relation.id)
        assert (
            relation.local_unit_data[mediawiki_peers.MediaWikiPeers.L10N_CACHE_VERSION_KEY]
            == "1.46.0"
        )

    def test_status_during_rebuild(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mocker: MockerFixture,
    ) -> None:
        """The unit reports the localisation cache rebuild while it runs."""
        observed: list[ops.StatusBase] = []

        def fake_run(self_, args, *_args, **_kwargs):
            if args and args[0] == "rebuildLocalisationCache":
                observed.append(self_._charm.unit.status)
            return CommandExecResult(return_code=0, stdout="ok", stderr="")

        mocker.patch.object(
            MediaWiki, "_run_maintenance_script", autospec=True, side_effect=fake_run
        )

        with ctx(ctx.on.update_status(), active_state) as mgr:
            mgr.charm.mediawiki._localisation_cache_reconciliation(False, False)

        assert observed == [ops.MaintenanceStatus("Rebuilding localisation cache")]

    def test_skips_when_version_matches_and_nothing_changed(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mediawiki_replica_relation: testing.PeerRelation,
    ) -> None:
        """Test that the rebuild is skipped when the version matches and nothing changed."""
        state_in = self._state_with_l10n_version(
            active_state, mediawiki_replica_relation, "1.46.0"
        )
        with ctx(ctx.on.update_status(), state_in) as mgr:
            mgr.charm.mediawiki._localisation_cache_reconciliation(False, False)
            mgr.run()

        history = ctx.exec_history.get(Charm._CONTAINER_NAME, [])
        assert not ExecCmd.MAINTENANCE_REBUILD_L10N_CACHE.ran_in(history)

    def test_rebuilds_on_version_mismatch(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mediawiki_replica_relation: testing.PeerRelation,
    ) -> None:
        """Test that the cache rebuilds when the recorded version differs."""
        state_in = self._state_with_l10n_version(
            active_state, mediawiki_replica_relation, "1.45.0"
        )
        with ctx(ctx.on.update_status(), state_in) as mgr:
            mgr.charm.mediawiki._localisation_cache_reconciliation(False, False)
            state_out = mgr.run()

        history = ctx.exec_history[Charm._CONTAINER_NAME]
        assert ExecCmd.MAINTENANCE_REBUILD_L10N_CACHE.ran_in(history)
        relation = state_out.get_relation(mediawiki_replica_relation.id)
        assert (
            relation.local_unit_data[mediawiki_peers.MediaWikiPeers.L10N_CACHE_VERSION_KEY]
            == "1.46.0"
        )

    @pytest.mark.parametrize(
        ("settings_changed", "composer_lock_changed", "force"),
        [
            pytest.param(True, False, False, id="settings-changed"),
            pytest.param(False, True, False, id="composer-lock-changed"),
            pytest.param(False, False, True, id="forced"),
        ],
    )
    def test_rebuilds_on_change_indicators(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mediawiki_replica_relation: testing.PeerRelation,
        settings_changed: bool,
        composer_lock_changed: bool,
        force: bool,
    ) -> None:
        """Test that settings, composer lock changes, or a forced run trigger a rebuild."""
        state_in = self._state_with_l10n_version(
            active_state, mediawiki_replica_relation, "1.46.0"
        )
        with ctx(ctx.on.update_status(), state_in) as mgr:
            mgr.charm.mediawiki._localisation_cache_reconciliation(
                settings_changed, composer_lock_changed, force=force
            )
            state_out = mgr.run()

        history = ctx.exec_history[Charm._CONTAINER_NAME]
        assert ExecCmd.MAINTENANCE_REBUILD_L10N_CACHE.ran_in(history)
        relation = state_out.get_relation(mediawiki_replica_relation.id)
        assert (
            relation.local_unit_data[mediawiki_peers.MediaWikiPeers.L10N_CACHE_VERSION_KEY]
            == "1.46.0"
        )

    def test_rebuild_failure_raises_blocked_without_marking(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mediawiki_container: testing.Container,
        execs: set[testing.Exec],
        mocker: MockerFixture,
    ) -> None:
        """Test that a failed rebuild blocks and does not record the version."""
        failing_execs = {
            exec_mock
            for exec_mock in execs
            if "rebuildLocalisationCache" not in exec_mock.command_prefix
        }
        failing_execs.add(
            testing.Exec(
                ExecCmd.MAINTENANCE_REBUILD_L10N_CACHE.value,
                return_code=1,
                stdout="",
                stderr="boom",
            )
        )
        container = dataclasses.replace(mediawiki_container, execs=failing_execs)
        state_in = dataclasses.replace(active_state, containers=[container])
        mark_spy = mocker.spy(mediawiki_peers.MediaWikiPeers, "mark_localisation_cache_rebuilt")

        with (
            ctx(ctx.on.update_status(), state_in) as mgr,
            pytest.raises(MediaWikiBlockedStatusException),
        ):
            mgr.charm.mediawiki._localisation_cache_reconciliation(False, False)

        mark_spy.assert_not_called()

    def test_failed_rebuild_is_retried_when_the_version_still_matches(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        mediawiki_container: testing.Container,
        mediawiki_replica_relation: testing.PeerRelation,
        execs: set[testing.Exec],
    ) -> None:
        """A rebuild that fails is retried even once its one-off trigger is gone."""
        failing_execs = {
            exec_mock
            for exec_mock in execs
            if "rebuildLocalisationCache" not in exec_mock.command_prefix
        }
        failing_execs.add(
            testing.Exec(
                ExecCmd.MAINTENANCE_REBUILD_L10N_CACHE.value,
                return_code=1,
                stdout="",
                stderr="boom",
            )
        )
        container = dataclasses.replace(mediawiki_container, execs=failing_execs)
        state_in = self._state_with_l10n_version(
            dataclasses.replace(active_state, containers=[container]),
            mediawiki_replica_relation,
            "1.46.0",
        )

        with ctx(ctx.on.update_status(), state_in) as mgr:
            mediawiki = mgr.charm.mediawiki
            # A settings change triggers a rebuild, which fails.
            with pytest.raises(MediaWikiBlockedStatusException):
                mediawiki._localisation_cache_reconciliation(True, False)
            assert mediawiki.localisation_rebuild_pending()

            # The trigger is gone and the recorded version matches, so only the marker
            # keeps the wiki from running on a cache built against the old settings.
            with pytest.raises(MediaWikiBlockedStatusException):
                mediawiki._localisation_cache_reconciliation(False, False)

        rebuild_runs = sum(
            1
            for exec_event in ctx.exec_history[Charm._CONTAINER_NAME]
            if set(ExecCmd.MAINTENANCE_REBUILD_L10N_CACHE.value) <= set(exec_event.command)
        )
        assert rebuild_runs == 2, "Expected the failed localisation cache rebuild to be retried"

    @pytest.mark.parametrize(
        ("configured_threads", "expected_threads"),
        [
            pytest.param(None, None, id="default"),
            pytest.param(8, "8", id="configured"),
        ],
    )
    def test_rebuild_uses_configured_thread_count(
        self,
        ctx: testing.Context,
        active_state: testing.State,
        meta: dict,
        configured_threads: int | None,
        expected_threads: str | None,
    ) -> None:
        """Test that the rebuild runs with the configured number of threads."""
        state_in = active_state
        if configured_threads is not None:
            state_in = dataclasses.replace(
                active_state,
                config={**active_state.config, "maintenance-script-threads": configured_threads},
            )
        else:
            expected_threads = str(
                meta["config"]["options"]["maintenance-script-threads"]["default"]
            )

        with ctx(ctx.on.update_status(), state_in) as mgr:
            mgr.charm.mediawiki._localisation_cache_reconciliation(False, False)
            mgr.run()

        rebuild_commands = [
            exec_event.command
            for exec_event in ctx.exec_history[Charm._CONTAINER_NAME]
            if set(ExecCmd.MAINTENANCE_REBUILD_L10N_CACHE.value) <= set(exec_event.command)
        ]
        assert rebuild_commands == [
            [*ExecCmd.MAINTENANCE_REBUILD_L10N_CACHE.value, "--threads", expected_threads]
        ]

    def test_rebuild_runs_once_across_reconciliations(
        self, ctx: testing.Context, configured_state: testing.State, mocker: MockerFixture
    ) -> None:
        """Test that a steady-state second reconciliation does not rebuild the cache."""
        # Skip the installation path: its pre-install read-only settings push would
        # legitimately count as a settings change on every run.
        mocker.patch.object(
            MediaWiki, "_is_database_initialized", autospec=True, return_value=True
        )

        # Both reconciliations run within a single event: ops.testing wipes unmounted
        # container filesystems between events, so cross-event state cannot be used here.
        with ctx(ctx.on.update_status(), configured_state) as mgr:
            peer_state = make_mediawiki_peer_state()
            mgr.charm.mediawiki._reconcile_configuration(peer_state)
            mgr.charm.mediawiki._reconcile_configuration(peer_state)
            mgr.run()

        rebuild_runs = sum(
            1
            for exec_event in ctx.exec_history[Charm._CONTAINER_NAME]
            if set(ExecCmd.MAINTENANCE_REBUILD_L10N_CACHE.value) <= set(exec_event.command)
        )
        assert rebuild_runs == 1, "Expected the localisation cache rebuild to run only once"
