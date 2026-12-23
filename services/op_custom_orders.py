"""Custom-product routing on top of the OP rotation (helpdesk 1738).

New quotations whose name starts with an in-scope prefix (BG-, O-BG-):
- every product line is custom  -> OP in charge = the custom OP;
- custom and standard mixed     -> rotation OP stays, custom OP's contact follows;
- standard only                 -> plain rotation.

Sales usually add lines minutes or hours after creation, so orders are
re-evaluated whenever their lines change while draft/sent, plus one last time
once confirmed (some are confirmed seconds after the last line is added).
A local state file remembers what this worker wrote: any other OP value is a
human decision and is never overwritten. Losing the file is safe for the same
reason (every existing OP is then treated as human).
"""
import json
import logging
import os
import re
import tempfile

from config import Config

log = logging.getLogger(__name__)

# "Custom", "Customized", "CUSTOM-..." but not "customer" or "customs".
_CUSTOM = re.compile(r"(?<![^\W\d_])custom(?!er|s\b)", re.IGNORECASE)
OPEN_STATES = ("draft", "sent")
LINE_FIELDS = ["order_id", "name", "product_id", "product_type", "display_type", "is_downpayment"]
STANDARD, MIXED, FULL = "standard", "mixed", "full"


def enabled():
    return bool(Config.OP_CUSTOM_OP_ID and Config.OP_CUSTOM_PARTNER_ID and Config.OP_CUSTOM_SINCE)


def in_scope(order):
    """create_date and OP_CUSTOM_SINCE are both UTC 'YYYY-MM-DD HH:MM:SS'."""
    return (enabled() and (order.get("name") or "").startswith(Config.OP_CUSTOM_ORDER_PREFIXES)
            and (order.get("create_date") or "") >= Config.OP_CUSTOM_SINCE)


def is_custom_line(line):
    product = line.get("product_id")
    return bool(_CUSTOM.search(f"{product[1] if product else ''}\n{line.get('name') or ''}"))


def classify(lines):
    """FULL / MIXED / STANDARD, or None while the order has no product yet."""
    flags = [is_custom_line(line) for line in lines
             if line.get("product_id") and not line.get("display_type")
             and not line.get("is_downpayment") and line.get("product_type") != "service"]
    if not flags:
        return None
    return FULL if all(flags) else MIXED if any(flags) else STANDARD


class State:
    """{order_id: {"op": last OP written here, "rotated": rotation OP, "followed": bool}}"""

    def __init__(self, path):
        self.path = path
        self.orders = {}
        try:
            with open(path, encoding="utf-8") as fh:
                self.orders = json.load(fh)
        except FileNotFoundError:
            pass
        except ValueError:
            log.error("OP custom state file is unreadable; existing OPs are treated as manual")

    def get(self, order_id):
        return self.orders.get(str(order_id), {})

    def update(self, order_id, **values):
        self.orders.setdefault(str(order_id), {}).update(values)
        self._save()

    def sync(self, order_ids):
        """Track exactly these orders, keeping what is already known about them."""
        orders = {str(i): self.orders.get(str(i), {}) for i in order_ids}
        if orders != self.orders:
            self.orders = orders
            self._save()

    def forget(self, order_id):
        if self.orders.pop(str(order_id), None) is not None:
            self._save()

    def _save(self):
        folder = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".op_custom_")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self.orders, fh)
            os.replace(tmp, self.path)
        except BaseException:
            os.unlink(tmp)
            raise


class CustomRouter:
    """`call(model, method, args, kwargs)` runs one RPC; `next_op(order_id)` peeks the rotation."""

    def __init__(self, call, next_op, op_field, state=None):
        self.call = call
        self.next_op = next_op
        self.op_field = op_field
        self.state = state or State(Config.OP_CUSTOM_STATE_PATH)
        self._seen = {}  # order_id -> (line fingerprint, OP, state) already evaluated

    def kinds(self, order_ids):
        lines = self.call("sale.order.line", "search_read",
                          [[("order_id", "in", list(order_ids))]], {"fields": LINE_FIELDS})
        grouped = {oid: [] for oid in order_ids}
        for line in lines:
            grouped[line["order_id"][0]].append(line)
        return {oid: classify(rows) for oid, rows in grouped.items()}

    def assigned(self, order_id, op, rotated):
        """Record the first OP written by the rotation worker."""
        self.state.update(order_id, op=op, rotated=rotated)

    def _fingerprints(self, order_ids):
        rows = self.call("sale.order.line", "formatted_read_group",
                         [[("order_id", "in", order_ids)]],
                         {"groupby": ["order_id"], "aggregates": ["__count", "write_date:max", "id:max"]})
        return {r["order_id"][0]: (r["__count"], r["write_date:max"], r["id:max"]) for r in rows}

    def poll(self, should_stop=lambda: False):
        """Re-evaluate in-scope orders whose lines, OP or state changed since the last poll."""
        rows = self.call("sale.order", "search_read", [[
            (self.op_field, "!=", False), ("create_date", ">=", Config.OP_CUSTOM_SINCE),
            "|", ("state", "in", list(OPEN_STATES)),
            "&", ("state", "=", "sale"), ("id", "in", [int(i) for i in self.state.orders]),
        ]], {"fields": ["id", "name", "state", "create_date", self.op_field], "order": "id asc"})
        orders = {r["id"]: r for r in rows if in_scope(r)}
        self.state.sync(orders)
        if not orders:
            self._seen = {}
            return
        prints = self._fingerprints(list(orders))
        current = {oid: (prints.get(oid), o[self.op_field][0], o["state"]) for oid, o in orders.items()}
        self._seen = {oid: seen for oid, seen in self._seen.items() if oid in current}
        changed = [oid for oid, value in current.items() if self._seen.get(oid) != value]
        if not changed:
            return
        kinds = self.kinds(changed)
        for oid in changed:
            if should_stop():
                return
            self._apply(oid, orders[oid][self.op_field][0], kinds[oid])
            self._seen[oid] = current[oid]
            if orders[oid]["state"] == "sale":
                self.state.forget(oid)  # final look done

    def _apply(self, oid, op, kind):
        if kind is None:
            return
        known = self.state.get(oid)
        custom_op = Config.OP_CUSTOM_OP_ID
        ours = known.get("op") == op
        if ours and kind == FULL and op != custom_op:
            self._move(oid, op, custom_op, kind)
        elif ours and kind != FULL and op == custom_op:
            self._move(oid, op, known.get("rotated") or self.next_op(oid), kind)
        # Once only: if someone removes the follower later, do not add it back.
        if kind == MIXED and not self.state.get(oid).get("followed"):
            self.call("sale.order", "message_subscribe", [[oid]],
                      {"partner_ids": [Config.OP_CUSTOM_PARTNER_ID]})
            self.state.update(oid, followed=True)
            log.info("Order %s is mixed -> custom OP follows", oid)

    def _move(self, oid, old, new, kind):
        # Recheck right before writing: a human may have changed it since the poll.
        fresh = self.call("sale.order", "search_read", [[
            ("id", "=", oid), ("state", "in", [*OPEN_STATES, "sale"]), (self.op_field, "=", old),
        ]], {"fields": ["id"], "limit": 1})
        if not fresh or not new:
            return
        if not self.call("sale.order", "write", [[oid], {self.op_field: new}], {}):
            raise RuntimeError("OP custom write returned false")
        values = {"op": new}
        if new != Config.OP_CUSTOM_OP_ID:
            values["rotated"] = new
        self.state.update(oid, **values)
        log.info("Order %s is %s: OP %s -> %s", oid, kind, old, new)
