"""Hermetic coverage for custom-product OP routing (helpdesk 1738)."""
import pytest

from services import op_custom_orders as custom
from services import op_round_robin as rr

QUAN, PARTNER = 40, 51567
NEW, OLD = "2026-12-24 03:00:00", "2026-12-20 03:00:00"


class Odoo:
    """Small in-memory Odoo: sale.order, sale.order.line and followers."""

    def __init__(self):
        self.orders, self.lines, self.followers, self.calls = {}, [], [], []
        self.clock = 0

    def add(self, oid, *products, name="BG-2612-1500", op=False, state="draft", created=NEW):
        self.orders[oid] = {"id": oid, "name": name, "state": state, "create_date": created,
                            "company_id": [1, "BON"], rr.FIELD: [op, "OP"] if op else False}
        self.line(oid, *products)

    def line(self, oid, *products):
        for product in products:
            extra = product if isinstance(product, dict) else {"product_id": [7, product]}
            self.clock += 1
            self.lines.append({"id": self.clock, "write_date": f"t{self.clock:04}", "order_id": [oid, "x"],
                               "name": "", "product_type": "consu", "display_type": False,
                               "is_downpayment": False, **extra})

    def op(self, oid):
        value = self.orders[oid][rr.FIELD]
        return value[0] if value else None

    @staticmethod
    def _match(row, term):
        field, op, value = term
        got = row.get(field)
        got = got[0] if isinstance(got, list) else got
        return {"=": lambda: got == value, "!=": lambda: got != value, "in": lambda: got in value,
                ">=": lambda: got >= value}[op]()

    def _domain(self, row, domain):
        tokens = list(domain)

        def one():
            token = tokens.pop(0)
            if token == "|":
                a, b = one(), one()
                return a or b
            if token == "&":
                a, b = one(), one()
                return a and b
            return self._match(row, token)

        results = []
        while tokens:
            results.append(one())
        return all(results)

    def execute_kw(self, db, uid, key, model, method, args, kwargs):
        self.calls.append((model, method, args))
        if method == "write":
            assert model == "sale.order" and list(args[1]) == [rr.FIELD]
            for oid in args[0]:
                self.orders[oid][rr.FIELD] = [args[1][rr.FIELD], "OP"]
            return True
        if method == "message_subscribe":
            self.followers += [(oid, pid) for oid in args[0] for pid in kwargs["partner_ids"]]
            return True
        rows = list(self.orders.values()) if model == "sale.order" else self.lines
        rows = [r for r in rows if self._domain(r, args[0])]
        if method == "formatted_read_group":
            assert model == "sale.order.line"
            groups = {}
            for r in rows:
                groups.setdefault(r["order_id"][0], []).append(r)
            return [{"order_id": [oid, "x"], "__count": len(g), "write_date:max": max(r["write_date"] for r in g),
                     "id:max": max(r["id"] for r in g)} for oid, g in groups.items()]
        assert method == "search_read"
        rows = sorted(rows, key=lambda r: r["id"], reverse=kwargs.get("order") == "id desc")
        return [dict(r) for r in rows[:kwargs.get("limit")]]


@pytest.fixture
def odoo(monkeypatch, tmp_path):
    for name, value in {"OP_CUSTOM_OP_ID": QUAN, "OP_CUSTOM_PARTNER_ID": PARTNER,
                        "OP_CUSTOM_SINCE": "2026-12-24 00:00:00", "OP_CUSTOM_ORDER_PREFIXES": ("BG-", "O-BG-"),
                        "OP_CUSTOM_STATE_PATH": str(tmp_path / "state.json"),
                        "OP_ROUND_ROBIN_EXCLUDE_OP_ID": 25}.items():
        monkeypatch.setattr(rr.Config, name, value)
    return Odoo()


def cycle(odoo, router=None):
    """One worker poll. A new router each time also proves state survives restarts."""
    router = router or rr.make_custom_router(odoo)
    for row in rr.get_unassigned_quotations(odoo):
        rr.process_round_robin(odoo, row, router)
    if router:
        router.poll()
    return router


