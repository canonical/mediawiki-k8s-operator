.. meta::
   :description: View the changelog for the MediaWiki charm, including all versions and changes.

.. _changelog:

Changelog
=========

All notable changes to this project will be documented in this file.

The format is based on `Keep a Changelog <https://keepachangelog.com/en/1.1.0/>`_.

Each revision is versioned by the date of the revision.

2026-12-11
----------

- Add built-in Prometheus and Loki alert rules. Critical alerts cover
  user-facing failures such as server errors, Action API faults and high
  response times.
- Add warning-level alerts for early signs of degradation, including a delayed
  or stalled job queue, failing static asset synchronization, Shellbox
  failures, missed ClamAV signature updates, low cache hit rates and slow
  ResourceLoader module builds.

2026-12-09
----------

- Replace the ``MediaWiki Operator Overview`` Grafana dashboard with
  ``MediaWiki / Overview``, ``MediaWiki / Web`` and ``MediaWiki / Application``
  dashboards. They add panels for the MediaWiki container's PHP-FPM pool, native
  MediaWiki metrics, the job queue, ClamAV, git-sync and traces, and exclude
  requests to localhost, such as Pebble health checks and the charm's own API
  calls, from request panels. Trace IDs open in an in-dashboard trace view instead of
  Grafana Explore in order to support viewer only access. Links to the previous
  dashboard no longer resolve.
- Show ``No data`` instead of ``0`` on the Shellbox dashboard's ``Units down``
  and ``Pool limit hits`` panels when their metrics are missing, so missing
  telemetry is no longer reported as healthy.

2026-11-25
----------

- Add a Shellbox Grafana dashboard, linked from the other MediaWiki dashboards.

2026-11-24
----------

- Exclude Shellbox metrics from the Apache panels of the main Grafana dashboard
  and add a ``container`` label to every metrics scrape job. The MediaWiki
  ``apache_exporter`` scrape job is renamed to ``mediawiki_apache_exporter``.
- Rename the Shellbox Pebble services with a ``shellbox-`` prefix so their
  forwarded logs are not mixed with the MediaWiki container's ``php-fpm`` and
  ``apache-exporter`` logs.

2026-11-23
----------

- Clear Composer's cache during forced reconciliation as a workaround for cached
  dependency-fetch issues.

2026-11-12
----------

- Require Valkey as a hard dependency.

2026-11-09
----------

- Expose native MediaWiki operational metrics through COS using a local
  ``statsd-exporter`` service. Native metrics and the exporter are enabled only
  while a ``metrics-endpoint`` consumer is related.

2026-11-04
----------

- Drop Redis integration support.

2026-10-20
----------

- Add native MediaWiki web request tracing through the optional ``tracing``
  relation, with configurable integer-percentage sampling.
- Add originating Juju topology to trace resources through a patch to the
  bundled MediaWiki exporter.

2026-10-16
----------

- Added a maintenance mode feature, setting the site to a read-only state.

2026-10-14
----------

- Mask known credentials in charm Python log output, including exception stack traces,
  using ``[REDACTED]``.
- Mask known credentials in returned container command output, including script action output.

2026-10-13
----------

- Replace ``mod_php`` with PHP-FPM and Apache event processing.
- Add PHP worker sizing and recycling configuration with a local-only status endpoint.

2026-10-06
----------

- Add reference documentation on logging behavior and log forwarding.

2026-08-20
----------

- Add configuration to serve docs at canonical.com URL.

2026-08-17
----------

- Add documentation page on basic troubleshooting concepts and steps.

2026-07-22
----------

- Don't publish stub pages from documentation.
- Enable Google analytics for tracking documentation traffic.

2026-06-11
----------

- Don't attempt to scrape metrics from ``git-sync`` when it is not enabled.

2026-06-10
----------

- Add documentation on how to integrate the MediaWiki charm with the Canonical Observability Stack (COS).

2026-06-04
----------

- Sync Composer state across units using peer relations and leader-based reconciliation.
- Add documentation describing the Composer reconciliation process.

2026-06-02
----------

- Add reference documentation page on metrics provided by the MediaWiki charm.

2026-05-29
----------

- Added SMTP support.
- Added documentation on SMTP support and the ``smtp`` relation.

2026-05-27
----------

- Add documentation on how to upgrade the MediaWiki charm.
- Add documentation on how to rotate secrets managed by the MediaWiki charm.

2026-05-20
----------

- Implement SAML authentication using the SimpleSAMLphp extension via the saml interface.

2026-05-07
----------

- Add high level deployment diagram to the documentation.

2026-05-06
----------

- Add basic deployment tutorial.
- Implement antivirus scanning of file uploads using ClamAV.
- Add documentation related to ClamAV and security considerations for file uploads.

2026-05-04
----------

- Add COS Grafana dashboard support.
- Add reference documentation on the ``grafana-dashboard`` relation.

2026-05-01
----------

- Add COS metrics support.
- Add reference documentation on the ``metrics-endpoint`` relation.

2026-04-21
----------

- Add documentation how-to page on using Terraform.
- Add documentation reference page on the Terraform module.
- Add documentation on the design of the update-database action.

2026-04-17
----------

- Update documentation links to use intersphinx references.

2026-04-16
----------

- Added reference documentation page on the charm's architecture.

2026-04-08
----------

- Update the security documentation to include a section on static assets injection.
- Added documentation page on configuring MediaWiki using LocalSettings.php.
- Added documentation page on installing additional extensions and skins.
- Added documentation page on configuration settings that are managed by the MediaWiki charm itself.

2026-04-01
----------

- Added documentation page on firewall allowlist requirements.
- Added documentation page detailing security considerations.
- Added documentation page on included extensions and skins.

2026-03-31
----------------

- Prepared documentation for Read the Docs deployment.
- Migrated documentation to use RST.
- Add reference documentation page on supported relation endpoints.
