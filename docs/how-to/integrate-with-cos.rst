.. meta::
   :description: How to integrate the MediaWiki charm with the Canonical Observability Stack (COS).

.. _how_to_integrate_with_cos:

How to integrate with COS
=========================

The MediaWiki charm comes with built-in support for integration with the :doc:`Canonical Observability Stack (COS) <observability:index>`. This guide describes the process of integrating with |COS| to monitor the MediaWiki charm.

Requirements
-------------

1. Deploy the MediaWiki charm. For steps on how to do this, see the :doc:`basic deployment tutorial</tutorial/basic-deployment>`.
2. Deploy |COS| in an independent model. For steps on how to do this, see the :doc:`deploying the observability stack tutorials <observability:tutorial/installation/index>`.

Steps
-----

.. vale Canonical.007-Headings-sentence-case = NO

Deploy the OpenTelemetry Collector charm
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. vale Canonical.007-Headings-sentence-case = YES

Deploy the `OpenTelemetry Collector K8s charm <https://charmhub.io/opentelemetry-collector-k8s>`_ in the same model as the MediaWiki charm.

.. code-block:: bash

   juju deploy opentelemetry-collector-k8s --channel 0.130/stable

.. vale Canonical.007-Headings-sentence-case = NO

Integrate the OpenTelemetry Collector with COS
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. vale Canonical.007-Headings-sentence-case = YES

Next, integrate the OpenTelemetry Collector charm with |COS| by relating it to the offers that |COS| provides. The appropriate offer names differ depending on whether you are using COS or COS Lite.

.. vale Canonical.004-Canonical-product-names = NO

The following examples assume that you deployed |COS| in a model named ``cos``, with the user ``admin``, and with the same controller that you deployed the MediaWiki charm with. If that is not the case, please :doc:`adjust the commands accordingly <juju:reference/juju-cli/list-of-juju-cli-commands/integrate>`.

.. vale Canonical.004-Canonical-product-names = YES

.. tabs::
   .. tab:: COS

      .. code-block:: bash

         juju integrate opentelemetry-collector-k8s:grafana-dashboards-provider admin/cos.grafana-dashboards
         juju integrate opentelemetry-collector-k8s:send-loki-logs admin/cos.loki-logging
         juju integrate opentelemetry-collector-k8s:send-remote-write admin/cos.mimir-receive-remote-write
         juju integrate opentelemetry-collector-k8s:send-traces admin/cos.otelcol-receive-traces

   .. tab:: COS Lite

      .. code-block:: bash

         juju integrate opentelemetry-collector-k8s:grafana-dashboards-provider admin/cos.grafana-dashboards
         juju integrate opentelemetry-collector-k8s:send-loki-logs admin/cos.loki-logging
         juju integrate opentelemetry-collector-k8s:send-remote-write admin/cos.prometheus-receive-remote-write

.. vale Canonical.007-Headings-sentence-case = NO

Integrate MediaWiki with the OpenTelemetry Collector
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. vale Canonical.007-Headings-sentence-case = YES

Finally, relate the MediaWiki charm to the OpenTelemetry Collector charm to start sending metrics and logs to |COS|.

.. tabs::
   .. tab:: COS

      .. code-block:: bash

         juju integrate mediawiki-k8s:grafana-dashboard opentelemetry-collector-k8s:grafana-dashboards-consumer
         juju integrate mediawiki-k8s:logging opentelemetry-collector-k8s:receive-loki-logs
         juju integrate mediawiki-k8s:metrics-endpoint opentelemetry-collector-k8s:metrics-endpoint
         juju integrate mediawiki-k8s:workload-tracing opentelemetry-collector-k8s:receive-traces

   .. tab:: COS Lite

      .. code-block:: bash

         juju integrate mediawiki-k8s:grafana-dashboard opentelemetry-collector-k8s:grafana-dashboards-consumer
         juju integrate mediawiki-k8s:logging opentelemetry-collector-k8s:receive-loki-logs
         juju integrate mediawiki-k8s:metrics-endpoint opentelemetry-collector-k8s:metrics-endpoint

The ``metrics-endpoint`` relation also enables MediaWiki's built-in operational
metrics through a local ``statsd-exporter`` service. Removing the last metrics
consumer disables native metrics and stops this exporter. No additional charm
configuration is required.

You should now be able to access the MediaWiki dashboards in the Grafana instance that |COS| provides:

* ``MediaWiki / Overview``: unit health, traffic, slow traces and recent errors.
* ``MediaWiki / Web``: requests, the MediaWiki container's PHP-FPM pool, Apache and static asset synchronization.
* ``MediaWiki / Application``: native MediaWiki metrics, the job queue, ClamAV, traces and application logs.
* ``MediaWiki / Shellbox``: the Shellbox sidecar.

.. note::
   Trace panels require the optional
   :ref:`workload-tracing <reference_relation_endpoints_workload_tracing>` relation
   and a Tempo data source in Grafana.

   If you are not using tracing, such as if using COS Lite where tracing is unavailable, the trace panels in Grafana will not display any data, but all other panels will function normally.

.. seealso::

   For detailed information about the specific metrics that the MediaWiki charm provides, refer to the :doc:`metrics reference </reference/metrics>`.
