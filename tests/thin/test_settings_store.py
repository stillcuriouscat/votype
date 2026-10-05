"""The Polishing endpoint's model list, as the settings module reads it (the store itself: test_settings_db.py)."""

import pytest

from tests.thin.conftest import models_reply
from votype import settings
from votype.http_client import ServiceError


def test_list_polishing_models(fake_service):
    service = fake_service(models_reply(["m1", "m2"]))

    assert settings.list_polishing_models(service.base_url, "k") == ["m1", "m2"]
    assert service.requests[0].headers["Authorization"] == "Bearer k"


@pytest.mark.parametrize("payload", [{"data": "x"}, {"nothing": []}, [], {"data": [{"no_id": 1}]}])
def test_list_polishing_models_rejects_malformed_reply(fake_service, payload):
    service = fake_service(lambda _r: (200, payload))

    with pytest.raises(ServiceError):
        settings.list_polishing_models(service.base_url, "k")