SOFA, BED, CHAIR = "ORD-SOFA-PUFFY (Custom, AMES 805)", "ORD-BED-LUNA-Customize", "ORD-CHAIR-MILO (Oak)"


@pytest.mark.parametrize("text,expected", [
    (SOFA, True), (BED, True), ("ORD-SOFA-CUSTOMIZED", True), ("ORD-GỐI SOFA - CUSTOM", True),
    ("Tab đầu giường\nKích thước Nội thất: Custom: 500x550x450", True),
    (CHAIR, False), ("Customer sample", False), ("Customs clearance", False),
    ("Tủ Tivi (W1000xD750xH450)", False), ("", False)])
def test_custom_wording_in_product_or_description(text, expected):
    assert custom.is_custom_line({"product_id": [1, text], "name": ""}) is expected
    assert custom.is_custom_line({"product_id": [1, "Plain"], "name": text}) is expected


@pytest.mark.parametrize("products,expected", [
    ([], None), ([SOFA], custom.FULL), ([SOFA, BED], custom.FULL), ([SOFA, CHAIR], custom.MIXED),
    ([CHAIR], custom.STANDARD)])
def test_classify_ignores_services_downpayments_and_notes(products, expected):
    odoo = Odoo()
    odoo.line(1, *products, {"product_id": [2, "Phí vận chuyển"], "product_type": "service"},
              {"product_id": [3, "Down payment"], "is_downpayment": True},
              {"product_id": False, "name": "Ghi chú: hàng custom", "display_type": "line_note"})
    assert custom.classify(odoo.lines) == expected


def test_empty_order_rotates_then_moves_to_custom_op_when_lines_arrive(odoo):
    odoo.add(1)
    cycle(odoo)
    assert odoo.op(1) == 23
    odoo.line(1, SOFA)
    cycle(odoo)
    assert odoo.op(1) == QUAN and odoo.followers == []


def test_adding_standard_product_returns_original_op_and_follows(odoo):
    odoo.add(1)
    cycle(odoo)
    odoo.line(1, SOFA)
    cycle(odoo)
    odoo.add(2)
    cycle(odoo)
    odoo.line(1, CHAIR)
    cycle(odoo)
    assert odoo.op(1) == 23 and odoo.followers == [(1, PARTNER)]


def test_full_custom_at_creation_does_not_consume_a_turn(odoo):
    odoo.add(1, op=23, created=OLD)
    odoo.add(2, SOFA, name="O-BG-2612-0800")
    odoo.add(3, CHAIR)
    cycle(odoo)
    assert (odoo.op(2), odoo.op(3)) == (QUAN, 6)
    odoo.line(2, CHAIR)
    cycle(odoo)
    assert odoo.op(2) == 27 and odoo.followers == [(2, PARTNER)]


def test_mixed_keeps_rotation_and_follows_once(odoo):
    odoo.add(1, SOFA, CHAIR)
    router = cycle(odoo)
    assert odoo.op(1) == 23 and odoo.followers == [(1, PARTNER)]
    odoo.followers.clear()  # someone removes the follower
    odoo.line(1, CHAIR)
    cycle(odoo, router)
    cycle(odoo)
    assert odoo.followers == []


def test_standard_order_is_plain_rotation(odoo):
    odoo.add(1, CHAIR)
    cycle(odoo)
    assert odoo.op(1) == 23 and odoo.followers == []


@pytest.mark.parametrize("name,created", [("BG-2612-1400", OLD), ("F-BG-2612-0010", NEW), ("SO-2612-0010", NEW)])
def test_out_of_scope_orders_never_use_custom_op(odoo, name, created):
    odoo.add(1, SOFA, name=name, created=created)
    odoo.add(2, SOFA, CHAIR, name=name, created=created)
    cycle(odoo)
    assert (odoo.op(1), odoo.op(2)) == (23, 6) and odoo.followers == []


