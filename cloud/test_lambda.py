import importlib.util
from pathlib import Path

_LAMBDA_PATH = Path(__file__).resolve().parent / "lambda" / "page_worker.py"
_SPEC = importlib.util.spec_from_file_location("page_worker", _LAMBDA_PATH)
page_worker = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(page_worker)


class FakeConditionalError(Exception):
    def __init__(self):
        self.response = {"Error": {"Code": "ConditionalCheckFailedException"}}


class FakeTable:
    def __init__(self):
        self.items = {}

    def put_item(self, Item, ConditionExpression=None):
        key = (Item["job_id"], Item["page_no"])
        if ConditionExpression and key in self.items:
            raise FakeConditionalError()
        self.items[key] = dict(Item)


def test_record_page_is_idempotent():
    table = FakeTable()
    first = [page_worker.record_page(table, "job-1", p) for p in (1, 2, 3)]
    assert [r["area_sqft"] for r in first] == [10, 20, 30]
    assert all(r["status"] == "created" for r in first)

    replay = [page_worker.record_page(table, "job-1", p) for p in (1, 2, 3)]
    assert [r["area_sqft"] for r in replay] == [10, 20, 30]
    assert all(r["status"] == "already_exists" for r in replay)
    assert len(table.items) == 3
    assert table.items[("job-1", 1)]["area_sqft"] == 10
    assert table.items[("job-1", 2)]["area_sqft"] == 20
    assert table.items[("job-1", 3)]["area_sqft"] == 30
