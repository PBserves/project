import csv
import io
import unittest
from uuid import uuid4

from fastapi import FastAPI
from pydantic import ValidationError

from src.customers import render_template, router, template_variables
from src.customers.csv_io import EXPORT_COLUMNS, error_report, parse_csv, write_csv
from src.customers.models import CustomerCreate, CustomerFilter, SegmentRules
from src.customers.query import (
    Bindings,
    customer_order,
    customer_predicate,
    rules_predicate,
)
from src.errors import AppError


class CustomerServicesTests(unittest.TestCase):
    def test_contacts_and_tags_are_normalized_for_deduplication(self):
        customer = CustomerCreate(
            email=" Customer@Example.Test ",
            phone=" +12025550143 ",
            tags=[" VIP ", "Coupon", "vip"],
            consents={"email": True},
        )
        self.assertEqual(customer.email, "customer@example.test")
        self.assertEqual(customer.phone, "+12025550143")
        self.assertEqual(customer.tags, ["coupon", "vip"])
        self.assertEqual(customer.consents, {"email": True})

    def test_segment_values_are_bound_and_support_nested_rules(self):
        user_string = "a') OR true --"
        rules = SegmentRules.model_validate(
            {
                "logic": "all",
                "rules": [
                    {"field": "email", "op": "contains", "value": user_string},
                    {
                        "logic": "not",
                        "rules": [{"field": "consent.sms", "op": "eq", "value": True}],
                    },
                    {"field": "custom.loyalty", "op": "eq", "value": None},
                ],
            }
        )
        parameters = Bindings(offset=3)
        sql = rules_predicate(rules, parameters)
        self.assertNotIn(user_string, sql)
        self.assertIn("$4::text", sql)
        self.assertIn("NOT", sql)
        self.assertEqual(
            parameters.values, [user_string, "sms", True, "loyalty", [None]]
        )
        with self.assertRaises(ValidationError):
            SegmentRules.model_validate(
                {"rules": [{"field": "email) OR true", "op": "eq", "value": "a"}]}
            )

    def test_customer_query_uses_literal_search_and_stable_order(self):
        query = CustomerFilter(
            search="%_literal",
            consent_channel="sms",
            consent_granted=False,
            sort_by="last_name",
        )
        params = Bindings()
        self.assertIn("strpos", customer_predicate(query, params))
        self.assertEqual(params.values, ["%_literal", "sms", False])
        self.assertEqual(
            customer_order(query), "lower(c.last_name) DESC NULLS LAST, c.id DESC"
        )

    def test_template_accepts_only_customer_variables_and_renders_once(self):
        subject = "Hello {{ first_name }}"
        body = "{{custom.plan}}/{{customer_id}}/{{phone}}"
        self.assertEqual(
            template_variables(subject, body),
            ["custom.plan", "customer_id", "first_name", "phone"],
        )
        customer_id = uuid4()
        self.assertEqual(
            render_template(
                subject,
                body,
                {
                    "id": customer_id,
                    "first_name": "{{phone}}",
                    "custom_attributes": {"plan": "gold"},
                },
            ),
            ("Hello {{phone}}", f"gold/{customer_id}/"),
        )
        for expression in (
            "{{first_name | upper}}",
            "{{__class__}}",
            "{{{email}}}",
            "{{email",
        ):
            with self.subTest(expression=expression), self.assertRaises(AppError):
                template_variables(None, expression)

    def test_import_validates_rows_and_reports_duplicates_by_normalized_contact(self):
        candidates, issues = parse_csv(
            b"email,phone,tags,consent_email\n"
            b"ada@example.test,+12025550143,VIP|VIP,true\n"
            b"ADA@example.test,+12025550144,green,true\n"
            b"bad@example.test,123,green,false\n"
            b"valid@example.test,+12025550145,green,false\n"
        )
        self.assertEqual(
            [row.customer.tags for row in candidates], [["vip"], ["green"]]
        )
        self.assertEqual(
            [row.consents for row in candidates], [{"email": True}, {"email": False}]
        )
        self.assertEqual(
            [(issue.line, issue.code) for issue in issues],
            [(3, "duplicate_file"), (4, "validation")],
        )
        report = list(csv.DictReader(io.StringIO(error_report(issues).decode("utf-8"))))
        self.assertEqual(
            report[0],
            {
                "row": "3",
                "code": "duplicate_file",
                "message": "Repeated email in this file",
            },
        )

    def test_export_escapes_spreadsheet_formulas_and_reimports_safe_roundtrip(self):
        customer_id = uuid4()
        data = write_csv(
            [
                EXPORT_COLUMNS,
                (
                    customer_id,
                    "ada@example.test",
                    "+12025550143",
                    "=1+1",
                    "Lovelace",
                    "[]",
                    "{}",
                    "",
                    "",
                    "",
                    "",
                    "",
                ),
            ]
        )
        self.assertIn(b"'+12025550143,'=1+1", data)
        candidates, issues = parse_csv(data)
        self.assertEqual(issues, [])
        self.assertEqual(candidates[0].customer.first_name, "=1+1")
        self.assertEqual(candidates[0].customer.phone, "+12025550143")

    def test_openapi_registers_static_export_and_nested_operations(self):
        app = FastAPI()
        app.include_router(router)
        paths = app.openapi()["paths"]
        self.assertIn("get", paths["/customers/export"])
        self.assertIn("put", paths["/customers/{customer_id}/consents/{channel}"])
        self.assertIn("get", paths["/segments/{segment_id}/members"])
        self.assertIn("post", paths["/templates/{template_id}/versions"])
        self.assertIn("get", paths["/imports/customers/{import_id}/errors"])
