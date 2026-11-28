import uuid
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from . import views


class ArtisanPayoutHistoryTests(TestCase):
    def sign_in(self, role="artisan"):
        session = self.client.session
        session.update({"api_access": "synthetic-test-session", "api_role": role, "api_user": {"id": 11, "role": role}})
        session.save()

    def data(self, *, state="ACCUMULATING"):
        paid = state == "PAID"
        has_batch = state != "ACCUMULATING"
        ref = "PAYOUT-BATCH-PREVIEW"
        return {
            "currency": "NGN", "minimum_payout_kobo": 10000, "month_label": "November 2026",
            "lifetime": {"amount_kobo": 14000 if paid else 0, "payout_count": 1 if paid else 0},
            "this_month": {"amount_kobo": 14000 if paid else 0, "payout_count": 1 if paid else 0},
            "balances": {"lifetime_earned_kobo": 14000 if has_batch else 9000, "outstanding_kobo": 0 if paid else (14000 if has_batch else 9000),
                         "awaiting_batch_kobo": 0 if has_batch else 9000, "submitted_kobo": 14000 if state == "SUBMITTED" else 0,
                         "processing_kobo": 14000 if state == "PROCESSING" else 0, "paid_kobo": 14000 if paid else 0,
                         "unknown_kobo": 14000 if state == "UNKNOWN" else 0, "failed_kobo": 14000 if state == "FAILED" else 0},
            "earnings": [
                {"payment_id": str(uuid.uuid4()), "payment_reference": f"PAY-{i}", "booking_id": str(uuid.uuid4()), "amount_kobo": n,
                 "additional_order_id": str(uuid.uuid4()) if i == 2 else None, "status": state,
                 "batch_reference": ref if has_batch else None, "earned_at": "2026-11-08T00:00:00Z"}
                for i, n in ([(1, 9000), (2, 5000)] if has_batch else [(1, 9000)])
            ],
            "payouts": [{"reference": ref, "status": "SUCCESSFUL" if paid else state, "amount_kobo": 14000,
                         "created_at": "2026-11-08T00:00:00Z", "legacy": False}] if has_batch else [],
            "next_earnings_offset": 20 if has_batch else None, "next_payouts_offset": None,
        }

    def test_subthreshold_earning_not_displayed_as_a_transfer(self):
        self.sign_in()
        with patch.object(views.APIClient, "get", return_value=(200, self.data(), {})):
            response = self.client.get(reverse("payout-history"))
        self.assertContains(response, "₦90.00")
        self.assertContains(response, "₦100.00")
        self.assertContains(response, "Accumulating")
        self.assertContains(response, "No payout transfers on this page.")
        self.assertIn("no-store", response["Cache-Control"])

    def test_two_earnings_and_one_processing_transfer(self):
        self.sign_in()
        with patch.object(views.APIClient, "get", return_value=(200, self.data(state="PROCESSING"), {})) as get:
            response = self.client.get(reverse("payout-history") + "?payouts_offset=3")
        get.assert_any_call("/payments/artisan/earnings/summary/", params={"limit": 20, "earnings_offset": 0, "payouts_offset": 3})
        self.assertContains(response, "₦90.00", count=1)
        self.assertContains(response, "₦50.00", count=1)
        self.assertContains(response, "Combined payout batch", count=1)
        self.assertContains(response, "Batch: PAYOUT-BATCH-PREVIEW", count=2)
        self.assertContains(response, "Add-on")
        self.assertContains(response, "Older earnings")
        self.assertContains(response, "Newer transfers")
        self.assertNotContains(response, '>Paid</span>')

    def test_dashboard_paid_count_is_one_bank_transfer(self):
        self.sign_in()
        payload = self.data(state="PAID")

        def get(endpoint, params=None):
            if endpoint == "/payments/artisan/earnings/summary/":
                return 200, payload, {}
            return 200, {"results": []}, {}
        with patch.object(views.APIClient, "get", side_effect=get):
            response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "1 completed payout")
        self.assertContains(response, "Successfully paid")
        self.assertContains(response, "Combined payout batch", count=1)
        self.assertContains(response, ">Paid</span>", count=3)
        self.assertIn("no-store", response["Cache-Control"])

    def test_unknown_and_failed_labels_do_not_say_paid(self):
        self.sign_in()
        for state, label in (("UNKNOWN", "Checking transfer outcome"), ("FAILED", "Failed · requires review")):
            with self.subTest(state=state), patch.object(views.APIClient, "get", return_value=(200, self.data(state=state), {})):
                response = self.client.get(reverse("payout-history"))
                self.assertContains(response, label)
                self.assertNotContains(response, '>Paid</span>')

    def test_failed_or_older_api_never_estimates_payout_balances(self):
        self.sign_in()
        payload = {"this_month": {"amount_kobo": 0}, "lifetime": {"amount_kobo": 500}}
        with patch.object(views.APIClient, "get", return_value=(200, payload, {})):
            response = self.client.get(reverse("payout-history"))
        self.assertContains(response, "No amounts are estimated.")
        self.assertNotContains(response, "Eligible, awaiting a batch")

    def test_payout_history_requires_artisan_session(self):
        self.assertEqual(self.client.get(reverse("payout-history")).status_code, 302)
        self.sign_in("customer")
        with patch.object(views.APIClient, "get") as get:
            self.assertEqual(self.client.get(reverse("payout-history")).status_code, 403)
        get.assert_not_called()

    def test_webhook_proxy_preserves_signed_form_and_does_not_follow_redirects(self):
        payload = b"event=transfer.completed&data%5Bid%5D=500&data%5Bstatus%5D=SUCCESSFUL"
        with patch("requests.post") as post:
            post.return_value.status_code = 200
            response = self.client.post(reverse("payment-webhook-proxy"), payload,
                                        content_type="application/x-www-form-urlencoded", HTTP_VERIF_HASH="signed-synthetic")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(post.call_args.kwargs["data"], payload)
        self.assertEqual(post.call_args.kwargs["headers"]["Content-Type"], "application/x-www-form-urlencoded")
        self.assertEqual(post.call_args.kwargs["headers"]["verif-hash"], "signed-synthetic")
        self.assertFalse(post.call_args.kwargs["allow_redirects"])
