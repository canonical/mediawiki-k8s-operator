# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import dataclasses
import enum
import pathlib
import textwrap
from pathlib import Path
from typing import Generator

import pytest
import yaml
from mysql.connector.abstracts import MySQLConnectionAbstract
from ops import pebble, testing
from pytest_mock import MockerFixture, MockType

from charm import Charm
from git_sync import GitSync
from mediawiki import MediaWikiSecrets, constants

DEFAULT_TRACING_SAMPLING_PROBABILITY = yaml.safe_load(
    (Path(__file__).parents[2] / "charmcraft.yaml").read_text()
)["config"]["options"]["tracing-sampling-probability"]["default"]


class ExecCmd(enum.Enum):
    """Command prefixes for executed commands."""

    COMPOSER_CLEAR_CACHE = ("/usr/bin/composer", "clear-cache", "--no-interaction")
    COMPOSER_UPDATE = (
        "/usr/bin/composer",
        "update",
        "--no-dev",
        "--optimize-autoloader",
    )
    COMPOSER_INSTALL = (
        "/usr/bin/composer",
        "install",
        "--no-dev",
        "--optimize-autoloader",
    )
    MAINTENANCE_INSTALL_PRE_CONFIGURED = (
        "/usr/bin/php",
        "/var/www/html/w/maintenance/run.php",
        "installPreConfigured",
    )
    MAINTENANCE_CREATE_AND_PROMOTE = (
        "/usr/bin/php",
        "/var/www/html/w/maintenance/run.php",
        "createAndPromote",
    )
    MAINTENANCE_UPDATE = (
        "/usr/bin/php",
        "/var/www/html/w/maintenance/run.php",
        "update",
        "--conf",
        "/etc/mediawiki/UpdateWrapper.php",
    )
    MAINTENANCE_REBUILD_L10N_CACHE = (
        "/usr/bin/php",
        "/var/www/html/w/maintenance/run.php",
        "rebuildLocalisationCache",
    )
    SYMLINK_STATIC_ASSETS = (
        "ln",
        "-sfn",
        constants.STATIC_ASSETS_REPO_PATH,
        constants.WEBROOT_STATIC_PATH,
    )
    UPDATE_CA_CERTIFICATES = ("update-ca-certificates",)

    def ran_in(self, exec_history: list) -> bool:
        """Return True if this command was executed (all tokens present in some command)."""
        return any(set(self.value) <= set(cmd.command) for cmd in exec_history)


@pytest.fixture
def meta() -> dict:
    """Returns the charm metadata from charmcraft.yaml as a dict."""
    with open(pathlib.Path(__file__).parent.parent.parent / "charmcraft.yaml") as f:
        data = yaml.safe_load(f)
    return data


@pytest.fixture
def ctx() -> testing.Context:
    """Provide a Context with the charm root set."""
    return testing.Context(Charm)


@pytest.fixture
def git_sync_mounts(tmp_path):
    """Create the mounts for the git-sync container."""
    repo_dir = tmp_path / "static-assets"
    repo_dir.mkdir(parents=True)
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True)
    return {
        "static_assets": testing.Mount(location=GitSync.REPO_MOUNT_POINT, source=repo_dir),
        "run_dir": testing.Mount(location="/run", source=run_dir),
    }


@pytest.fixture
def git_sync_container(git_sync_mounts: dict) -> testing.Container:
    """Return a git-sync container with a mounted repo directory."""
    return testing.Container(
        name="git-sync",
        can_connect=True,
        mounts=git_sync_mounts,
    )


@pytest.fixture
def shellbox_container() -> testing.Container:
    """Return a Shellbox container with the services supplied by its rock."""
    rock = Path(__file__).parents[2] / "shellbox_rock/rockcraft.yaml"
    services = yaml.safe_load(rock.read_text())["services"]
    return testing.Container(
        name="shellbox",
        can_connect=True,
        layers={"rock": pebble.Layer({"services": services})},
    )


@pytest.fixture
def base_state(
    mediawiki_container: testing.Container,
    git_sync_container: testing.Container,
    shellbox_container: testing.Container,
    secrets: list[testing.Secret],
) -> testing.State:
    return testing.State(
        containers=[mediawiki_container, git_sync_container, shellbox_container],
        storages=[
            testing.Storage(name="static-assets-repo"),
            testing.Storage(name=constants.CACHE_STORAGE_NAME),
        ],
        secrets=secrets,
        leader=True,
    )


