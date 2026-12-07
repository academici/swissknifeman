"""An upgrade preserves a machine's pending or confirmed unscoped bind receipt."""

from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock
from uuid import uuid4

import pytest

from skm.bootstrap.checkout_operations import LocalCheckoutResolver, _Transaction
from skm.kernel.errors import SkmError
from skm.modules.workspace.public import BindCheckout, BindCheckoutResult
from skm.platform.machine import MachineCheckoutKey, MachinePrincipal, MachineRetry, MachineRetryKey


@pytest.mark.parametrize("confirmed", [False, True])
def test_pre_project_bind_receipt_reuses_original_payload_and_key(confirmed: bool) -> None:
    scope = MachinePrincipal(uuid4(), uuid4(), uuid4())
    checkout = MachineCheckoutKey(scope.installation_id, scope.instance_id, uuid4(), uuid4())
    key = MachineRetryKey(scope, checkout, "bind", uuid4(), "request")
    now = datetime(2026, 1, 1, tzinfo=UTC)
    command = BindCheckout(uuid4(), checkout.host_id, "/test", "/test", (), None, False, now)
    result = BindCheckoutResult(uuid4(), "active", "ok", 1)
    project = uuid4()
    request = MachineRetry(key, "request", {"project_id": str(project)}, datetime.max.replace(tzinfo=UTC))
    row = MachineRetry(
        replace(key, step="bind_checkout"),
        "original",
        command.to_json(),
        request.safe_until,
        receipt=result.to_json() if confirmed else None,
    )
    resolver = Mock(spec=LocalCheckoutResolver)
    resolver.store.get_retry.return_value = row
    resolver.client.dispatch_before.return_value = result
    transaction = _Transaction(resolver, key, request)
    assert transaction.dispatch("bind_checkout", replace(command, project_id=project)) == result
    if confirmed:
        resolver.client.dispatch_before.assert_not_called()
    else:
        resolver.client.dispatch_before.assert_called_once_with(
            command, idempotency_key="original", safe_until=row.safe_until
        )

    with pytest.raises(SkmError, match="IDEMPOTENCY_KEY_REUSED"):
        transaction.dispatch("bind_checkout", replace(command, repository_id=uuid4(), project_id=project))