@pytest.mark.parametrize("manual", [25, 6])
def test_human_op_is_never_overwritten(odoo, manual):
    odoo.add(1)
    cycle(odoo)
    odoo.orders[1][rr.FIELD] = [manual, "OP"]
    odoo.line(1, SOFA)
    cycle(odoo)
    assert odoo.op(1) == manual
    odoo.line(1, CHAIR)
    cycle(odoo)
    assert odoo.op(1) == manual and odoo.followers == [(1, PARTNER)]


def test_human_choosing_custom_op_is_kept_when_order_becomes_mixed(odoo):
    odoo.add(1, SOFA, CHAIR, op=QUAN)
    cycle(odoo)
    assert odoo.op(1) == QUAN


def test_lost_state_treats_existing_op_as_human(odoo, tmp_path):
    odoo.add(1)
    cycle(odoo)
    (tmp_path / "state.json").write_text("{broken")
    odoo.line(1, SOFA)
    cycle(odoo)
    assert odoo.op(1) == 23


def test_one_last_look_after_confirmation_then_hands_off(odoo):
    odoo.add(1)
    cycle(odoo)
    odoo.line(1, SOFA)
    odoo.orders[1]["state"] = "sale"
    router = cycle(odoo)
    assert odoo.op(1) == QUAN and router.state.orders == {}
    odoo.line(1, CHAIR)
    cycle(odoo, router)
    assert odoo.op(1) == QUAN and odoo.followers == []


def test_cancelled_order_is_dropped_untouched(odoo):
    odoo.add(1)
    cycle(odoo)
    odoo.line(1, SOFA)
    odoo.orders[1]["state"] = "cancel"
    router = cycle(odoo)
    assert odoo.op(1) == 23 and router.state.orders == {}


def test_idle_poll_reads_no_lines_and_writes_nothing(odoo):
    odoo.add(1, SOFA, CHAIR)
    router = cycle(odoo)
    odoo.calls.clear()
    router.poll()
    assert [c[:2] for c in odoo.calls] == [("sale.order", "search_read"), ("sale.order.line", "formatted_read_group")]


def test_replaced_or_deleted_line_is_noticed(odoo):
    odoo.add(1, SOFA, CHAIR)
    router = cycle(odoo)
    odoo.lines = [line for line in odoo.lines if line["product_id"][1] != CHAIR]
    cycle(odoo, router)
    assert odoo.op(1) == QUAN


def test_change_between_poll_and_write_is_respected(odoo):
    odoo.add(1)
    router = cycle(odoo)
    odoo.orders[1][rr.FIELD] = [25, "OP"]
    router._move(1, 23, QUAN, custom.FULL)
    assert odoo.op(1) == 25


def test_disabled_without_full_configuration(odoo, monkeypatch):
    for name in ("OP_CUSTOM_OP_ID", "OP_CUSTOM_PARTNER_ID", "OP_CUSTOM_SINCE"):
        with monkeypatch.context() as patch:
            patch.setattr(rr.Config, name, None)
            assert rr.make_custom_router(odoo) is None
            assert rr.RoundRobinWorker().status()["custom_op_id"] is None
    assert rr.RoundRobinWorker().status()["custom_op_id"] == QUAN


def test_worker_runs_router_after_assignment(odoo, monkeypatch):
    odoo.add(1, SOFA)
    odoo.add(2, SOFA, CHAIR)
    monkeypatch.setattr(rr, "get_models", lambda: odoo)
    monkeypatch.setattr(rr.random, "uniform", lambda *args: 0)
    worker = rr.RoundRobinWorker()
    waits = iter([False, True])
    worker._stop = type("Stop", (), {"wait": lambda self, delay: next(waits), "is_set": lambda self: False})()
    odoo.__class__.__enter__, odoo.__class__.__exit__ = (lambda self: self), (lambda self, *args: None)
    worker._run()
    assert worker.errors == 0 and (odoo.op(1), odoo.op(2)) == (QUAN, 23)
    assert odoo.followers == [(2, PARTNER)]