@pytest.fixture
def active_state(
    base_state: testing.State,
    traefik_route_relation: testing.Relation,
    database_relation: testing.Relation,
    valkey_relation: testing.Relation,
    mediawiki_replica_relation: testing.PeerRelation,
) -> testing.State:
    """Provide a state with all required relations, secrets and a pebble ready container."""
    return dataclasses.replace(
        base_state,
        relations=[
            traefik_route_relation,
            database_relation,
            valkey_relation,
            mediawiki_replica_relation,
        ],
    )


@pytest.fixture
def valkey_relation() -> testing.Relation:
    """Provide complete Valkey connection data without probing the provider."""
    return testing.Relation(
        endpoint="valkey",
        interface="valkey_client",
        remote_app_data={
            "version": '"v1"',
            "requests": '[{"resource": "*", "endpoints": "valkey-host:6379", '
            '"username": "valkey-user", "password": "valkey-password", "tls": false}]',
        },
    )


@pytest.fixture
def tracing_relation() -> testing.Relation:
    """Provide a native MediaWiki-compatible OTLP/HTTP receiver."""
    return testing.Relation(
        endpoint="workload-tracing",
        interface="tracing",
        remote_app_data={
            "receivers": '[{"protocol": {"name": "otlp_http", "type": "http"}, '
            '"url": "http://collector:4318"}]',
        },
    )


@pytest.fixture
def certificates_relation() -> testing.Relation:
    """Return a TLS certificates relation for testing."""
    return testing.Relation(endpoint="certificates", interface="tls-certificates")


@pytest.fixture
def configured_state(
    active_state: testing.State, populated_config: dict[str, bool | float | int | str]
) -> testing.State:
    """Provide an active state with a populated, valid config."""
    return dataclasses.replace(active_state, config=populated_config)


MOCK_COMPOSER_LOCK = '{"packages": [], "_readme": ["Mocked lock file"]}'


@pytest.fixture
def container_mounts(tmp_path):
    install_location = tmp_path / "install_location"
    install_location.mkdir(parents=True)
    # Pre-create composer.lock so the leader path can read it after a mocked composer update.
    (install_location / "composer.lock").write_text(MOCK_COMPOSER_LOCK)
    # Pre-create Defines.php so _mediawiki_version() can read the MW_VERSION constant.
    includes = install_location / "includes"
    includes.mkdir(parents=True)
    (includes / "Defines.php").write_text("<?php\ndefine( 'MW_VERSION', '1.46.0' );\n")

    ssh_dir = tmp_path / "ssh_dir"
    ssh_dir.mkdir(parents=True)

    cache_dir = tmp_path / Path(constants.CACHE_STORAGE_MOUNT).name
    cache_dir.mkdir(parents=True)

    return {
        "install_location": testing.Mount(location="/var/www/html/w", source=install_location),
        "ssh_dir": testing.Mount(location="/home/webroot_owner/.ssh", source=ssh_dir),
        "cache": testing.Mount(location=constants.CACHE_STORAGE_MOUNT, source=cache_dir),
    }


@pytest.fixture
def mediawiki_container(
    execs: set[testing.Exec], container_mounts: dict[str, testing.Mount]
) -> testing.Container:
    """Return a base MediaWiki container for testing."""
    return testing.Container(
        name=Charm._CONTAINER_NAME,
        can_connect=True,
        execs=execs,
        mounts=container_mounts,
    )


@pytest.fixture
def execs() -> Generator[set[testing.Exec], None, None]:
    yield {
        testing.Exec(
            ExecCmd.COMPOSER_CLEAR_CACHE.value,
            return_code=0,
        ),
        testing.Exec(
            ExecCmd.COMPOSER_UPDATE.value,
            return_code=0,
            stdout="Mocked composer update",
            stderr="",
        ),
        testing.Exec(
            ExecCmd.COMPOSER_INSTALL.value,
            return_code=0,
            stdout="Mocked composer install",
            stderr="",
        ),
        testing.Exec(
            ExecCmd.MAINTENANCE_INSTALL_PRE_CONFIGURED.value,
            return_code=0,
            stdout="Mocked maintenance installPreConfigured",
            stderr="",
        ),
        testing.Exec(
            ExecCmd.MAINTENANCE_CREATE_AND_PROMOTE.value,
            return_code=0,
            stdout="Mocked maintenance createAndPromote",
            stderr="",
        ),
        testing.Exec(
            ExecCmd.MAINTENANCE_UPDATE.value,
            return_code=0,
            stdout="Mocked maintenance update",
            stderr="",
        ),
        testing.Exec(
            ExecCmd.MAINTENANCE_REBUILD_L10N_CACHE.value,
            return_code=0,
            stdout="Mocked rebuildLocalisationCache",
            stderr="",
        ),
        testing.Exec(
            ExecCmd.SYMLINK_STATIC_ASSETS.value,
            return_code=0,
        ),
        testing.Exec(
            ExecCmd.UPDATE_CA_CERTIFICATES.value,
            return_code=0,
        ),
    }


