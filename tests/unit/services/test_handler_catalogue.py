"""GET /api/v1/handlers builds the connection forms from this catalogue: every type must describe itself."""

import json

import pytest

from sandbox.services.db_handler_service import HANDLERS, DBHandlerService


def test_every_registered_type_is_listed_once_in_order():
    listed = [handler.name for handler in DBHandlerService.get_available_handlers()]
    assert listed == list(HANDLERS)


@pytest.mark.parametrize("handler", DBHandlerService.get_available_handlers(), ids=lambda h: h.name)
def test_a_type_describes_its_form(handler):
    entry = json.loads(json.dumps(handler.to_dict()))
    assert entry["title"] and entry["description"]
    assert isinstance(entry["available"], bool) and isinstance(entry["supported"], bool)
    names = [arg["name"] for arg in entry["connection_args"]]
    assert names and len(names) == len(set(names))
