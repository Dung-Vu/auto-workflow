"""Document number: format "{seq}/{type}-{company}" + type sync after first save."""
from unittest.mock import patch

import services.approval_doc_number as dn


def test_synced_type_number():
    # old format (with department) is rebuilt in the new format when the type changes
    assert dn._synced_type_number("4320/XX-OTH/BON", "TB") == "4320/TB-BON"
    assert dn._synced_type_number("00000/XX-NoDept/BON", "TB") == "00000/TB-BON"
    # new format
    assert dn._synced_type_number("4321/XX-BON", "CV") == "4321/CV-BON"
    assert dn._synced_type_number("4321/TB-FUR", "QD") == "4321/QD-FUR"
    # nothing to change
    assert dn._synced_type_number("4320/TB-HR/BON", "TB") is None
    assert dn._synced_type_number("4321/TB-BON", "TB") is None
    assert dn._synced_type_number("4320/XX-OTH/BON", False) is None
    # hand-typed numbers are never rewritten
    assert dn._synced_type_number("TB-01/2026", "CV") is None
    assert dn._synced_type_number("2353/TB- BON", "CV") is None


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
    w.assert_called_once_with("approval.request", [1175], {"x_studio_documents_number": "4320/TB-BON"})
    ex.assert_not_called()


def test_confirmed_request_is_not_touched():
    with patch.object(dn.odoo, "read", return_value=[_rec(date_confirmed="2026-12-08 09:00:00")]), \
            patch.object(dn.odoo, "write") as w:
        res = dn.generate_doc_number(1175)
    assert res["action"] == "skipped"
    w.assert_not_called()


def test_new_number_has_no_department():
    rec = _rec(x_studio_documents_number=False)
    with patch.object(dn.odoo, "read", return_value=[rec]), \
            patch.object(dn.odoo, "search_read") as sr, \
            patch.object(dn.odoo, "execute", return_value="4321"), \
            patch.object(dn.odoo, "write") as w:
        res = dn.generate_doc_number(1175)
    assert res["doc_number"] == "4321/TB-BON"
    w.assert_called_once_with("approval.request", [1175], {"x_studio_documents_number": "4321/TB-BON"})
    sr.assert_not_called()


def test_new_number_without_type_then_synced():
    rec = _rec(x_studio_documents_number=False, x_studio_documents_types=False)
    with patch.object(dn.odoo, "read", return_value=[rec]), \
            patch.object(dn.odoo, "execute", return_value="4322"), \
            patch.object(dn.odoo, "write"):
        assert dn.generate_doc_number(1175)["doc_number"] == "4322/XX-BON"
    assert dn._synced_type_number("4322/XX-BON", "QT") == "4322/QT-BON"


def test_poller_syncs_types():
    recs = [_rec(), _rec(id=2, x_studio_documents_number="TB-01/2026", x_studio_documents_types="CV"),
            _rec(id=3, x_studio_documents_number="4300/TB-HR/BON", x_studio_documents_types="TB")]
    with patch.object(dn.odoo, "search", return_value=[]), \
            patch.object(dn.odoo, "search_read", return_value=recs), \
            patch.object(dn.odoo, "write") as w:
        n = dn._poll_missing_doc_numbers()
    assert n == 1
    w.assert_called_once_with("approval.request", [1175], {"x_studio_documents_number": "4320/TB-BON"})