@pytest.fixture
def traefik_route_relation() -> testing.Relation:
    """Return a base Traefik route relation for testing."""
    return testing.Relation(
        endpoint="traefik-route",
        interface="traefik-route",
    )


@pytest.fixture
def database_relation() -> testing.Relation:
    """Return a base database relation for testing."""
    return testing.Relation(
        endpoint="database",
        interface="mysql_client",
    )


@pytest.fixture
def mediawiki_replica_relation() -> testing.PeerRelation:
    """Return a base mediawiki-replica peer relation for testing."""
    return testing.PeerRelation(
        endpoint="mediawiki-replica",
    )


@pytest.fixture
def secrets() -> list[testing.Secret]:
    """Return a list of base charm secrets with the expected keys for testing."""
    # no sec B105 is bugged when multi-line https://github.com/PyCQA/bandit/issues/1352
    secrets = MediaWikiSecrets(
        secret_key="mock_key",
        session_secret="mock_session",
        saml_secret_salt="mock_saml_salt",
        authentication_token_version="mock_authentication_token_version",
    )  # nosec: B106
    return [
        testing.Secret(
            secrets.to_juju_secret(),
            label=Charm._REPLICA_SECRET_LABEL,
            owner="app",
        )
    ]


# Fixture-only dummy key; never used for authentication.
# nosec: B106
MOCK_SSH_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nmock\n-----END OPENSSH PRIVATE KEY-----\n"


@pytest.fixture
def ssh_key_secret() -> testing.Secret:
    """Return a user-owned SSH key secret with both mediawiki and git-sync fields."""
    return testing.Secret(
        {"mediawiki": MOCK_SSH_KEY, "git-sync": MOCK_SSH_KEY},
    )


class FakeClock:
    """A stand-in for the ``time`` module that only moves forward when code sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def time(self) -> float:
        """Return the current fake time."""
        return self.now

    def sleep(self, seconds: float) -> None:
        """Advance the fake time by ``seconds``."""
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def fake_db_clock(mocker: MockerFixture) -> FakeClock:
    """Make the database retry loop run instantly and deterministically.

    Only the ``time`` module used by ``mediawiki._database`` is replaced, so ops, logging and
    the rest of the test keep the real clock.
    """
    clock = FakeClock()
    mocker.patch("mediawiki._database.time", clock)
    return clock


@pytest.fixture(autouse=True)
def mock_mysql(mocker: MockerFixture) -> MockType:
    """Default MySQL connector mock."""
    mock_connect = mocker.patch("mysql.connector.connect")
    mock_connection = mocker.MagicMock(spec=MySQLConnectionAbstract)
    mock_connect.return_value = mock_connection

    mock_cursor = mock_connection.cursor.return_value
    mock_cursor.execute.return_value = None
    mock_cursor.callproc.return_value = None
    mock_cursor.fetchall.return_value = []
    mock_cursor.fetchone.return_value = None

    return mock_connect


@pytest.fixture
def populated_config() -> dict[str, bool | float | int | str]:
    """Example of a populated and valid charm configuration."""
    return {
        "composer": textwrap.dedent("""
            {
                "require": {
                    "mediawiki/semantic-media-wiki": "^3.2"
                }
            }
            """),
        "robots-txt": textwrap.dedent("""
            User-agent: *
            Allow: /w/load.php?
            Disallow: /w/
            """),
        "static-assets-git-repo": "",
        "static-assets-git-ref": "",
        "url-origin": "//wiki.example.com:30017",
        "local-settings": textwrap.dedent("""
            <?php
            $wgDefaultSkin = 'vector2022';
            ?>
            """),
    }
