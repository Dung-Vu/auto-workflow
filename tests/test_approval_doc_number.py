"""Document number: department path mapping + type sync after first save."""
from unittest.mock import patch

import services.approval_doc_number as dn


def test_dept_code_walks_full_path():
    assert dn._dept_code("BOD / Operation Office / HR") == "HR"
    assert dn._dept_code("BOD / Operation Office / HR / Office Supports") == "HR"
    assert dn._dept_code("BOD / Commercial Office / Business Development / BD-ORD") == "BD"
    assert dn._dept_code("BOD / Commercial Office / Marketing") == "MKT"
    assert dn._dept_code("BOD / Operation Office / Supply Chain / Warehouse") == "SC"
    assert dn._dept_code("BOD / Accounting & Finance") == "ACC"
    assert dn._dept_code("Human Resources") == "HR"
    assert dn._dept_code("BOD / CEO Office") == "OTH"
    assert dn._dept_code(None) == "NoDept"


def test_synced_type_number():
    assert dn._synced_type_number("4320/XX-OTH/BON", "TB") == "4320/TB-OTH/BON"
    assert dn._synced_type_number("4320/TB-HR/BON", "CV") == "4320/CV-HR/BON"
    assert dn._synced_type_number("4320/TB-HR/BON", "TB") is None
    assert dn._synced_type_number("4320/XX-OTH/BON", False) is None
    # hand-typed numbers are never rewritten
    assert dn._synced_type_number("2353/TB-BON", "CV") is None
    assert dn._synced_type_number("00000/XX-NoDept/BON", "TB") == "00000/TB-NoDept/BON"


def _rec(**kw):
    r = {"id": 1175, "name": "TB: x", "request_owner_id": [130, "Lộc"],
         "x_studio_documents_number": "4320/XX-OTH/BON", "x_studio_documents_types": "TB",
         "company_id": [1, "Bonario Vietnam"], "date_confirmed": False}
    r.update(kw)
    return r


def test_existing_number_gets_type_synced_without_new_sequence():
    with patch.object(dn.odoo, "read", return_value=[_rec()]), \
            patch.object(dn.odoo, "write") as w, \
            patch.object(dn.odoo, "execute") as ex:
        res = dn.generate_doc_number(1175)
    assert res["action"] == "type_synced"
    w.assert_called_once_with("approval.request", [1175], {"x_studio_documents_number": "4320/TB-OTH/BON"})
    ex.assert_not_called()


def test_confirmed_request_is_not_touched():
    with patch.object(dn.odoo, "read", return_value=[_rec(date_confirmed="2026-12-08 09:00:00")]), \
            patch.object(dn.odoo, "write") as w:
        res = dn.generate_doc_number(1175)
    assert res["action"] == "skipped"
    w.assert_not_called()


def test_new_number_uses_department_path():
    rec = _rec(x_studio_documents_number=False)
    with patch.object(dn.odoo, "read", return_value=[rec]), \
            patch.object(dn.odoo, "search_read", return_value=[{"id": 250, "department_id": [21, "BOD / Operation Office / HR"]}]), \
            patch.object(dn.odoo, "execute", return_value="4321"), \
            patch.object(dn.odoo, "write") as w:
        res = dn.generate_doc_number(1175)
    assert res["doc_number"] == "4321/TB-HR/BON"
    w.assert_called_once()


def test_poller_syncs_types():
    recs = [_rec(), _rec(id=2, x_studio_documents_number="2353/TB-BON", x_studio_documents_types="CV")]
    with patch.object(dn.odoo, "search", return_value=[]), \
            patch.object(dn.odoo, "search_read", return_value=recs), \
            patch.object(dn.odoo, "write") as w:
        n = dn._poll_missing_doc_numbers()
    assert n == 1
    w.assert_called_once_with("approval.request", [1175], {"x_studio_documents_number": "4320/TB-OTH/BON"})
