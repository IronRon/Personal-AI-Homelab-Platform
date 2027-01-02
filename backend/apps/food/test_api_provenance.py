from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import include, path, reverse

from apps.core.models import APIIdempotencyRecord
from apps.food.models import ConsumptionEntry
from apps.food.services.consumption import create_quick_add_entry, update_quick_add_entry


urlpatterns = [
    path("food/", include("apps.food.urls")),
    path("api/v1/food/", include("apps.food.api.urls")),
]


def custom_entry():
    entry = create_quick_add_entry(
        source_name="Lunch", consumed_at=datetime(2026, 2, 1, 10, tzinfo=timezone.utc),
        quantity=Decimal("100.000"), unit="g", calories=Decimal("200.00"),
        protein=Decimal("10.00"), carbohydrates=None, fat=None,
        estimated_cost=Decimal("2.50"), currency="EUR",
    )
    ConsumptionEntry.objects.filter(pk=entry.pk).update(
        nutrition_source="Nutrition label", cost_source="Shop receipt",
    )
    entry.refresh_from_db()
    return entry


def update(entry, **changes):
    fields = ("source_name", "consumed_at", "meal_category", "quantity", "unit", "calories",
              "protein", "carbohydrates", "fat", "estimated_cost", "currency")
    values = {field: getattr(entry, field) for field in fields}
    values.update(changes)
    return update_quick_add_entry(entry, **values)


@override_settings(ROOT_URLCONF=__name__, HOMELAB_OWNER_USERNAME="provenance-owner")
class QuickAddProvenanceServiceTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(username="provenance-owner", password="test")
        self.client.force_login(self.owner)
        self.entry = custom_entry()

    def test_name_and_quantity_only_preserve_sources_and_values(self):
        result = update(self.entry, source_name="Dinner", quantity=Decimal("125.000"))
        self.assertEqual(result.nutrition_source, "Nutrition label")
        self.assertEqual(result.cost_source, "Shop receipt")
        self.assertEqual(result.calories, Decimal("200.00"))
        self.assertEqual(result.estimated_cost, Decimal("2.50"))
        self.assertEqual(result.unit, "g")

    def test_equal_decimal_values_in_different_forms_do_not_relabel(self):
        result = update(self.entry, calories="200.00", protein="10.0", estimated_cost="2.5")
        self.assertEqual(result.nutrition_source, "Nutrition label")
        self.assertEqual(result.cost_source, "Shop receipt")

    def test_nutrition_changes_do_not_relabel_cost(self):
        result = update(self.entry, calories=Decimal("250.00"), protein=None)
        self.assertEqual(result.nutrition_source, "manual estimate")
        self.assertEqual(result.cost_source, "Shop receipt")
        self.assertIsNone(result.protein)
        self.assertEqual(result.estimated_cost, Decimal("2.50"))
        result = update(result, calories=None, protein=None, carbohydrates=None, fat=None)
        self.assertEqual(result.nutrition_source, "")
        self.assertEqual(result.cost_source, "Shop receipt")
        self.assertIsNone(result.calories)
        result = update(result, calories=Decimal("0"))
        self.assertEqual(result.nutrition_source, "manual estimate")
        self.assertEqual(result.calories, Decimal("0"))

    def test_cost_amount_currency_and_clearing_do_not_relabel_nutrition(self):
        result = update(self.entry, estimated_cost=Decimal("4.00"))
        self.assertEqual(result.nutrition_source, "Nutrition label")
        self.assertEqual(result.cost_source, "manual estimate")
        ConsumptionEntry.objects.filter(pk=result.pk).update(cost_source="New receipt")
        result.refresh_from_db()
        result = update(result, currency="USD")
        self.assertEqual(result.cost_source, "manual estimate")
        self.assertEqual(result.nutrition_source, "Nutrition label")
        result = update(result, estimated_cost=None, currency="")
        self.assertIsNone(result.estimated_cost)
        self.assertEqual(result.currency, "")
        self.assertEqual(result.cost_source, "")
        self.assertEqual(result.nutrition_source, "Nutrition label")
        result = update(result, estimated_cost=Decimal("0"), currency="EUR")
        self.assertEqual(result.cost_source, "manual estimate")
        self.assertEqual(result.estimated_cost, Decimal("0"))

    def test_desktop_form_uses_same_category_provenance_rules(self):
        url = reverse("consumption_edit", kwargs={"pk": self.entry.pk})
        data = {
            "source_name": "Dinner", "consumed_at": "2026-02-01T10:00", "meal_category": "",
            "quantity": "100", "unit": "g", "calories": "200", "protein": "10",
            "carbohydrates": "", "fat": "", "estimated_cost": "2.50", "currency": "EUR",
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.nutrition_source, "Nutrition label")
        self.assertEqual(self.entry.cost_source, "Shop receipt")
        response = self.client.post(url, {**data, "calories": "250"})
        self.assertEqual(response.status_code, 302)
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.nutrition_source, "manual estimate")
        self.assertEqual(self.entry.cost_source, "Shop receipt")
        ConsumptionEntry.objects.filter(pk=self.entry.pk).update(
            nutrition_source="Second label", cost_source="Second receipt",
        )
        response = self.client.post(url, {**data, "calories": "250", "estimated_cost": "3.50"})
        self.assertEqual(response.status_code, 302)
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.nutrition_source, "Second label")
        self.assertEqual(self.entry.cost_source, "manual estimate")


