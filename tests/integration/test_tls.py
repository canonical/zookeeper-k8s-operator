#!/usr/bin/env python3
# Copyright 2022 Canonical Ltd.
# See LICENSE file for licensing details.

import asyncio
import logging
from subprocess import PIPE, check_output

import pytest
from pytest_operator.plugin import OpsTest

from literals import SECURE_CLIENT_PORT

from . import (
    APP_NAME,
    MANUAL_TLS_NAME,
    SERIES,
    TLS_CONFIG,
    TLS_NAME,
    ZOOKEEPER_IMAGE,
)
from .helpers import (
    check_hostname_verification,
    check_properties,
    copy_file_to_unit,
    delete_pod,
    get_address,
    get_secret_by_label,
    get_unit_hostname,
    list_truststore_aliases,
    ping_servers,
    sign_manual_certs,
)

logger = logging.getLogger(__name__)


@pytest.mark.abort_on_fail
async def test_deploy_ssl_quorum(ops_test: OpsTest, zk_charm, platform: str):
    await ops_test.run("juju", "set-model-constraints", f"arch={platform}")
    await asyncio.gather(
        ops_test.model.deploy(
            zk_charm,
            application_name=APP_NAME,
            num_units=3,
            resources={"zookeeper-image": ZOOKEEPER_IMAGE},
            series=SERIES,
            trust=True,
            config={"expose-external": "nodeport"},
        ),
        ops_test.model.deploy(
            TLS_NAME,
            application_name=TLS_NAME,
            channel="1/stable",
            revision=264 if platform == "amd64" else 265,
            num_units=1,
            config=TLS_CONFIG,
        ),
    )
    await ops_test.model.block_until(lambda: len(ops_test.model.applications[APP_NAME].units) == 3)
    await ops_test.model.wait_for_idle(
        apps=[APP_NAME, TLS_NAME], status="active", timeout=1000, idle_period=30
    )
    await ops_test.model.add_relation(APP_NAME, TLS_NAME)

    async with ops_test.fast_forward(fast_interval="60s"):
        await ops_test.model.wait_for_idle(
            apps=[APP_NAME, TLS_NAME],
            status="active",
            timeout=1000,
            idle_period=30,
        )

    assert ping_servers(ops_test)

    for unit in ops_test.model.applications[APP_NAME].units:
        assert "sslQuorum=true" in check_properties(
            model_full_name=ops_test.model_full_name, unit=unit.name
        )


@pytest.mark.abort_on_fail
async def test_remove_tls_provider(ops_test: OpsTest):
    await ops_test.model.remove_application(TLS_NAME, block_until_done=True)

    # ensuring enough time for multiple rolling-restart with update-status
    async with ops_test.fast_forward(fast_interval="20s"):
        await asyncio.sleep(180)

    await ops_test.model.wait_for_idle(
        apps=[APP_NAME], status="active", timeout=1000, idle_period=30
    )

    assert ping_servers(ops_test)

    for unit in ops_test.model.applications[APP_NAME].units:
        assert "sslQuorum=true" not in check_properties(
            model_full_name=ops_test.model_full_name, unit=unit.name
        )


@pytest.mark.abort_on_fail
async def test_dns_certificate(ops_test: OpsTest, platform: str):
    # re-set up TLS with DNS-only certs
    await ops_test.model.applications[APP_NAME].set_config(
        {"certificate-include-ip-sans": "false"}
    )

    await ops_test.model.deploy(
        TLS_NAME,
        config=TLS_CONFIG,
        channel="1/stable",
        revision=264 if platform == "amd64" else 265,
    )

    async with ops_test.fast_forward(fast_interval="60s"):
        await ops_test.model.add_relation(APP_NAME, TLS_NAME)

    # ensuring at least a few update-status
    async with ops_test.fast_forward(fast_interval="20s"):
        await asyncio.sleep(60)

    await ops_test.model.wait_for_idle(
        apps=[APP_NAME, TLS_NAME], idle_period=30, timeout=1200, status="active"
    )

    tls_secret = await get_secret_by_label(ops_test, label="ca-certificates", owner=TLS_NAME)
    root_ca = tls_secret["ca-certificate"]

    test_unit_name = ops_test.model.applications[APP_NAME].units[0].name
    test_unit_hostname = get_unit_hostname(ops_test=ops_test, unit_name=test_unit_name).strip()

    # copying file to LXD container with DNS
    copy_file_to_unit(
        ops_test=ops_test,
        unit_name=test_unit_name,
        filename="rootca.pem",
        content=root_ca,
    )

    output = check_hostname_verification(
        ops_test=ops_test,
        hostname=test_unit_hostname,
        port=str(SECURE_CLIENT_PORT),
        cafile_name="rootca.pem",
        unit_name=test_unit_name,
    )

    assert f"Verified peername: {test_unit_hostname}" in output

    # cleanup
    await ops_test.model.remove_application(TLS_NAME, block_until_done=True)

    # ensuring enough time for multiple rolling-restart with update-status
    async with ops_test.fast_forward(fast_interval="20s"):
        await asyncio.sleep(90)

    async with ops_test.fast_forward(fast_interval="60s"):
        await ops_test.model.wait_for_idle(apps=[APP_NAME], idle_period=30, timeout=1000)


