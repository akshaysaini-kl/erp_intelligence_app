"""Site tests for the ``export_records`` MCP tool.

* Permissions are tested with ToDo, which every site has: users without System Manager
  only see the ToDos they own or are assigned (ToDo's permission query condition).
* Child tables are tested with Contact and its ``phone_nos`` table (Contact Phone).
* The tool is called through ``execute()``; ``_safe_execute`` is not used because it
  writes audit rows. ``frappe.log_error`` is replaced for every test.
* Configuration overrides are in memory only (``mock.patch.dict``). Every record and
  File is created inside the test transaction, which is rolled back at the end; files
  still on disk are removed.

Run with:  bench --site <site> run-tests --module erp_intelligence.tests.test_export_records_tool
"""

import csv
import datetime
import os
from unittest import mock

import frappe
import openpyxl
from frappe.core.doctype.file.utils import find_file_by_url
from frappe.tests.utils import FrappeTestCase

from erp_intelligence.services import record_export_service as svc
from erp_intelligence.services.record_export_service import RecordExportError
from erp_intelligence.tools.export_records import TOOL_NAME, ExportRecords
from erp_intelligence.utils import fac_tool_configuration as fac_config

OWNER = "records-export-owner@example.com"
OTHER = "records-export-other@example.com"
ENABLED = {"assistant_tools": {TOOL_NAME: {"enabled": True}}}
MARK = "export-records-test"
# ToDo's description is a Text Editor field, which is not queryable, so the test ToDos
# are found by an unusual date instead.
TODO_DATE = "2099-12-31"