@override_settings(ROOT_URLCONF=__name__, HOMELAB_OWNER_USERNAME="provenance-owner")
class QuickAddProvenanceAPITests(TransactionTestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(username="provenance-owner", password="test")
        self.client.force_login(self.owner)
        self.entry = custom_entry()
        self.url = f"/api/v1/food/consumption/{self.entry.pk}/"

    def token(self):
        response = self.client.get(self.url + "?edit_state=1")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["data"]["edit_token"]

    def patch_entry(self, changes, token, key):
        return self.client.patch(self.url, {**changes, "expected_version": token},
                                 content_type="application/json", HTTP_IDEMPOTENCY_KEY=key)

    def test_partial_edits_clear_values_replay_and_stale_tokens(self):
        token = self.token()
        name = self.patch_entry({"source_name": "Dinner"}, token, "provenance-name")
        self.assertEqual(name.status_code, 200, name.content)
        self.assertEqual(name.json()["data"]["nutrition_source"], "Nutrition label")
        self.assertEqual(name.json()["data"]["cost_source"], "Shop receipt")
        token = name.json()["data"]["edit_token"]
        nutrition = self.patch_entry({"calories": "250.00"}, token, "provenance-nutrition")
        self.assertEqual(nutrition.status_code, 200, nutrition.content)
        self.assertEqual(nutrition.json()["data"]["nutrition_source"], "manual estimate")
        self.assertEqual(nutrition.json()["data"]["cost_source"], "Shop receipt")
        self.assertEqual(self.patch_entry({"calories": "250.00"}, token, "provenance-nutrition").content,
                         nutrition.content)
        stale = self.patch_entry({"estimated_cost": "3.00"}, token, "provenance-stale")
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["error"]["code"], "stale_version")
        token = nutrition.json()["data"]["edit_token"]
        cleared_cost = self.patch_entry({"estimated_cost": None}, token, "provenance-clear-cost")
        self.assertEqual(cleared_cost.status_code, 200, cleared_cost.content)
        self.assertIsNone(cleared_cost.json()["data"]["estimated_cost"])
        self.assertEqual(cleared_cost.json()["data"]["currency"], "")
        self.assertEqual(cleared_cost.json()["data"]["cost_source"], "")
        self.assertEqual(cleared_cost.json()["data"]["nutrition_source"], "manual estimate")
        token = cleared_cost.json()["data"]["edit_token"]
        cleared_nutrition = self.patch_entry(
            {"calories": None, "protein": None}, token, "provenance-clear-nutrition")
        self.assertEqual(cleared_nutrition.status_code, 200, cleared_nutrition.content)
        self.assertIsNone(cleared_nutrition.json()["data"]["calories"])
        self.assertEqual(cleared_nutrition.json()["data"]["nutrition_source"], "")

    def test_cost_only_and_metadata_keep_custom_nutrition_source(self):
        token = self.token()
        metadata = self.patch_entry({"meal_category": "snack"}, token, "provenance-meta")
        self.assertEqual(metadata.status_code, 200, metadata.content)
        self.assertEqual(metadata.json()["data"]["nutrition_source"], "Nutrition label")
        self.assertEqual(metadata.json()["data"]["cost_source"], "Shop receipt")
        changed = self.patch_entry({"estimated_cost": "3.00"}, metadata.json()["data"]["edit_token"],
                                   "provenance-cost")
        self.assertEqual(changed.status_code, 200, changed.content)
        self.assertEqual(changed.json()["data"]["nutrition_source"], "Nutrition label")
        self.assertEqual(changed.json()["data"]["cost_source"], "manual estimate")

    def test_failed_service_save_rolls_back_snapshots_sources_and_key(self):
        token = self.token()
        before_records = APIIdempotencyRecord.objects.count()
        original_save = ConsumptionEntry.save

        def save_then_fail(instance, *args, **kwargs):
            original_save(instance, *args, **kwargs)
            raise DjangoValidationError("Synthetic failure after save.")

        with patch.object(ConsumptionEntry, "save", save_then_fail):
            failed = self.patch_entry({"calories": "250"}, token, "provenance-rollback")
        self.assertEqual(failed.status_code, 400, failed.content)
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.calories, Decimal("200.00"))
        self.assertEqual(self.entry.nutrition_source, "Nutrition label")
        self.assertEqual(self.entry.cost_source, "Shop receipt")
        self.assertEqual(APIIdempotencyRecord.objects.count(), before_records)
        retried = self.patch_entry({"calories": "250"}, token, "provenance-rollback")
        self.assertEqual(retried.status_code, 200, retried.content)
        self.assertEqual(retried.json()["data"]["nutrition_source"], "manual estimate")
        self.assertEqual(retried.json()["data"]["cost_source"], "Shop receipt")