@pytest.mark.abort_on_fail
async def test_manual_tls_chain(ops_test: OpsTest):
    await ops_test.model.deploy(
        MANUAL_TLS_NAME, application_name=MANUAL_TLS_NAME, channel="1/stable"
    )

    await asyncio.gather(
        ops_test.model.add_relation(APP_NAME, MANUAL_TLS_NAME),
    )

    # ensuring enough time for multiple rolling-restart with update-status
    async with ops_test.fast_forward(fast_interval="20s"):
        await asyncio.sleep(180)

    await ops_test.model.wait_for_idle(
        apps=[APP_NAME, MANUAL_TLS_NAME], idle_period=60, timeout=1000
    )

    sign_manual_certs(ops_test)

    # ensuring enough time for multiple rolling-restart with update-status
    async with ops_test.fast_forward(fast_interval="20s"):
        await asyncio.sleep(180)

    # verifying servers can communicate with one-another
    await ops_test.model.wait_for_idle(
        apps=[APP_NAME, MANUAL_TLS_NAME], idle_period=60, timeout=1000
    )

    # verifying the chain is in there
    trusted_aliases = await list_truststore_aliases(ops_test)

    assert len(trusted_aliases) == 3  # CA, intermediate, rootca

    # cleanup

    await ops_test.model.applications[APP_NAME].remove_relation(
        f"{APP_NAME}:certificates", f"{MANUAL_TLS_NAME}:certificates"
    )

    # ensuring enough time for multiple rolling-restart with update-status
    async with ops_test.fast_forward(fast_interval="20s"):
        await asyncio.sleep(180)

    async with ops_test.fast_forward(fast_interval="60s"):
        await ops_test.model.wait_for_idle(apps=[APP_NAME], idle_period=30, timeout=1000)


@pytest.mark.abort_on_fail
async def test_add_tls_provider_succeeds_after_removal(ops_test: OpsTest, platform):
    await asyncio.gather(
        ops_test.model.deploy(
            TLS_NAME,
            application_name=TLS_NAME,
            channel="1/stable",
            revision=264 if platform == "amd64" else 265,
            num_units=1,
            config={"ca-common-name": "zookeeper"},
        ),
    )

    await ops_test.model.wait_for_idle(apps=[APP_NAME, TLS_NAME], status="active", idle_period=30)

    await ops_test.model.add_relation(APP_NAME, TLS_NAME)

    # ensuring enough time for multiple rolling-restart with update-status
    async with ops_test.fast_forward(fast_interval="20s"):
        await asyncio.sleep(180)

    await ops_test.model.wait_for_idle(
        apps=[APP_NAME, TLS_NAME], status="active", timeout=1000, idle_period=30
    )

    assert ping_servers(ops_test)

    for unit in ops_test.model.applications[APP_NAME].units:
        assert "sslQuorum=true" in check_properties(
            model_full_name=ops_test.model_full_name, unit=unit.name
        )


@pytest.mark.abort_on_fail
async def test_scale_up_tls(ops_test: OpsTest):
    await ops_test.model.applications[APP_NAME].add_units(count=1)
    await ops_test.model.block_until(lambda: len(ops_test.model.applications[APP_NAME].units) == 4)
    await ops_test.model.wait_for_idle(
        apps=[APP_NAME], status="active", timeout=1000, idle_period=40
    )
    assert ping_servers(ops_test)


@pytest.mark.abort_on_fail
async def test_client_relate_maintains_quorum(ops_test: OpsTest):
    dummy_name = "app"
    app_charm = await ops_test.build_charm("tests/integration/app-charm")
    await ops_test.model.deploy(app_charm, application_name=dummy_name, num_units=1, series=SERIES)
    await ops_test.model.wait_for_idle(
        [APP_NAME, dummy_name], status="active", timeout=1000, idle_period=30
    )

    await ops_test.model.add_relation(APP_NAME, dummy_name)
    await ops_test.model.wait_for_idle(
        [APP_NAME, dummy_name], status="active", timeout=1000, idle_period=30
    )

    assert ping_servers(ops_test)


@pytest.mark.abort_on_fail
async def test_pod_reschedule_tls(ops_test: OpsTest):
    delete_pod(ops_test, unit_name=f"{APP_NAME}/0")

    async with ops_test.fast_forward(fast_interval="60s"):
        await ops_test.model.wait_for_idle(
            [APP_NAME], status="active", timeout=1000, idle_period=30
        )

    await asyncio.sleep(180)  # ensure Juju picks up new port


@pytest.mark.abort_on_fail
async def test_renew_cert(ops_test: OpsTest):
    # invalidate previous certs
    await ops_test.model.applications[TLS_NAME].set_config({"ca-common-name": "new-name"})

    await ops_test.model.wait_for_idle([APP_NAME], status="active", timeout=1000, idle_period=30)
    async with ops_test.fast_forward(fast_interval="20s"):
        await asyncio.sleep(60)

    # check quorum TLS
    assert ping_servers(ops_test)

    # check client-presented certs
    host = await get_address(ops_test, unit_num=0)

    response = check_output(
        f"openssl s_client -showcerts -connect {host}:2182 < /dev/null",
        stderr=PIPE,
        shell=True,
        universal_newlines=True,
    )

    assert "CN = new-name" in response