class TestExportRecordsTool(FrappeTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._paths: list[str] = []
        for email in (OWNER, OTHER):
            if not frappe.db.exists("User", email):
                user = frappe.get_doc(
                    {
                        "doctype": "User",
                        "email": email,
                        "first_name": email.split("@")[0],
                        "send_welcome_email": 0,
                        "roles": [{"role": "Sales User"}],
                    }
                )
                user.flags.no_welcome_mail = True
                user.insert(ignore_permissions=True)
        # Three ToDos for OWNER, one for OTHER.
        for user, count in ((OWNER, 3), (OTHER, 1)):
            frappe.set_user(user)
            for index in range(count):
                # Inserted as the user, so the user owns it; create permission itself
                # is not under test (site apps may restrict it).
                frappe.get_doc(
                    {
                        "doctype": "ToDo",
                        "description": f"{MARK} {user} {index}",
                        "date": TODO_DATE,
                        "priority": "Medium",
                        # Users without System Manager see ToDos allocated to them.
                        "allocated_to": user,
                    }
                ).insert(ignore_permissions=True)
        frappe.set_user("Administrator")
        # Two contacts: three and two phone rows. Only rows whose is_primary_phone is
        # greater than is_primary_mobile_no match the row condition (one per contact).
        for name, phones in (
            ("Alpha", [("111", 1, 0), ("112", 0, 1), ("113", 0, 0)]),
            ("Beta", [("221", 1, 0), ("222", 0, 0)]),
        ):
            frappe.get_doc(
                {
                    "doctype": "Contact",
                    "first_name": f"{MARK}-{name}",
                    "phone_nos": [
                        {"phone": phone, "is_primary_phone": primary, "is_primary_mobile_no": mobile}
                        for phone, primary, mobile in phones
                    ],
                }
            ).insert(ignore_permissions=True)

    @classmethod
    def tearDownClass(cls):
        frappe.set_user("Administrator")
        super().tearDownClass()
        frappe.db.rollback()
        for path in cls._paths:
            if os.path.exists(path):
                os.remove(path)

    def setUp(self):
        log_error = mock.patch.object(frappe, "log_error")
        self.log_error = log_error.start()
        self.addCleanup(log_error.stop)
        self.addCleanup(frappe.set_user, "Administrator")

    # ----------------------------------------------------------------- helpers

    def run_tool(self, arguments, *, user="Administrator", config=None):
        frappe.set_user(user)
        with mock.patch.dict(frappe.conf, {**ENABLED, **(config or {})}):
            result = ExportRecords().execute(arguments)
        if result.get("file_id"):
            self._paths.append(frappe.get_doc("File", result["file_id"]).get_full_path())
        return result

    def todo_args(self, mode, **extra):
        return {
            "mode": mode,
            "doctype": "ToDo",
            "filters": [{"field": "date", "operator": "=", "value": TODO_DATE}],
            "fields": ["name", "allocated_to", "priority", "date"],
            **extra,
        }

    def phone_args(self, mode, **extra):
        return {
            "mode": mode,
            "doctype": "Contact",
            "filters": [{"field": "first_name", "operator": "like", "value": f"{MARK}-%"}],
            "fields": ["name", "first_name", "phone"],
            "child_table": "phone_nos",
            "child_fields": ["phone", "is_primary_phone", "is_primary_mobile_no"],
            "row_conditions": [
                {"field": "is_primary_phone", "operator": ">", "compare_to": "is_primary_mobile_no"}
            ],
            "computed_columns": [
                {"name": "flags", "operation": "add", "fields": ["is_primary_phone", "is_primary_mobile_no"]}
            ],
            **extra,
        }

    def read_xlsx(self, result):
        path = frappe.get_doc("File", result["file_id"]).get_full_path()
        sheet = openpyxl.load_workbook(path, read_only=True).active
        return [list(row) for row in sheet.iter_rows(values_only=True)]

    # ------------------------------------------------------------------- count

    def test_count_respects_row_level_permissions(self):
        self.assertEqual(self.run_tool(self.todo_args("count"), user=OWNER)["document_count"], 3)
        self.assertEqual(self.run_tool(self.todo_args("count"), user=OTHER)["document_count"], 1)
        self.assertEqual(self.run_tool(self.todo_args("count"))["document_count"], 4)

    def test_count_returns_no_rows(self):
        result = self.run_tool(self.phone_args("count"))
        self.assertEqual((result["document_count"], result["rows_scanned"], result["row_count"]), (2, 5, 2))
        self.assertNotIn("records", result)
        # Without the row condition every child row counts.
        result = self.run_tool({**self.phone_args("count"), "row_conditions": None})
        self.assertEqual(result["row_count"], 5)
        # A child filter narrows the rows read.
        result = self.run_tool(
            {**self.phone_args("count"), "row_conditions": None,
             "child_filters": [{"field": "phone", "operator": "like", "value": "11%"}]}
        )
        self.assertEqual(result["row_count"], 3)

    def test_count_is_the_same_across_parent_pages(self):
        config = {"erp_intelligence_records_export_parent_batch": 1}
        self.assertEqual(self.run_tool(self.phone_args("count"), config=config)["row_count"], 2)
        self.assertEqual(self.run_tool(self.todo_args("count", row_conditions=[]), config=config)["row_count"], 4)

    # ------------------------------------------------------------------ sample

    def test_sample_has_the_file_columns_and_few_rows(self):
        result = self.run_tool(self.phone_args("sample", sample_size=1))
        self.assertEqual(result["returned_count"], 1)
        self.assertTrue(result["has_more"])
        names = [column["name"] for column in result["columns"]]
        # The child "phone" collides with the parent's "phone" field.
        self.assertEqual(
            names,
            ["name", "first_name", "phone", "phone_nos.phone", "is_primary_phone", "is_primary_mobile_no", "flags"],
        )
        headers = [column["header"] for column in result["columns"]]
        self.assertEqual(len(headers), len(set(headers)))
        record = result["records"][0]
        self.assertEqual(set(record), set(names))
        self.assertEqual((record["is_primary_phone"], record["flags"]), (1, 1))
        result = self.run_tool(self.phone_args("sample"))
        self.assertEqual((result["returned_count"], result["has_more"]), (2, False))

    # ------------------------------------------------------------------ export

    def test_export_writes_every_matching_row_to_a_private_file(self):
        result = self.run_tool(
            self.phone_args(
                "export",
                file_name="phones",
                sort=[{"column": "first_name", "direction": "desc"}],
            ),
            user="Administrator",
        )
        self.assertEqual((result["status"], result["total_records"], result["document_count"]), ("completed", 2, 2))
        file_doc = frappe.get_doc("File", result["file_id"])
        self.assertEqual((file_doc.is_private, file_doc.folder), (1, svc.EXPORT_FOLDER))
        self.assertTrue(result["download_url"].endswith(file_doc.file_url))
        rows = self.read_xlsx(result)
        self.assertEqual(len(rows), 3)
        self.assertEqual([row[1] for row in rows[1:]], [f"{MARK}-Beta", f"{MARK}-Alpha"])
        self.assertEqual([row[3] for row in rows[1:]], ["221", "111"])

    def test_export_csv_and_column_selection(self):
        result = self.run_tool(
            self.todo_args("export", file_name="todos", file_format="csv", columns=["priority", "name"]),
            user=OWNER,
        )
        path = frappe.get_doc("File", result["file_id"]).get_full_path()
        with open(path, encoding="utf-8-sig") as handle:
            rows = list(csv.reader(handle))
        self.assertEqual(len(rows), 4)
        self.assertEqual(len(rows[0]), 2)
        self.assertEqual(rows[0], ["Priority", "ID"])
        owners = {frappe.db.get_value("ToDo", row[1], "allocated_to") for row in rows[1:]}
        self.assertEqual(owners, {OWNER})

    def test_only_the_owner_can_open_the_file(self):
        result = self.run_tool(self.todo_args("export", file_name="todos"), user=OWNER)
        file_url = frappe.get_doc("File", result["file_id"]).file_url
        frappe.set_user(OWNER)
        self.assertEqual(find_file_by_url(file_url).name, result["file_id"])
        frappe.set_user(OTHER)
        self.assertIsNone(find_file_by_url(file_url))

    def test_export_with_no_rows_creates_no_file(self):
        before = frappe.db.count("File", {"folder": svc.EXPORT_FOLDER})
        arguments = self.todo_args("export", file_name="none")
        arguments["filters"] = [{"field": "date", "operator": "=", "value": "2099-12-30"}]
        with self.assertRaisesRegex(RecordExportError, "No rows match"):
            self.run_tool(arguments, user=OWNER)
        self.assertEqual(frappe.db.count("File", {"folder": svc.EXPORT_FOLDER}), before)

    def test_large_export_runs_in_the_background(self):
        config = {"erp_intelligence_records_export_sync_rows": 1}
        with mock.patch("frappe.enqueue") as enqueue:
            queued = self.run_tool(self.todo_args("export", file_name="todos"), user=OWNER, config=config)
        self.assertEqual(queued["status"], "queued")
        kwargs = enqueue.call_args.kwargs
        self.assertEqual(kwargs["export_id"], queued["job_id"])
        self.assertTrue(kwargs["enqueue_after_commit"])
        status = self.run_tool({"mode": "status", "job_id": queued["job_id"]}, user=OWNER)
        self.assertEqual(status["status"], "queued")

        # What the worker runs, as the same user.
        frappe.set_user(OWNER)
        with mock.patch.dict(frappe.conf, {**ENABLED, **config}), mock.patch.object(frappe.db, "commit"):
            svc.run_export_job(export_id=queued["job_id"], request=kwargs["request"])
        status = self.run_tool({"mode": "status", "job_id": queued["job_id"]}, user=OWNER)
        self.assertEqual((status["status"], status["total_records"]), ("completed", 3))
        self._paths.append(frappe.get_doc("File", status["file_id"]).get_full_path())
        # Another user cannot see the job.
        with self.assertRaisesRegex(RecordExportError, "No export job"):
            self.run_tool({"mode": "status", "job_id": queued["job_id"]}, user=OTHER)

    def test_background_job_reports_a_failure(self):
        frappe.set_user(OWNER)
        job_id = "abc123"
        svc._set_job(job_id, {"status": "queued", "owner": OWNER})
        request = self.todo_args("export", file_name="todos")
        with mock.patch.dict(frappe.conf, {**ENABLED, "erp_intelligence_records_export_max_rows": 1}), \
                mock.patch.object(frappe.db, "rollback"):
            svc.run_export_job(export_id=job_id, request=request)
        status = self.run_tool({"mode": "status", "job_id": job_id}, user=OWNER)
        self.assertEqual(status["status"], "failed")
        self.assertIn("one file holds at most 1", status["error"])

    # ---------------------------------------------------------------- grouped
    def grouped_phone_args(self, mode, **extra):
        # Alpha has phones 111, 112, 113 (one primary); Beta has 221, 222 (one primary).
        return {
            "mode": mode,
            "doctype": "Contact",
            "filters": [{"field": "first_name", "operator": "like", "value": f"{MARK}-%"}],
            "fields": ["name", "first_name"],
            "child_table": "phone_nos",
            "child_fields": ["phone", "is_primary_phone", "is_primary_mobile_no"],
            "computed_columns": [
                {"name": "flags", "operation": "add", "fields": ["is_primary_phone", "is_primary_mobile_no"]}
            ],
            "group_by": ["first_name"],
            "aggregations": [
                {"name": "lines", "operation": "count"},
                {"name": "primary", "operation": "sum", "field": "is_primary_phone"},
                {"name": "flag_total", "operation": "sum", "field": "flags"},
                {"name": "phones", "operation": "count_distinct", "field": "phone"},
                {"name": "contacts", "operation": "count_distinct", "field": "name"},
                {"name": "avg_mobile", "operation": "avg", "field": "is_primary_mobile_no"},
                {"name": "max_mobile", "operation": "max", "field": "is_primary_mobile_no"},
            ],
            "sort": [{"column": "lines", "direction": "desc"}],
            **extra,
        }

    def test_grouped_sample_is_sorted_and_aggregated(self):
        result = self.run_tool(self.grouped_phone_args("sample"))
        self.assertEqual((result["group_count"], result["rows_aggregated"], result["has_more"]), (2, 5, False))
        self.assertEqual(
            [column["name"] for column in result["columns"]],
            ["first_name", "lines", "primary", "flag_total", "phones", "contacts", "avg_mobile", "max_mobile"],
        )
        alpha, beta = result["records"]
        self.assertEqual(alpha["first_name"], f"{MARK}-Alpha")
        self.assertEqual(
            (alpha["lines"], alpha["primary"], alpha["flag_total"], alpha["phones"], alpha["contacts"], alpha["max_mobile"]),
            (3, 1, 2, 3, 1, 1),
        )
        self.assertAlmostEqual(alpha["avg_mobile"], 1 / 3, places=6)
        self.assertEqual((beta["lines"], beta["primary"], beta["flag_total"], beta["max_mobile"]), (2, 1, 1, 0))

    def test_grouped_limit_count_and_export(self):
        arguments = self.grouped_phone_args("count")
        arguments["aggregations"] = [{"name": "lines", "operation": "count"}]
        result = self.run_tool(arguments)
        self.assertEqual((result["group_count"], result["row_count"]), (2, 5))
        result = self.run_tool({**arguments, "mode": "sample", "limit": 1})
        self.assertEqual((result["group_count"], result["has_more"]), (1, False))
        self.assertEqual(result["records"], [{"first_name": f"{MARK}-Alpha", "lines": 3}])
        result = self.run_tool({**arguments, "mode": "export", "file_name": "top_contacts", "limit": 1})
        self.assertEqual((result["total_records"], result["group_count"], result["rows_aggregated"]), (1, 2, 5))
        self.assertEqual(self.read_xlsx(result)[1:], [[f"{MARK}-Alpha", 3]])
        # Totals without group_by: one row.
        result = self.run_tool(
            {**arguments, "mode": "export", "file_name": "total", "group_by": None,
             "sort": None, "columns": ["lines"]}
        )
        self.assertEqual(self.read_xlsx(result), [["Count"], [5]])

    def test_grouped_counts_respect_row_level_permissions(self):
        arguments = self.todo_args(
            "sample", group_by=["allocated_to"], aggregations=[{"name": "todos", "operation": "count"}]
        )
        result = self.run_tool(arguments, user=OWNER)
        self.assertEqual(result["records"], [{"allocated_to": OWNER, "todos": 3}])
        result = self.run_tool(
            {**arguments, "sort": [{"column": "todos", "direction": "desc"}]}
        )
        self.assertEqual(
            result["records"], [{"allocated_to": OWNER, "todos": 3}, {"allocated_to": OTHER, "todos": 1}]
        )

    def test_invalid_grouping_is_rejected(self):
        base = self.grouped_phone_args("count")
        cases = [
            ({**base, "group_by": ["missing"]}, "group_by columns not found"),
            ({**base, "aggregations": [{"name": "x", "operation": "median", "field": "flags"}]}, "operation must be one of"),
            ({**base, "aggregations": [{"name": "x", "operation": "sum", "field": "phone"}]}, "needs a number column"),
            ({**base, "aggregations": [{"name": "x", "operation": "sum"}]}, "needs a field"),
            ({**base, "aggregations": [{"name": "first_name", "operation": "count"}]}, "already used"),
            ({**base, "aggregations": [{"name": "x", "operation": "count", "field": "first_name"}]}, "also in group_by"),
            ({**base, "aggregations": [{"name": "x", "operation": "sum", "field": "missing"}]}, "not a column"),
            ({**base, "sort": [{"column": "phone", "direction": "asc"}]}, "not an output column"),
            ({**base, "limit": 0}, "limit must be"),
        ]
        for arguments, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(RecordExportError, message):
                self.run_tool(arguments)

    # ------------------------------------------------------------------ joins
    def contacts(self):
        return {
            name: frappe.db.get_value("Contact", {"first_name": f"{MARK}-{name}"}, "name")
            for name in ("Alpha", "Beta")
        }

    def add_contact_todos(self):
        """ToDos that refer to the contacts: Alpha has a High one (OWNER) and a Low one
        (OTHER); Beta has none."""
        alpha = self.contacts()["Alpha"]
        frappe.set_user("Administrator")
        if frappe.db.exists("ToDo", {"reference_name": alpha, "date": "2099-11-15"}):
            return  # Records stay until the class rolls back.
        for user, priority in ((OWNER, "High"), (OTHER, "Low")):
            frappe.get_doc(
                {
                    "doctype": "ToDo",
                    "description": f"{MARK} ref {priority}",
                    "date": "2099-11-15",
                    "priority": priority,
                    "allocated_to": user,
                    "reference_type": "Contact",
                    "reference_name": alpha,
                }
            ).insert(ignore_permissions=True)

    def join_args(self, mode, **extra):
        return {
            "mode": mode,
            "doctype": "Contact",
            "filters": [{"field": "first_name", "operator": "like", "value": f"{MARK}-%"}],
            "joins": [{"alias": "phones", "child_table": "phone_nos"}],
            **extra,
        }

    def test_joins_child_rows_grouping_and_row_columns(self):
        result = self.run_tool(
            self.join_args(
                "sample",
                group_by=["first_name"],
                aggregations=[
                    {"name": "lines", "operation": "count"},
                    {"name": "primary", "operation": "sum", "field": "phones.is_primary_phone"},
                    {"name": "phones", "operation": "count_distinct", "field": "phones.phone"},
                    {"name": "flag_total", "operation": "sum", "field": "flags"},
                ],
                computed_columns=[
                    {"name": "flags", "operation": "add", "fields": ["phones.is_primary_phone", "phones.is_primary_mobile_no"]}
                ],
                sort=[{"column": "lines", "direction": "desc"}],
            )
        )
        self.assertEqual((result["group_count"], result["has_more"]), (2, False))
        self.assertEqual(
            result["records"],
            [
                {"first_name": f"{MARK}-Alpha", "lines": 3, "primary": 1, "phones": 3, "flag_total": 2},
                {"first_name": f"{MARK}-Beta", "lines": 2, "primary": 1, "phones": 2, "flag_total": 1},
            ],
        )
        # Row level: a row condition and computed columns, sorted like the file.
        result = self.run_tool(
            self.join_args(
                "sample",
                fields=["first_name", {"field": "phones.phone", "as": "number", "header": "Number"}],
                computed_columns=[
                    {"name": "twice", "operation": "multiply", "fields": ["phones.is_primary_phone", "phones.is_primary_phone"]},
                    {"name": "ratio", "operation": "divide", "fields": ["phones.is_primary_phone", "phones.is_primary_mobile_no"]},
                ],
                row_conditions=[{"field": "phones.is_primary_phone", "operator": ">", "compare_to": "phones.is_primary_mobile_no"}],
                sort=[{"column": "number", "direction": "desc"}],
            )
        )
        self.assertEqual((result["row_count"], result["document_count"]), (2, 2))
        self.assertEqual([row["number"] for row in result["records"]], ["221", "111"])
        self.assertEqual((result["records"][0]["twice"], result["records"][0]["ratio"]), (1, None))
        self.assertIn("Number", [column["header"] for column in result["columns"]])

    def test_joins_lookup_doctype_link_period_having_and_limit(self):
        self.add_contact_todos()
        lookup = {
            "alias": "todo",
            "doctype": "ToDo",
            "on": [{"field": "reference_name", "equals": "name"}],
            "filters": [
                {"field": "reference_type", "operator": "=", "value": "Contact"},
                {"field": "priority", "operator": "=", "value": "High"},
            ],
        }
        arguments = self.join_args(
            "sample",
            joins=[lookup],
            group_by=["first_name"],
            aggregations=[{"name": "high", "operation": "count_distinct", "field": "todo.name"}],
            sort=[{"column": "high", "direction": "desc"}],
        )
        # A left join keeps Beta with no matching ToDo; an inner join drops it.
        self.assertEqual(
            [(row["first_name"][-5:], row["high"]) for row in self.run_tool(arguments)["records"]],
            [("Alpha", 1), ("-Beta", 0)],
        )
        inner = {**arguments, "joins": [{**lookup, "type": "inner"}]}
        self.assertEqual(self.run_tool(inner)["group_count"], 1)
        # having and limit.
        having = {**arguments, "having": [{"column": "high", "operator": ">", "value": 0}]}
        self.assertEqual(self.run_tool({**having, "mode": "count"})["group_count"], 1)
        limited = self.run_tool({**arguments, "limit": 1})
        self.assertEqual((limited["group_count"], limited["returned_count"]), (1, 1))
        # Link field join and grouping by month.
        result = self.run_tool(
            {
                "mode": "sample",
                "doctype": "ToDo",
                "filters": [{"field": "date", "operator": ">=", "value": "2099-11-01"}],
                "joins": [{"alias": "user", "link_field": "allocated_to"}],
                "group_by": [{"field": "date", "period": "month", "as": "month"}, "user.email"],
                "aggregations": [{"name": "todos", "operation": "count"}],
                "sort": [{"column": "month", "direction": "asc"}, {"column": "email", "direction": "asc"}],
            }
        )
        self.assertEqual(
            [(row["month"], row["email"], row["todos"]) for row in result["records"]],
            [("2099-11", OTHER, 1), ("2099-11", OWNER, 1), ("2099-12", OTHER, 1), ("2099-12", OWNER, 3)],
        )

    def test_joins_apply_row_permissions_of_every_doctype(self):
        self.add_contact_todos()
        arguments = {
            "mode": "sample",
            "doctype": "Contact",
            "filters": [{"field": "first_name", "operator": "=", "value": f"{MARK}-Alpha"}],
            "joins": [
                {"alias": "todo", "doctype": "ToDo", "on": [{"field": "reference_name", "equals": "name"}]}
            ],
            "group_by": ["first_name"],
            "aggregations": [{"name": "todos", "operation": "count_distinct", "field": "todo.name"}],
        }
        # Administrator sees both ToDos; OWNER only the one allocated to OWNER.
        self.assertEqual(self.run_tool(arguments)["records"][0]["todos"], 2)
        self.assertEqual(self.run_tool(arguments, user=OWNER)["records"][0]["todos"], 1)
        # The base DocType is filtered too: OWNER sees only own ToDos.
        todos = {
            "mode": "count",
            "doctype": "ToDo",
            "filters": [{"field": "date", "operator": "=", "value": TODO_DATE}],
            "joins": [],
        }
        self.assertEqual(self.run_tool(todos, user=OWNER)["row_count"], 3)
        self.assertEqual(self.run_tool(todos)["row_count"], 4)
        # A DocType the user may not read cannot be joined.
        with self.assertRaises(frappe.PermissionError):
            self.run_tool(
                {**todos, "joins": [{"alias": "err", "doctype": "Error Log", "on": [{"field": "method", "equals": "name"}]}]},
                user=OWNER,
            )

    def test_joins_export_and_background_job(self):
        arguments = self.join_args(
            "export",
            file_name="contact_phones",
            fields=["first_name", "phones.phone"],
            sort=[{"column": "phone", "direction": "asc"}],
        )
        result = self.run_tool(arguments)
        self.assertEqual((result["status"], result["total_records"]), ("completed", 5))
        rows = self.read_xlsx(result)
        self.assertEqual(rows[0], ["First Name", frappe.get_meta("Contact Phone").get_label("phone")])
        self.assertEqual([row[1] for row in rows[1:]], ["111", "112", "113", "221", "222"])
        config = {"erp_intelligence_records_export_sync_rows": 1}
        with mock.patch("frappe.enqueue") as enqueue:
            queued = self.run_tool(arguments, config=config)
        self.assertEqual(queued["status"], "queued")
        frappe.set_user("Administrator")
        with mock.patch.dict(frappe.conf, {**ENABLED, **config}), mock.patch.object(frappe.db, "commit"):
            svc.run_export_job(export_id=queued["job_id"], request=enqueue.call_args.kwargs["request"])
        status = self.run_tool({"mode": "status", "job_id": queued["job_id"]})
        self.assertEqual((status["status"], status["total_records"]), ("completed", 5))
        self._paths.append(frappe.get_doc("File", status["file_id"]).get_full_path())

    def test_permission_conditions_keep_literal_percent_signs(self):
        from erp_intelligence.services import record_query_service as rqs

        with mock.patch.object(
            rqs.DatabaseQuery, "build_match_conditions", return_value="`tabToDo`.`owner` like '%x%'"
        ):
            self.assertEqual(rqs._permission_sql("ToDo"), "(`tabToDo`.`owner` like '%%x%%')")

    def test_invalid_joins_are_rejected(self):
        base = self.join_args("count")
        cases = [
            ({**base, "joins": [{"alias": "Bad"}]}, "alias must be"),
            ({**base, "joins": [{"alias": "base", "child_table": "phone_nos"}]}, "alias must be"),
            ({**base, "joins": [{"alias": "x", "child_table": "phone_nos", "link_field": "user"}]}, "exactly one of"),
            ({**base, "joins": [{"alias": "x", "from": "nope", "child_table": "phone_nos"}]}, "Unknown source"),
            ({**base, "joins": [{"alias": "x", "doctype": "Contact", "on": [{"field": "name", "equals": "name"}]}]}, "joined once"),
            ({**base, "joins": [{"alias": "x", "link_field": "first_name"}]}, "must be a Link field"),
            ({**base, "joins": [{"alias": "x", "doctype": "ToDo", "on": [{"field": "date", "equals": "first_name"}]}]}, "same kind"),
            ({**base, "joins": [{"alias": "x", "doctype": "Contact Phone", "on": [{"field": "phone", "equals": "phone"}]}]}, "is a child table"),
            ({**base, "joins": [base["joins"][0], {"alias": "y", "from": "phones", "child_table": "x"}]}, "not to another child table"),
            ({**base, "child_table": "phone_nos"}, "not used with joins"),
            ({**base, "fields": ["first_name"], "group_by": ["first_name"]}, "leave out fields"),
            ({**base, "fields": ["phones.nope"]}, "has no field"),
            ({**base, "group_by": [{"field": "first_name", "period": "month"}]}, "needs a Date"),
            ({**base, "fields": ["first_name"], "having": [{"column": "first_name", "operator": "=", "value": "a"}]}, "having needs"),
            ({**base, "fields": ["first_name", "phones.first_name"]}, "has no field"),
        ]
        for arguments, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(RecordExportError, message):
                self.run_tool(arguments)

    # -------------------------------------------------------------- validation

    def test_invalid_requests_are_rejected(self):
        cases = [
            ({**self.todo_args("count"), "extra": 1}, frappe.ValidationError, "Unsupported arguments: extra"),
            ({"doctype": "ToDo"}, frappe.ValidationError, "Missing required argument: mode"),
            ({"mode": "count", "doctype": "Contact Phone"}, RecordExportError, "is a child table"),
            ({**self.todo_args("count"), "child_table": "nope"}, RecordExportError, "not a child table"),
            ({**self.todo_args("sample"), "fields": ["no_such_field"]}, frappe.ValidationError, "no_such_field"),
            ({**self.phone_args("count"), "row_conditions": [
                {"field": "phone", "operator": ">", "compare_to": "is_primary_phone"}]}, RecordExportError, "same kind"),
            ({**self.phone_args("count"), "computed_columns": [
                {"name": "x", "operation": "subtract", "fields": ["phone", "is_primary_phone"]}]}, RecordExportError, "number fields"),
            ({**self.todo_args("export"), "file_name": "a", "sort": [{"column": "missing", "direction": "asc"}]},
             RecordExportError, "not an output column"),
            ({**self.todo_args("export"), "file_name": "a", "file_format": "pdf"}, RecordExportError, "file_format"),
            ({**self.todo_args("export")}, RecordExportError, "file_name"),
            ({**self.phone_args("sample"), "child_fields": None}, RecordExportError, "child_fields is required"),
            ({"mode": "status", "job_id": "../x"}, RecordExportError, "job_id"),
        ]
        for arguments, error, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(error, message):
                self.run_tool(arguments)

    def test_disabled_unless_the_site_enables_it(self):
        frappe.set_user(OWNER)
        for config in ({}, {"assistant_tools": {TOOL_NAME: {"enabled": "true"}}}):
            with self.subTest(config=config), mock.patch.dict(frappe.conf, {"assistant_tools": {}, **config}):
                with self.assertRaisesRegex(frappe.PermissionError, "not enabled"):
                    ExportRecords().execute(self.todo_args("count"))

    def test_guest_and_other_user_assertions_are_refused(self):
        with self.assertRaises(frappe.PermissionError):
            self.run_tool(self.todo_args("count", user=OTHER), user=OWNER)
        with self.assertRaises(frappe.PermissionError):
            self.run_tool(self.todo_args("count"), user="Guest")

    def test_scan_limits_come_from_site_configuration(self):
        config = {"erp_intelligence_records_export_max_parent_scan": 2}
        # A plain document count is one COUNT query and reads no documents.
        self.assertEqual(self.run_tool(self.todo_args("count"), config=config)["document_count"], 4)
        # A row condition needs the documents, so the scan limit applies.
        same_date = [{"field": "date", "operator": "=", "compare_to": "date"}]
        with self.assertRaisesRegex(RecordExportError, "More than 2 documents"):
            self.run_tool(self.todo_args("count", row_conditions=same_date), config=config)
        with self.assertRaisesRegex(RecordExportError, "More than 3 rows"):
            self.run_tool(self.phone_args("count"), config={"erp_intelligence_records_export_max_row_scan": 3})

    # ----------------------------------------------------------------- cleanup

    def test_cleanup_deletes_only_old_files_in_the_export_folder(self):
        old = self.run_tool(self.todo_args("export", file_name="old"), user=OWNER)["file_id"]
        new = self.run_tool(self.todo_args("export", file_name="new"), user=OWNER)["file_id"]
        frappe.set_user("Administrator")
        outside = frappe.get_doc(
            {"doctype": "File", "file_name": "outside.txt", "is_private": 1, "content": b"x"}
        ).insert()
        self._paths.append(outside.get_full_path())
        long_ago = datetime.datetime.now() - datetime.timedelta(days=30)
        for name in (old, outside.name):
            frappe.db.set_value("File", name, "creation", long_ago, update_modified=False)
        self.assertEqual(svc.delete_expired_exports(), 1)
        self.assertFalse(frappe.db.exists("File", old))
        self.assertTrue(frappe.db.exists("File", new))
        self.assertTrue(frappe.db.exists("File", outside.name))

    # ------------------------------------------------------------ registration

    def test_registered_with_fac_and_scheduler(self):
        path = f"{ExportRecords.__module__}.{ExportRecords.__name__}"
        self.assertIn(path, frappe.get_hooks("assistant_tools"))
        self.assertIn(
            "erp_intelligence.services.record_export_service.delete_expired_exports",
            frappe.get_hooks("scheduler_events")["daily"],
        )
        self.assertEqual(fac_config.RECORDS_EXPORT_TOOL_NAME, TOOL_NAME)
        self.assertEqual(fac_config.RECORDS_EXPORT_TOOL_MODULE_PATH, path)
        schema = ExportRecords().to_mcp_format()
        self.assertEqual(schema["name"], TOOL_NAME)
        self.assertEqual(schema["inputSchema"]["properties"]["mode"]["enum"], list(svc.MODES))

    def test_migrate_hook_creates_a_disabled_write_row(self):
        if frappe.db.exists(fac_config.FAC_DOCTYPE, TOOL_NAME):
            frappe.delete_doc(fac_config.FAC_DOCTYPE, TOOL_NAME, ignore_permissions=True, force=True)
        self.assertEqual(fac_config.ensure_disabled_records_export_tool_configuration(), fac_config.CREATED)
        row = frappe.get_doc(fac_config.FAC_DOCTYPE, TOOL_NAME)
        self.assertEqual((row.enabled, row.tool_category, row.source_app), (0, "write", "erp_intelligence"))
        self.assertEqual(fac_config.ensure_disabled_records_export_tool_configuration(), fac_config.EXISTS)
