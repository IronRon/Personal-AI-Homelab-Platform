from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from threading import Event, Thread
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import close_old_connections
from django.middleware.csrf import get_token
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import include, path
from rest_framework.decorators import api_view
from rest_framework.response import Response

from apps.core.models import APIIdempotencyRecord
from apps.food.api.views import canonical_value
from apps.food.models import (
    BatchIngredient, ConsumptionEntry, FoodItem, FoodPurchase, MealPrepBatch,
    PriceObservation, Recipe, RecipeIngredient,
)


@api_view(["GET"])
def csrf_token(request):
    return Response({"token": get_token(request._request)})


urlpatterns = [
    path("api/v1/food/", include("apps.food.api.urls")),
    path("api/v1/csrf/", csrf_token),
]


@override_settings(ROOT_URLCONF=__name__, HOMELAB_OWNER_USERNAME="food-owner")
class FoodAPITests(TestCase):
    def setUp(self):
        users = get_user_model()
        self.owner = users.objects.create_user(username="food-owner", password="test")
        self.other = users.objects.create_user(username="other", password="test")
        self.client.force_login(self.owner)
        self.base = "/api/v1/food/"
        self.item_data = {"name": "Oats", "item_type": "ingredient", "nutrition_basis_unit": "g",
                          "calories_per_100": "200.00"}

    def post(self, path, data, key=None):
        return self.client.post(self.base + path, data, content_type="application/json",
                                HTTP_IDEMPOTENCY_KEY=key or uuid4().hex)

    def patch(self, path, data, key=None):
        token = self.client.get(self.base + path + "?edit_state=1").json()["data"]["edit_token"]
        return self.client.patch(self.base + path, {**data, "expected_version": token},
                                 content_type="application/json",
                                 HTTP_IDEMPOTENCY_KEY=key or uuid4().hex)

    def make_item(self):
        response = self.post("items/", self.item_data)
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()["data"]

    def test_owner_anonymous_and_csrf(self):
        item = self.make_item()
        anonymous = Client().get(self.base + "items/")
        self.assertIn(anonymous.status_code, (401, 403))
        self.assertNotContains(anonymous, item["name"], status_code=anonymous.status_code)
        other = Client()
        other.force_login(self.other)
        denied = other.get(self.base + "items/")
        self.assertEqual(denied.status_code, 403)
        self.assertNotContains(denied, item["name"], status_code=403)
        denied = other.post(self.base + "items/", self.item_data, content_type="application/json")
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(FoodItem.objects.count(), 1)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        denied = client.post(self.base + "items/", self.item_data, content_type="application/json")
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["error"]["code"], "permission_denied")
        token = client.get("/api/v1/csrf/").json()["token"]
        allowed = client.post(self.base + "items/", self.item_data, content_type="application/json",
                              HTTP_X_CSRFTOKEN=token, HTTP_IDEMPOTENCY_KEY="csrf-create")
        self.assertEqual(allowed.status_code, 201)

    def test_consumption_snapshot_unknowns_validation_and_summary(self):
        food = self.make_item()
        body = {"food_item": food["id"], "quantity": "50", "unit": "g",
                "consumed_at": "2026-02-01T12:00"}
        response = self.post("consumption/", body)
        self.assertEqual(response.status_code, 201, response.content)
        entry = response.json()["data"]
        self.assertEqual(entry["calories"], "100.00")
        self.assertIsNone(entry["protein"])
        self.assertIsNone(entry["estimated_cost"])
        FoodItem.objects.filter(pk=food["id"]).update(calories_per_100=500)
        self.assertEqual(self.client.get(self.base + f'consumption/{entry["id"]}/').json()["data"]["calories"], "100.00")
        summary = self.client.get(self.base + "summary/?date=2026-02-01").json()["data"]
        self.assertFalse(summary["protein_complete"])
        self.assertFalse(summary["cost_complete"])
        self.assertEqual(summary["purchases_by_currency"], {})
        self.assertEqual(self.post("consumption/", {**body, "unit": "ml"}).status_code, 400)
        self.assertEqual(self.post("consumption/", {**body, "food_item": 999999}).status_code, 400)
        self.assertEqual(self.post("consumption/", {**body, "unexpected": True}).status_code, 400)
        self.assertEqual(ConsumptionEntry.objects.count(), 1)

    def test_prices_calculation_purchase_and_history(self):
        food = self.make_item()
        url = f'items/{food["id"]}/'
        price = {"package_quantity": "1000", "package_unit": "g", "paid_price": "4.00",
                 "currency": "EUR", "observed_at": "2026-02-01T10:00"}
        self.assertEqual(self.post(url + "prices/", price).status_code, 201)
        result = self.post(url + "calculate/", {"quantity": "50", "unit": "g"})
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json()["data"]["estimated_cost"], "0.20")
        purchase = self.post("purchases/", {"description": "Oats", "food_item": food["id"],
                             "purchased_at": "2026-02-01T10:00", "amount_paid": "4.00", "currency": "EUR"})
        self.assertEqual(purchase.status_code, 201, purchase.content)
        summary = self.client.get(self.base + "summary/?date=2026-02-01").json()["data"]
        self.assertEqual(summary["purchases_by_currency"], {"EUR": "4.00"})
        self.assertEqual(FoodPurchase.objects.count(), 1)
        events = self.client.get(self.base + "cost-history/?date=2026-02-01").json()["data"]
        self.assertEqual(events[0]["event_type"], "PURCHASE")
        self.assertEqual(events[0]["amount"], "4.00")

    def test_batch_atomic_validation_and_historical_snapshots(self):
        food = self.make_item()
        body = {"name": "Porridge", "cooked_at": "2026-02-01T10:00", "yield_quantity": "200",
                "yield_unit": "g", "ingredients": [{"food_item": food["id"], "quantity": "100", "unit": "g"}]}
        bad = {**body, "ingredients": body["ingredients"] + [{"food_item": food["id"], "quantity": "2", "unit": "ml"}]}
        self.assertEqual(self.post("batches/", bad).status_code, 400)
        self.assertEqual(MealPrepBatch.objects.count(), 0)
        response = self.post("batches/", body)
        self.assertEqual(response.status_code, 201, response.content)
        batch_id = response.json()["data"]["id"]
        FoodItem.objects.filter(pk=food["id"]).update(calories_per_100=500)
        details = self.client.get(self.base + f"batches/{batch_id}/").json()["data"]
        self.assertEqual(details["totals"]["calories"], "200.00")
        self.assertFalse(details["totals"]["protein_complete"])
        response = self.post(f"batches/{batch_id}/consumption/", {
            "quantity": "100", "unit": "g", "consumed_at": "2026-02-01T11:00"})
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["data"]["calories"], "100.00")
        self.assertIsNone(response.json()["data"]["protein"])
        self.assertEqual(self.post(f"batches/{batch_id}/consumption/", {
            "quantity": "201", "unit": "g", "consumed_at": "2026-02-01T11:00"}).status_code, 400)

    def test_recipes_quick_add_missing_ids_pagination(self):
        food = self.make_item()
        response = self.post("recipes/", {"name": "Breakfast"})
        self.assertEqual(response.status_code, 201, response.content)
        recipe_id = response.json()["data"]["id"]
        response = self.post(f"recipes/{recipe_id}/ingredients/", {
            "food_item": food["id"], "quantity": "20", "unit": "g"})
        self.assertEqual(response.status_code, 201, response.content)
        estimate = self.client.get(self.base + f"recipes/{recipe_id}/").json()["data"]["estimate"]
        self.assertEqual(estimate["calories"], "40.00")
        self.assertFalse(estimate["protein_complete"])
        quick = self.post("consumption/quick-add/", {"source_name": "Lunch", "consumed_at": "2026-02-01T12:00"})
        self.assertEqual(quick.status_code, 201, quick.content)
        self.assertIsNone(quick.json()["data"]["calories"])
        self.assertEqual(self.client.get(self.base + "recipes/99999/").status_code, 404)
        self.assertEqual(self.client.get(self.base + "items/?before=abc").status_code, 400)
        FoodItem.objects.bulk_create([FoodItem(name=f"Food {i}", item_type="ingredient",
                                              nutrition_basis_unit="g") for i in range(52)])
        first = self.client.get(self.base + "items/").json()
        self.assertEqual(len(first["data"]), 50)
        second = self.client.get(self.base + "items/?before=" + first["next"]).json()
        self.assertEqual(len(second["data"]), 3)
        self.assertIsNone(second["next"])
        self.assertFalse({x["id"] for x in first["data"]} & {x["id"] for x in second["data"]})

    def test_batch_service_failure_rolls_back_all_rows(self):
        food = self.make_item()
        ingredient = {"food_item": food["id"], "quantity": "10", "unit": "g"}
        body = {"name": "Batch", "cooked_at": "2026-02-01T10:00", "yield_quantity": "200",
                "yield_unit": "g", "ingredients": [ingredient, ingredient]}
        original_save = BatchIngredient.save
        calls = []

        def fail_second(instance, *args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise DjangoValidationError("Invalid ingredient.")
            return original_save(instance, *args, **kwargs)

        with patch.object(BatchIngredient, "save", fail_second):
            response = self.post("batches/", body)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(MealPrepBatch.objects.count(), 0)
        self.assertEqual(BatchIngredient.objects.count(), 0)

    def test_updates_are_validated_and_parent_scoped(self):
        food = self.make_item()
        url = f'items/{food["id"]}/'
        response = self.patch(url, {"calories_per_100": "250.00"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["data"]["calories_per_100"], "250.00")
        response = self.patch(url, {"calories_per_100": "-1"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(str(FoodItem.objects.get(pk=food["id"]).calories_per_100), "250.00")
        recipe = self.post("recipes/", {"name": "First"}).json()["data"]
        second = self.post("recipes/", {"name": "Second"}).json()["data"]
        ingredient = self.post(f'recipes/{recipe["id"]}/ingredients/', {
            "food_item": food["id"], "quantity": "20", "unit": "g"}).json()["data"]
        path = self.base + f'recipes/{second["id"]}/ingredients/{ingredient["id"]}/'
        self.assertEqual(self.client.get(path).status_code, 404)
        path = f'recipes/{recipe["id"]}/ingredients/{ingredient["id"]}/'
        response = self.patch(path, {"quantity": "30"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["data"]["quantity"], "30.000")

    def test_repeated_posts_replay_and_new_keys_create_distinct_entries(self):
        food = self.make_item()
        body = {"food_item": food["id"], "quantity": "10", "unit": "g",
                "consumed_at": "2026-02-01T12:00"}
        first = self.post("consumption/", body, key="entry-retry")
        second = self.post("consumption/", body, key="entry-retry")
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(first.content, second.content)
        self.assertEqual(ConsumptionEntry.objects.count(), 1)
        third = self.post("consumption/", body, key="another-entry")
        self.assertEqual(third.status_code, 201)
        self.assertNotEqual(first.json()["data"]["id"], third.json()["data"]["id"])

    def test_price_selection_currency_and_price_updates(self):
        food = self.make_item()
        item_path = f'items/{food["id"]}/'
        data = {"package_quantity": "100", "package_unit": "g", "paid_price": "1",
                "currency": "EUR", "observed_at": "2026-02-01T10:00"}
        first = self.post(item_path + "prices/", data)
        self.assertEqual(first.status_code, 201, first.content)
        second = self.post(item_path + "prices/", {**data, "currency": "USD"})
        self.assertEqual(second.status_code, 201, second.content)
        calculation = {"quantity": "10", "unit": "g"}
        self.assertEqual(self.post(item_path + "calculate/", calculation).status_code, 400)
        price_id = first.json()["data"]["id"]
        response = self.patch(item_path + f"prices/{price_id}/", {"paid_price": "2.00"})
        self.assertEqual(response.status_code, 200, response.content)
        result = self.post(item_path + "calculate/", {**calculation, "price_observation": price_id})
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json()["data"]["estimated_cost"], "0.20")
        mixed = {"name": "Mixed", "cooked_at": "2026-02-01T10:00", "yield_quantity": "200",
                 "yield_unit": "g", "ingredients": [
                     {"food_item": food["id"], "quantity": "10", "unit": "g", "price_observation": price_id},
                     {"food_item": food["id"], "quantity": "10", "unit": "g",
                      "price_observation": second.json()["data"]["id"]}]}
        self.assertEqual(self.post("batches/", mixed).status_code, 400)
        self.assertEqual(MealPrepBatch.objects.count(), 0)
        self.assertEqual(self.client.get(self.base + "summary/?date=2026-W01-1").status_code, 400)

    def test_price_edit_state_full_precision_roundtrip_and_retry(self):
        food = self.make_item()
        observed_at = datetime(2026, 2, 1, 13, 15, 12, 123456,
                               tzinfo=timezone(timedelta(hours=5, minutes=30)))
        price = PriceObservation.objects.create(
            food_item_id=food["id"], package_quantity=Decimal("100.000"), package_unit="g",
            paid_price=Decimal("1.00"), currency="EUR", observed_at=observed_at, source="Shop")
        url = self.base + f'items/{food["id"]}/prices/{price.pk}/'
        state = self.client.get(url + "?edit_state=1").json()["data"]
        self.assertEqual(state["observed_at"], "2026-02-01T07:45:12.123456+00:00")
        body = {key: value for key, value in state.items()
                if key not in ("id", "food_item_id", "edit_token")}
        body.update({"paid_price": "2.00", "expected_version": state["edit_token"]})
        first = self.client.patch(url, body, content_type="application/json",
                                  HTTP_IDEMPOTENCY_KEY="price-iso-roundtrip")
        self.assertEqual(first.status_code, 200, first.content)
        replay = self.client.patch(url, body, content_type="application/json",
                                   HTTP_IDEMPOTENCY_KEY="price-iso-roundtrip")
        self.assertEqual(replay.content, first.content)
        price.refresh_from_db()
        self.assertEqual(price.observed_at, observed_at)
        self.assertEqual(price.observed_at.microsecond, 123456)
        self.assertEqual(price.paid_price, Decimal("2.00"))
        fresh = self.client.get(url + "?edit_state=1").json()["data"]
        self.assertEqual(fresh["observed_at"], state["observed_at"])
        self.assertEqual(fresh["edit_token"], first.json()["data"]["edit_token"])
        self.assertNotEqual(fresh["edit_token"], state["edit_token"])

        for invalid in ("2026-02-01T07:45:12.123456",
                        "2026-02-01T07:45:12.123456+00:00junk",
                        "2026-02-31T07:45:12.123456+00:00",
                        "2026-02-01T07:45:12.123456+25:00",
                        "2026-02-01T07:45:12.123456+05:60",
                        "2026-02-01T07:45:12.1234567+00:00"):
            with self.subTest(invalid=invalid):
                response = self.client.patch(
                    url, {"observed_at": invalid, "expected_version": fresh["edit_token"]},
                    content_type="application/json", HTTP_IDEMPOTENCY_KEY=uuid4().hex)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn("observed_at", response.json()["error"]["fields"])
        price.refresh_from_db()
        self.assertEqual(price.observed_at, observed_at)
        alternative = self.client.patch(
            url, {"observed_at": "2026-02-01T13:15:12.123456+05:30",
                  "expected_version": fresh["edit_token"]}, content_type="application/json",
            HTTP_IDEMPOTENCY_KEY="price-aware-offset")
        self.assertEqual(alternative.status_code, 200, alternative.content)
        price.refresh_from_db()
        self.assertEqual(price.observed_at, observed_at)
        self.assertEqual(alternative.json()["data"]["edit_token"], fresh["edit_token"])

    def test_price_timestamp_precision_affects_edit_token(self):
        food = self.make_item()
        observed_at = datetime(2026, 2, 1, 7, 45, 12, 123456, tzinfo=timezone.utc)
        price = PriceObservation.objects.create(
            food_item_id=food["id"], package_quantity=Decimal("100.000"), package_unit="g",
            paid_price=Decimal("1.00"), currency="EUR", observed_at=observed_at)
        url = self.base + f'items/{food["id"]}/prices/{price.pk}/'
        token = self.client.get(url + "?edit_state=1").json()["data"]["edit_token"]
        PriceObservation.objects.filter(pk=price.pk).update(observed_at=observed_at + timedelta(microseconds=1))
        new_token = self.client.get(url + "?edit_state=1").json()["data"]["edit_token"]
        self.assertNotEqual(token, new_token)
        stale = self.client.patch(url, {"paid_price": "2.00", "expected_version": token},
                                  content_type="application/json", HTTP_IDEMPOTENCY_KEY="price-stale-microsecond")
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["error"]["code"], "stale_version")
        legacy = self.client.patch(
            url, {"observed_at": "2026-02-02T10:30", "expected_version": new_token},
            content_type="application/json", HTTP_IDEMPOTENCY_KEY="price-legacy-minute")
        self.assertEqual(legacy.status_code, 200, legacy.content)

    def test_every_mutation_requires_key_but_calculation_does_not(self):
        routes = [
            ("post", "items/"), ("patch", "items/1/"),
            ("post", "items/1/prices/"), ("patch", "items/1/prices/1/"),
            ("post", "recipes/"), ("patch", "recipes/1/"),
            ("post", "recipes/1/ingredients/"), ("patch", "recipes/1/ingredients/1/"),
            ("post", "batches/"), ("post", "batches/1/consumption/"),
            ("post", "consumption/"), ("post", "consumption/quick-add/"),
            ("post", "purchases/"),
        ]
        for method, route in routes:
            with self.subTest(method=method, route=route):
                response = getattr(self.client, method)(
                    self.base + route, {}, content_type="application/json")
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.json()["error"]["code"], "invalid_idempotency_key")
                response = getattr(self.client, method)(
                    self.base + route, {}, content_type="application/json",
                    HTTP_IDEMPOTENCY_KEY="invalid key")
                self.assertEqual(response.status_code, 400, response.content)
        food = self.make_item()
        response = self.client.post(self.base + f'items/{food["id"]}/calculate/',
                                    {"quantity": "10", "unit": "g"}, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)

    def test_batch_yield_is_per_entry_not_cumulative(self):
        food = self.make_item()
        response = self.post("batches/", {
            "name": "Batch", "cooked_at": "2026-02-01T10:00", "yield_quantity": "200",
            "yield_unit": "g", "ingredients": [{"food_item": food["id"], "quantity": "100", "unit": "g"}]})
        batch_id = response.json()["data"]["id"]
        body = {"quantity": "150", "unit": "g", "consumed_at": "2026-02-01T11:00"}
        first = self.post(f"batches/{batch_id}/consumption/", body, key="batch-consumption-1")
        replay = self.post(f"batches/{batch_id}/consumption/", body, key="batch-consumption-1")
        second = self.post(f"batches/{batch_id}/consumption/", body, key="batch-consumption-2")
        self.assertEqual(first.status_code, 201)
        self.assertEqual(replay.content, first.content)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(ConsumptionEntry.objects.count(), 2)

    def test_consumption_metadata_edits_preserve_all_snapshots(self):
        food = self.make_item()
        catalogue = self.post("consumption/", {
            "food_item": food["id"], "quantity": "50", "unit": "g",
            "consumed_at": "2026-02-01T10:00"}).json()["data"]
        quick = self.post("consumption/quick-add/", {
            "source_name": "Lunch", "consumed_at": "2026-02-01T10:00",
            "calories": "25.50", "estimated_cost": "2.00", "currency": "EUR"}).json()["data"]
        batch = self.post("batches/", {
            "name": "Batch", "cooked_at": "2026-02-01T10:00", "yield_quantity": "200",
            "yield_unit": "g", "ingredients": [{"food_item": food["id"], "quantity": "100", "unit": "g"}]
        }).json()["data"]
        batch_entry = self.post(f'batches/{batch["id"]}/consumption/', {
            "quantity": "100", "unit": "g", "consumed_at": "2026-02-01T11:00"}).json()["data"]
        orphan = self.post("consumption/", {
            "food_item": food["id"], "quantity": "20", "unit": "g",
            "consumed_at": "2026-02-01T10:00"}).json()["data"]
        ConsumptionEntry.objects.filter(pk=orphan["id"]).update(food_item=None, price_observation=None)
        FoodItem.objects.filter(pk=food["id"]).update(calories_per_100=500)
        fields = ("source_name", "quantity", "unit", "calories", "protein", "carbohydrates",
                  "fat", "estimated_cost", "currency", "nutrition_source", "cost_source")
        for entry in (catalogue, quick, batch_entry, orphan):
            with self.subTest(entry=entry["id"]):
                path = f'consumption/{entry["id"]}/'
                before = self.client.get(self.base + path).json()["data"]
                edited = self.patch(path, {"consumed_at": "2026-02-01T13:02:03.123456+00:00",
                                           "meal_category": "snack"})
                self.assertEqual(edited.status_code, 200, edited.content)
                after = edited.json()["data"]
                for field in fields:
                    self.assertEqual(after[field], before[field], field)
                self.assertEqual(after["meal_category"], "snack")
                stored = ConsumptionEntry.objects.get(pk=entry["id"])
                self.assertEqual(stored.consumed_at.microsecond, 123456)
                if not entry["is_quick_add"]:
                    denied = self.patch(path, {"calories": "999"})
                    self.assertEqual(denied.status_code, 400)

    def test_quick_add_partial_estimates_nulls_and_provenance(self):
        created = self.post("consumption/quick-add/", {
            "source_name": "Lunch", "consumed_at": "2026-02-01T10:00:03.123456+00:00",
            "quantity": "120", "unit": "g", "calories": "120.50", "protein": "6.25",
            "carbohydrates": "20.10", "estimated_cost": "2.50", "currency": "EUR",
        })
        self.assertEqual(created.status_code, 201, created.content)
        obj = created.json()["data"]
        path = f'consumption/{obj["id"]}/'
        state = self.client.get(self.base + path + "?edit_state=1").json()["data"]
        for key in ("source_name", "food_item_id", "meal_prep_batch_id", "price_observation_id",
                    "is_quick_add", "quantity", "unit", "calories", "protein", "carbohydrates",
                    "fat", "estimated_cost", "currency", "nutrition_source", "cost_source"):
            self.assertIn(key, state)
        self.assertIsNone(state["food_item_id"])
        self.assertIsNone(state["fat"])
        self.assertEqual(state["nutrition_source"], "manual estimate")
        self.assertEqual(state["cost_source"], "manual estimate")
        changed = self.patch(path, {"calories": "140.20", "protein": None})
        self.assertEqual(changed.status_code, 200, changed.content)
        data = changed.json()["data"]
        self.assertEqual(data["calories"], "140.20")
        self.assertIsNone(data["protein"])
        self.assertEqual(data["carbohydrates"], "20.10")
        self.assertIsNone(data["fat"])
        self.assertEqual(data["quantity"], "120.000")
        self.assertEqual(data["unit"], "g")
        self.assertEqual(data["estimated_cost"], "2.50")
        self.assertEqual(data["currency"], "EUR")
        self.assertEqual(data["nutrition_source"], "manual estimate")
        self.assertEqual(data["cost_source"], "manual estimate")
        self.assertEqual(ConsumptionEntry.objects.get(pk=obj["id"]).consumed_at.microsecond, 123456)
        state = self.client.get(self.base + path + "?edit_state=1").json()["data"]
        self.assertEqual(state["edit_token"], data["edit_token"])
        self.assertEqual(FoodItem.objects.count(), 0)
        self.assertEqual(FoodPurchase.objects.count(), 0)

        editable = ("source_name", "consumed_at", "meal_category", "quantity", "unit", "calories",
                    "protein", "carbohydrates", "fat", "estimated_cost", "currency")
        body = {key: state[key] for key in editable}
        body.update({"source_name": "Dinner", "expected_version": state["edit_token"]})
        roundtrip = self.client.patch(self.base + path, body, content_type="application/json",
                                      HTTP_IDEMPOTENCY_KEY="quick-full-roundtrip")
        self.assertEqual(roundtrip.status_code, 200, roundtrip.content)
        self.assertEqual(roundtrip.json()["data"]["source_name"], "Dinner")
        self.assertEqual(roundtrip.json()["data"]["carbohydrates"], "20.10")
        self.assertIsNone(roundtrip.json()["data"]["protein"])
        self.assertEqual(ConsumptionEntry.objects.get(pk=obj["id"]).consumed_at.microsecond, 123456)

        cleared = self.patch(path, {"estimated_cost": None, "quantity": None, "unit": None})
        self.assertEqual(cleared.status_code, 200, cleared.content)
        data = cleared.json()["data"]
        self.assertIsNone(data["estimated_cost"])
        self.assertEqual(data["currency"], "")
        self.assertEqual(data["cost_source"], "")
        self.assertIsNone(data["quantity"])
        self.assertEqual(data["unit"], "")
        self.assertEqual(data["carbohydrates"], "20.10")
        known_zero = self.patch(path, {"estimated_cost": "0.00", "currency": "usd"})
        self.assertEqual(known_zero.status_code, 200, known_zero.content)
        self.assertEqual(known_zero.json()["data"]["estimated_cost"], "0.00")
        self.assertEqual(known_zero.json()["data"]["currency"], "USD")
        self.assertEqual(known_zero.json()["data"]["cost_source"], "manual estimate")

    def test_quick_add_partial_validation_and_metadata_provenance(self):
        obj = self.post("consumption/quick-add/", {
            "source_name": "Lunch", "consumed_at": "2026-02-01T10:00",
            "quantity": "100", "unit": "g", "calories": "100",
            "estimated_cost": "2.00", "currency": "EUR",
        }).json()["data"]
        path = f'consumption/{obj["id"]}/'
        for changes in ({"quantity": None}, {"unit": ""}, {"estimated_cost": "3.00", "currency": ""},
                        {"currency": "US"},
                        {"estimated_cost": "-1"}, {"food_item": 1},
                        {"nutrition_source": "untrusted"}):
            with self.subTest(changes=changes):
                denied = self.patch(path, changes)
                self.assertEqual(denied.status_code, 400, denied.content)
        saved = ConsumptionEntry.objects.get(pk=obj["id"])
        self.assertEqual(saved.quantity, Decimal("100.000"))
        self.assertEqual(saved.estimated_cost, Decimal("2.00"))
        self.assertEqual(saved.calories, Decimal("100.00"))
        ConsumptionEntry.objects.filter(pk=obj["id"]).update(
            nutrition_source="historical source", cost_source="historical cost")
        metadata = self.patch(path, {"meal_category": "snack"})
        self.assertEqual(metadata.status_code, 200, metadata.content)
        self.assertEqual(metadata.json()["data"]["nutrition_source"], "historical source")
        self.assertEqual(metadata.json()["data"]["cost_source"], "historical cost")

    def test_catalogue_search_and_local_date_filters(self):
        FoodItem.objects.bulk_create([
            FoodItem(name=f"Oats {i:02}", item_type="ingredient", nutrition_basis_unit="g")
            for i in range(52)
        ])
        FoodItem.objects.create(name="Rice", brand="Oat brand", item_type="product", nutrition_basis_unit="g")
        FoodItem.objects.create(name="Unmatched", item_type="product", nutrition_basis_unit="g")
        first = self.client.get(self.base + "items/?q=oAt").json()
        self.assertEqual(len(first["data"]), 50)
        second = self.client.get(self.base + "items/?q=oAt&before=" + first["next"]).json()
        self.assertEqual(len(second["data"]), 3)
        self.assertIsNone(second["next"])
        self.assertFalse({x["id"] for x in first["data"]} & {x["id"] for x in second["data"]})
        self.assertEqual(self.client.get(self.base + "items/?q=a&q=b").status_code, 400)
        self.assertEqual(self.client.get(self.base + "items/?q=" + "a" * 201).status_code, 400)

        # Europe/Dublin: spring day is 23 hours, autumn day is 25 hours.
        times = [
            datetime(2026, 3, 29, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 3, 29, 22, 59, tzinfo=timezone.utc),
            datetime(2026, 3, 29, 23, 0, tzinfo=timezone.utc),
            datetime(2026, 10, 24, 23, 0, tzinfo=timezone.utc),
            datetime(2026, 10, 25, 23, 59, tzinfo=timezone.utc),
            datetime(2026, 10, 26, 0, 0, tzinfo=timezone.utc),
        ]
        entries, purchases = [], []
        for index, value in enumerate(times):
            entries.append(ConsumptionEntry.objects.create(
                is_quick_add=True, source_name=f"Entry {index}", consumed_at=value))
            purchases.append(FoodPurchase.objects.create(
                description=f"Purchase {index}", purchased_at=value, amount_paid=Decimal("1.00"), currency="EUR"))
        for day, indices in (("2026-03-29", (0, 1)), ("2026-10-25", (3, 4))):
            with self.subTest(day=day):
                found = self.client.get(self.base + "consumption/?date=" + day).json()["data"]
                self.assertEqual({row["id"] for row in found}, {entries[i].pk for i in indices})
                found = self.client.get(self.base + "purchases/?date=" + day).json()["data"]
                self.assertEqual({row["id"] for row in found}, {purchases[i].pk for i in indices})
        for resource in ("consumption", "purchases"):
            self.assertEqual(self.client.get(self.base + resource + "/?date=2026-W01-1").status_code, 400)
            self.assertEqual(self.client.get(self.base + resource + "/?date=").status_code, 400)
            self.assertEqual(self.client.get(self.base + resource + "/?date=2026-02-01&date=2026-02-02").status_code, 400)

    def test_date_filtered_pages_keep_filter_before_id_cursor(self):
        on_day = datetime(2026, 2, 1, 12, tzinfo=timezone.utc)
        next_day = on_day + timedelta(days=1)
        ConsumptionEntry.objects.bulk_create([
            ConsumptionEntry(is_quick_add=True, source_name=f"Entry {i}", consumed_at=on_day)
            for i in range(52)
        ])
        FoodPurchase.objects.bulk_create([
            FoodPurchase(description=f"Purchase {i}", purchased_at=on_day,
                         amount_paid=Decimal("1.00"), currency="EUR") for i in range(52)
        ])
        ConsumptionEntry.objects.create(is_quick_add=True, source_name="Other", consumed_at=next_day)
        FoodPurchase.objects.create(description="Other", purchased_at=next_day,
                                    amount_paid=Decimal("1.00"), currency="EUR")
        for resource in ("consumption", "purchases"):
            with self.subTest(resource=resource):
                url = self.base + resource + "/?date=2026-02-01"
                first = self.client.get(url).json()
                self.assertEqual(len(first["data"]), 50)
                second = self.client.get(url + "&before=" + first["next"]).json()
                self.assertEqual(len(second["data"]), 2)
                self.assertIsNone(second["next"])
                self.assertFalse({x["id"] for x in first["data"]} & {x["id"] for x in second["data"]})

    def test_snapshot_and_source_changes_invalidate_consumption_edit_token(self):
        food = self.make_item()
        entry = self.post("consumption/", {
            "food_item": food["id"], "quantity": "50", "unit": "g",
            "consumed_at": "2026-02-01T10:00"}).json()["data"]
        path = self.base + f'consumption/{entry["id"]}/'
        token = self.client.get(path + "?edit_state=1").json()["data"]["edit_token"]
        ConsumptionEntry.objects.filter(pk=entry["id"]).update(calories=Decimal("99.00"))
        patch_response = self.client.patch(path, {"meal_category": "snack", "expected_version": token},
                                           content_type="application/json", HTTP_IDEMPOTENCY_KEY="metadata-stale")
        self.assertEqual(patch_response.status_code, 409)
        self.assertEqual(patch_response.json()["error"]["code"], "stale_version")
        delete_response = self.client.delete(path, {"confirm": True, "expected_version": token},
                                             content_type="application/json", HTTP_IDEMPOTENCY_KEY="delete-snapshot-stale")
        self.assertEqual(delete_response.status_code, 409)
        self.assertTrue(ConsumptionEntry.objects.filter(pk=entry["id"]).exists())
        new_token = self.client.get(path + "?edit_state=1").json()["data"]["edit_token"]
        ConsumptionEntry.objects.filter(pk=entry["id"]).update(food_item=None)
        response = self.client.patch(path, {"meal_category": "lunch", "expected_version": new_token},
                                     content_type="application/json", HTTP_IDEMPOTENCY_KEY="source-stale")
        self.assertEqual(response.status_code, 409)

    def test_edit_state_scoping_missing_malformed_and_target_identity(self):
        first = self.make_item()
        second = self.post("items/", self.item_data).json()["data"]
        path = self.base + f'items/{first["id"]}/'
        state = self.client.get(path + "?edit_state=1").json()["data"]
        self.assertEqual(state["name"], "Oats")
        self.assertEqual(state["calories_per_100"], "200.00")
        self.assertIsNone(state["protein_per_100"])
        self.assertEqual(len(state["edit_token"]), 64)
        self.assertNotIn("Oats", state["edit_token"])
        for value in (None, "", "x" * 64, "F" * 64, 42):
            body = {"name": "Updated"}
            if value is not None:
                body["expected_version"] = value
            response = self.client.patch(path, body, content_type="application/json",
                                         HTTP_IDEMPOTENCY_KEY=uuid4().hex)
            self.assertEqual(response.status_code, 400, response.content)
        wrong = self.client.patch(self.base + f'items/{second["id"]}/', {
            "name": "Updated", "expected_version": state["edit_token"]}, content_type="application/json",
            HTTP_IDEMPOTENCY_KEY="wrong-target")
        self.assertEqual(wrong.status_code, 409)
        self.assertEqual(wrong.json()["error"]["code"], "stale_version")
        forbidden = self.client.patch(path, {"id": 7, "expected_version": state["edit_token"]},
                                      content_type="application/json", HTTP_IDEMPOTENCY_KEY="protected")
        self.assertEqual(forbidden.status_code, 400)
        anonymous = Client().get(path + "?edit_state=1")
        self.assertIn(anonymous.status_code, (401, 403))
        nonowner = Client()
        nonowner.force_login(self.other)
        denied = nonowner.get(path + "?edit_state=1")
        self.assertEqual(denied.status_code, 403)
        self.assertNotContains(denied, state["edit_token"], status_code=403)
        self.assertEqual(FoodItem.objects.get(pk=first["id"]).name, "Oats")

    def test_edit_state_response_is_size_bounded(self):
        recipe = Recipe.objects.create(name="Large", instructions="x" * (1024 * 1024))
        response = self.client.get(self.base + f"recipes/{recipe.pk}/?edit_state=1")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "validation_error")
        self.assertLess(len(response.content), 1024)

    def test_edit_state_canonical_scalar_encodings(self):
        self.assertIsNone(canonical_value(None))
        self.assertIs(canonical_value(True), True)
        self.assertEqual(canonical_value(Decimal("2.50")), "2.50")
        self.assertEqual(canonical_value(1.5), 1.5)
        self.assertEqual(canonical_value(date(2026, 2, 1)), "2026-02-01")
        self.assertEqual(canonical_value(time(1, 2, 3, 4)), "01:02:03.000004")
        value = datetime(2026, 2, 1, 13, tzinfo=timezone(timedelta(hours=1)))
        self.assertEqual(canonical_value(value), "2026-02-01T12:00:00.000000+00:00")
        with self.assertRaises(ValueError):
            canonical_value(float("nan"))

    def test_recipe_edit_state_does_not_calculate_estimate(self):
        obj = self.post("recipes/", {"name": "Breakfast", "instructions": "Cook"}).json()["data"]
        path = self.base + f'recipes/{obj["id"]}/'
        with patch("apps.food.api.views.calculations.calculate_recipe_estimate",
                   side_effect=AssertionError("Estimate must not be called")):
            response = self.client.get(path + "?edit_state=1")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["data"]["instructions"], "Cook")

    def test_stale_foreign_key_and_parent_scoping(self):
        first = self.make_item()
        second = self.post("items/", {**self.item_data, "name": "Rice"}).json()["data"]
        recipe = self.post("recipes/", {"name": "Recipe"}).json()["data"]
        other = self.post("recipes/", {"name": "Other"}).json()["data"]
        ingredient = self.post(f'recipes/{recipe["id"]}/ingredients/', {
            "food_item": first["id"], "quantity": "10", "unit": "g"}).json()["data"]
        path = self.base + f'recipes/{recipe["id"]}/ingredients/{ingredient["id"]}/'
        state = self.client.get(path + "?edit_state=1").json()["data"]
        self.assertEqual(state["recipe_id"], recipe["id"])
        self.assertEqual(state["food_item"], first["id"])
        self.assertIsNone(state["price_observation"])
        RecipeIngredient.objects.filter(pk=ingredient["id"]).update(food_item_id=second["id"])
        response = self.client.patch(path, {"quantity": "20", "expected_version": state["edit_token"]},
                                     content_type="application/json", HTTP_IDEMPOTENCY_KEY="stale-relation")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "stale_version")
        self.assertEqual(str(RecipeIngredient.objects.get(pk=ingredient["id"]).quantity), "10.000")
        other_path = self.base + f'recipes/{other["id"]}/ingredients/{ingredient["id"]}/'
        self.assertEqual(self.client.get(other_path + "?edit_state=1").status_code, 404)
        response = self.client.patch(other_path, {"quantity": "20", "expected_version": state["edit_token"]},
                                     content_type="application/json", HTTP_IDEMPOTENCY_KEY="wrong-parent")
        self.assertEqual(response.status_code, 404)


@override_settings(ROOT_URLCONF=__name__, HOMELAB_OWNER_USERNAME="food-owner")
class FoodAPIDurableReplayTests(TransactionTestCase):
    """Exercise real commits rather than Django TestCase's surrounding transaction."""

    def setUp(self):
        self.owner = get_user_model().objects.create_user(username="food-owner", password="test")
        self.other = get_user_model().objects.create_user(username="other", password="test")
        self.client.force_login(self.owner)
        self.base = "/api/v1/food/"
        self.food = FoodItem.objects.create(name="Oats", item_type="ingredient",
                                            nutrition_basis_unit="g", calories_per_100="200.00")

    def post(self, path, body, key, client=None, **headers):
        client = client or self.client
        return client.post(self.base + path, body, content_type="application/json",
                           HTTP_IDEMPOTENCY_KEY=key, **headers)

    def delete(self, path, body, key, client=None, **headers):
        client = client or self.client
        return client.delete(self.base + path, body, content_type="application/json",
                             HTTP_IDEMPOTENCY_KEY=key, **headers)

    def test_lost_response_replay_across_owner_sessions_and_conflicts(self):
        body = {"food_item": self.food.pk, "quantity": "50", "unit": "g",
                "consumed_at": "2026-02-01T12:00"}
        first = self.post("consumption/", body, "lost-consumption")
        self.assertEqual(first.status_code, 201, first.content)
        self.food.calories_per_100 = "500.00"
        self.food.save()
        other_session = Client()
        other_session.force_login(self.owner)
        replay = self.post("consumption/", body, "lost-consumption", client=other_session)
        self.assertEqual(replay.status_code, 201)
        self.assertEqual(first.content, replay.content)
        self.assertEqual(replay.json()["data"]["calories"], "100.00")
        self.assertIsNone(replay.json()["data"]["protein"])
        self.assertIsNone(replay.json()["data"]["estimated_cost"])
        self.assertEqual(ConsumptionEntry.objects.count(), 1)
        changed = self.post("consumption/", {**body, "quantity": "51"}, "lost-consumption")
        self.assertEqual(changed.status_code, 409)
        different_path = self.post("purchases/", body, "lost-consumption")
        self.assertEqual(different_path.status_code, 409)
        self.assertEqual(different_path.json()["error"]["code"], "idempotency_conflict")
        self.assertEqual(FoodPurchase.objects.count(), 0)
        new = self.post("consumption/", body, "another-consumption")
        self.assertEqual(new.status_code, 201)
        self.assertNotEqual(first.json()["data"]["id"], new.json()["data"]["id"])

    def test_purchase_batch_and_patch_replay(self):
        purchase = {"description": "Oats", "purchased_at": "2026-02-01T10:00",
                    "amount_paid": "4.00", "currency": "EUR"}
        first = self.post("purchases/", purchase, "purchase-retry")
        replay = self.post("purchases/", purchase, "purchase-retry")
        self.assertEqual(first.status_code, 201, first.content)
        self.assertEqual(first.content, replay.content)
        self.assertEqual(FoodPurchase.objects.count(), 1)
        self.assertEqual(first.json()["data"]["amount_paid"], "4.00")
        batch = {"name": "Porridge", "cooked_at": "2026-02-01T10:00", "yield_quantity": "200",
                 "yield_unit": "g", "ingredients": [{"food_item": self.food.pk, "quantity": "100", "unit": "g"}]}
        first = self.post("batches/", batch, "batch-retry")
        self.assertEqual(first.status_code, 201, first.content)
        self.food.calories_per_100 = "500.00"
        self.food.save()
        replay = self.post("batches/", batch, "batch-retry")
        self.assertEqual(first.content, replay.content)
        self.assertEqual(MealPrepBatch.objects.count(), 1)
        self.assertEqual(BatchIngredient.objects.get().calories, 200)
        self.assertIsNone(BatchIngredient.objects.get().protein)
        url = self.base + f"items/{self.food.pk}/"
        token = self.client.get(url + "?edit_state=1").json()["data"]["edit_token"]
        body = {"name": "Rolled oats", "expected_version": token}
        first = self.client.patch(url, body, content_type="application/json",
                                  HTTP_IDEMPOTENCY_KEY="patch-retry")
        self.assertEqual(first.status_code, 200, first.content)
        FoodItem.objects.filter(pk=self.food.pk).update(name="Newer name")
        replay = self.client.patch(url, body, content_type="application/json",
                                   HTTP_IDEMPOTENCY_KEY="patch-retry")
        self.assertEqual(first.content, replay.content)
        self.assertEqual(FoodItem.objects.get(pk=self.food.pk).name, "Newer name")

    def test_rollback_removes_write_and_idempotency_record(self):
        body = {"name": "Rice", "item_type": "ingredient", "nutrition_basis_unit": "g"}
        original_save = FoodItem.save

        def save_then_fail(instance, *args, **kwargs):
            original_save(instance, *args, **kwargs)
            raise DjangoValidationError("Synthetic failure after save.")

        with patch.object(FoodItem, "save", save_then_fail):
            failed = self.post("items/", body, "rollback-key")
        self.assertEqual(failed.status_code, 400, failed.content)
        self.assertFalse(FoodItem.objects.filter(name="Rice").exists())
        self.assertEqual(APIIdempotencyRecord.objects.count(), 0)
        retried = self.post("items/", body, "rollback-key")
        self.assertEqual(retried.status_code, 201, retried.content)
        self.assertEqual(FoodItem.objects.filter(name="Rice").count(), 1)
        self.assertEqual(APIIdempotencyRecord.objects.count(), 1)

    def test_replay_still_requires_owner_and_csrf(self):
        body = {"description": "Oats", "purchased_at": "2026-02-01T10:00",
                "amount_paid": "4.00", "currency": "EUR"}
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.owner)
        token = browser.get("/api/v1/csrf/").json()["token"]
        first = self.post("purchases/", body, "csrf-replay", client=browser, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(first.status_code, 201, first.content)
        denied = self.post("purchases/", body, "csrf-replay", client=browser)
        self.assertEqual(denied.status_code, 403)
        accepted = self.post("purchases/", body, "csrf-replay", client=browser, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(accepted.content, first.content)
        nonowner = Client(enforce_csrf_checks=True)
        nonowner.force_login(self.other)
        nonowner.cookies["csrftoken"] = browser.cookies["csrftoken"].value
        denied = self.post("purchases/", body, "csrf-replay", client=nonowner, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(denied.status_code, 403)
        anonymous = self.post("purchases/", body, "csrf-replay", client=Client())
        self.assertIn(anonymous.status_code, (401, 403))
        self.assertEqual(FoodPurchase.objects.count(), 1)

    def test_remaining_create_and_patch_endpoints_replay(self):
        def replay_post(path, body, key):
            first = self.post(path, body, key)
            self.assertEqual(first.status_code, 201, first.content)
            repeated = self.post(path, body, key)
            self.assertEqual(repeated.status_code, 201, repeated.content)
            self.assertEqual(first.content, repeated.content)
            return first.json()["data"]

        def replay_patch(path, body, key):
            url = self.base + path
            token = self.client.get(url + "?edit_state=1").json()["data"]["edit_token"]
            body = {**body, "expected_version": token}
            first = self.client.patch(url, body, content_type="application/json", HTTP_IDEMPOTENCY_KEY=key)
            self.assertEqual(first.status_code, 200, first.content)
            repeated = self.client.patch(url, body, content_type="application/json", HTTP_IDEMPOTENCY_KEY=key)
            self.assertEqual(repeated.status_code, 200, repeated.content)
            self.assertEqual(first.content, repeated.content)

        item = replay_post("items/", {"name": "Rice", "item_type": "ingredient",
                                     "nutrition_basis_unit": "g"}, "item-create")
        price = replay_post(f'items/{item["id"]}/prices/', {
            "package_quantity": "100", "package_unit": "g", "paid_price": "1.00",
            "currency": "EUR", "observed_at": "2026-02-01T10:00"}, "price-create")
        recipe = replay_post("recipes/", {"name": "Rice bowl"}, "recipe-create")
        ingredient = replay_post(f'recipes/{recipe["id"]}/ingredients/', {
            "food_item": item["id"], "quantity": "50", "unit": "g"}, "ingredient-create")
        quick = replay_post("consumption/quick-add/", {
            "source_name": "Lunch", "consumed_at": "2026-02-01T12:00",
            "estimated_cost": "2.50", "currency": "EUR"}, "quick-create")
        self.assertIsNone(quick["protein"])
        self.assertEqual(quick["estimated_cost"], "2.50")
        replay_patch(f'items/{item["id"]}/prices/{price["id"]}/',
                     {"paid_price": "2.00"}, "price-update")
        replay_patch(f'recipes/{recipe["id"]}/', {"name": "Rice dinner"}, "recipe-update")
        replay_patch(f'recipes/{recipe["id"]}/ingredients/{ingredient["id"]}/',
                     {"quantity": "60"}, "ingredient-update")
        self.assertEqual(FoodItem.objects.count(), 2)
        self.assertEqual(PriceObservation.objects.count(), 1)
        self.assertEqual(Recipe.objects.count(), 1)
        self.assertEqual(RecipeIngredient.objects.count(), 1)
        self.assertEqual(ConsumptionEntry.objects.count(), 1)

    def test_two_keys_with_same_token_and_replay_after_later_edit(self):
        url = self.base + f"items/{self.food.pk}/"
        token = self.client.get(url + "?edit_state=1").json()["data"]["edit_token"]
        first_body = {"name": "First", "expected_version": token}
        first = self.client.patch(url, first_body, content_type="application/json",
                                  HTTP_IDEMPOTENCY_KEY="edit-first")
        self.assertEqual(first.status_code, 200, first.content)
        next_token = first.json()["data"]["edit_token"]
        self.assertEqual(next_token, self.client.get(url + "?edit_state=1").json()["data"]["edit_token"])
        stale = self.client.patch(url, {"brand": "Lost", "expected_version": token},
                                  content_type="application/json", HTTP_IDEMPOTENCY_KEY="edit-stale")
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["error"]["code"], "stale_version")
        self.assertEqual(FoodItem.objects.get(pk=self.food.pk).brand, "")
        later = self.client.patch(url, {"brand": "Fresh", "expected_version": next_token},
                                  content_type="application/json", HTTP_IDEMPOTENCY_KEY="edit-later")
        self.assertEqual(later.status_code, 200, later.content)
        replay = self.client.patch(url, first_body, content_type="application/json",
                                   HTTP_IDEMPOTENCY_KEY="edit-first")
        self.assertEqual(replay.content, first.content)
        self.assertEqual(FoodItem.objects.get(pk=self.food.pk).brand, "Fresh")
        conflicting = self.client.patch(url, {"name": "First", "expected_version": next_token},
                                        content_type="application/json", HTTP_IDEMPOTENCY_KEY="edit-first")
        self.assertEqual(conflicting.status_code, 409)
        self.assertEqual(conflicting.json()["error"]["code"], "idempotency_conflict")

    def test_all_patch_targets_reject_stale_edit_states(self):
        price = self.post(f"items/{self.food.pk}/prices/", {
            "package_quantity": "100", "package_unit": "g", "paid_price": "1.00",
            "currency": "EUR", "observed_at": "2026-02-01T10:00"}, "stale-price-setup").json()["data"]
        recipe = self.post("recipes/", {"name": "Recipe"}, "stale-recipe-setup").json()["data"]
        ingredient = self.post(f'recipes/{recipe["id"]}/ingredients/', {
            "food_item": self.food.pk, "quantity": "10", "unit": "g"}, "stale-ingredient-setup").json()["data"]
        cases = [
            (f"items/{self.food.pk}/", {"name": "New"}, FoodItem, self.food.pk, {"brand": "Changed"}),
            (f'items/{self.food.pk}/prices/{price["id"]}/', {"paid_price": "2.00"},
             PriceObservation, price["id"], {"source": "Changed"}),
            (f'recipes/{recipe["id"]}/', {"name": "New"}, Recipe, recipe["id"], {"instructions": "Changed"}),
            (f'recipes/{recipe["id"]}/ingredients/{ingredient["id"]}/', {"quantity": "20"},
             RecipeIngredient, ingredient["id"], {"price_observation_id": None}),
        ]
        for path, changes, model, pk, concurrent_change in cases:
            with self.subTest(path=path):
                url = self.base + path
                state = self.client.get(url + "?edit_state=1").json()["data"]
                model.objects.filter(pk=pk).update(**concurrent_change)
                response = self.client.patch(
                    url, {**changes, "expected_version": state["edit_token"]},
                    content_type="application/json", HTTP_IDEMPOTENCY_KEY=uuid4().hex)
                self.assertEqual(response.status_code, 409, response.content)
                self.assertEqual(response.json()["error"]["code"], "stale_version")

    def test_patch_failure_rolls_back_mutation_and_claim(self):
        url = self.base + f"items/{self.food.pk}/"
        token = self.client.get(url + "?edit_state=1").json()["data"]["edit_token"]
        body = {"name": "Rice", "expected_version": token}
        original_save = FoodItem.save

        def save_then_fail(instance, *args, **kwargs):
            original_save(instance, *args, **kwargs)
            raise DjangoValidationError("Synthetic failure after save.")

        with patch.object(FoodItem, "save", save_then_fail):
            failed = self.client.patch(url, body, content_type="application/json", HTTP_IDEMPOTENCY_KEY="patch-fail")
        self.assertEqual(failed.status_code, 400, failed.content)
        self.assertEqual(FoodItem.objects.get(pk=self.food.pk).name, "Oats")
        self.assertEqual(APIIdempotencyRecord.objects.count(), 0)
        retried = self.client.patch(url, body, content_type="application/json", HTTP_IDEMPOTENCY_KEY="patch-fail")
        self.assertEqual(retried.status_code, 200, retried.content)
        self.assertEqual(FoodItem.objects.get(pk=self.food.pk).name, "Rice")

    def test_patch_replay_checks_auth_and_csrf(self):
        url = self.base + f"items/{self.food.pk}/"
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.owner)
        csrf = browser.get("/api/v1/csrf/").json()["token"]
        token = browser.get(url + "?edit_state=1").json()["data"]["edit_token"]
        body = {"name": "New", "expected_version": token}
        first = browser.patch(url, body, content_type="application/json",
                              HTTP_IDEMPOTENCY_KEY="patch-csrf", HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(first.status_code, 200, first.content)
        denied = browser.patch(url, body, content_type="application/json", HTTP_IDEMPOTENCY_KEY="patch-csrf")
        self.assertEqual(denied.status_code, 403)
        replay = browser.patch(url, body, content_type="application/json",
                               HTTP_IDEMPOTENCY_KEY="patch-csrf", HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(first.content, replay.content)
        other = Client(enforce_csrf_checks=True)
        other.force_login(self.other)
        other.cookies["csrftoken"] = browser.cookies["csrftoken"].value
        denied = other.patch(url, body, content_type="application/json",
                             HTTP_IDEMPOTENCY_KEY="patch-csrf", HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(denied.status_code, 403)
        self.assertNotContains(denied, first.json()["data"]["edit_token"], status_code=403)

    def test_sqlite_lock_then_stale_retry(self):
        url = self.base + f"items/{self.food.pk}/"
        first_client = Client()
        second_client = Client()
        first_client.force_login(self.owner)
        second_client.force_login(self.owner)
        token = first_client.get(url + "?edit_state=1").json()["data"]["edit_token"]
        first_body = {"name": "First", "expected_version": token}
        second_body = {"brand": "Second", "expected_version": token}
        entered, release = Event(), Event()
        original_save = FoodItem.save
        result = {}

        def blocked_save(instance, *args, **kwargs):
            entered.set()
            if not release.wait(10):
                raise RuntimeError("Timed out waiting for concurrent request.")
            return original_save(instance, *args, **kwargs)

        def first_request():
            try:
                result["response"] = first_client.patch(
                    url, first_body, content_type="application/json", HTTP_IDEMPOTENCY_KEY="lock-first")
            except Exception as exc:
                result["error"] = exc
            finally:
                close_old_connections()

        with patch.object(FoodItem, "save", blocked_save):
            worker = Thread(target=first_request)
            worker.start()
            try:
                self.assertTrue(entered.wait(5), "First request never reached its locked save.")
                busy = second_client.patch(url, second_body, content_type="application/json",
                                           HTTP_IDEMPOTENCY_KEY="lock-second")
                self.assertEqual(busy.status_code, 409, busy.content)
                self.assertEqual(busy.json()["error"]["code"], "idempotency_busy")
            finally:
                release.set()
                worker.join(15)
        self.assertFalse(worker.is_alive())
        self.assertNotIn("error", result)
        self.assertEqual(result["response"].status_code, 200, result["response"].content)
        stale = second_client.patch(url, second_body, content_type="application/json",
                                    HTTP_IDEMPOTENCY_KEY="lock-second")
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["error"]["code"], "stale_version")
        self.food.refresh_from_db()
        self.assertEqual(self.food.name, "First")
        self.assertEqual(self.food.brand, "")

    def test_explicit_recalculation_snapshot_retry_and_unsupported_sources(self):
        entry = self.post("consumption/", {
            "food_item": self.food.pk, "quantity": "50", "unit": "g",
            "consumed_at": "2026-02-01T10:00:03.123456+00:00"}, "recalc-entry").json()["data"]
        path = f'consumption/{entry["id"]}/'
        token = self.client.get(self.base + path + "?edit_state=1").json()["data"]["edit_token"]
        self.food.calories_per_100 = "400.00"
        self.food.save()
        for confirm in (None, False, "true", 1):
            body = {"quantity": "75", "expected_version": token}
            if confirm is not None:
                body["confirm"] = confirm
            denied = self.post(path + "recalculate/", body, uuid4().hex)
            self.assertEqual(denied.status_code, 400, denied.content)
        obj = ConsumptionEntry.objects.get(pk=entry["id"])
        self.assertEqual(obj.calories, Decimal("100.00"))
        body = {"quantity": "75", "expected_version": token, "confirm": True}
        first = self.post(path + "recalculate/", body, "recalc-confirmed")
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.json()["data"]["calories"], "300.00")
        self.assertIsNone(first.json()["data"]["protein"])
        self.assertIsNone(first.json()["data"]["estimated_cost"])
        self.assertEqual(ConsumptionEntry.objects.get(pk=entry["id"]).consumed_at.microsecond, 123456)
        self.food.calories_per_100 = "700.00"
        self.food.save()
        replay = self.post(path + "recalculate/", body, "recalc-confirmed")
        self.assertEqual(first.content, replay.content)
        self.assertEqual(ConsumptionEntry.objects.get(pk=entry["id"]).calories, Decimal("300.00"))
        stale = self.post(path + "recalculate/", body, "recalc-stale")
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["error"]["code"], "stale_version")

        quick = self.post("consumption/quick-add/", {
            "source_name": "Lunch", "consumed_at": "2026-02-01T10:00"}, "recalc-quick").json()["data"]
        batch = self.post("batches/", {
            "name": "Batch", "cooked_at": "2026-02-01T10:00", "yield_quantity": "200",
            "yield_unit": "g", "ingredients": [{"food_item": self.food.pk, "quantity": "100", "unit": "g"}]
        }, "recalc-batch").json()["data"]
        batch_entry = self.post(f'batches/{batch["id"]}/consumption/', {
            "quantity": "100", "unit": "g", "consumed_at": "2026-02-01T11:00"},
            "recalc-batch-entry").json()["data"]
        for unsupported in (quick, batch_entry):
            endpoint = f'consumption/{unsupported["id"]}/'
            version = self.client.get(self.base + endpoint + "?edit_state=1").json()["data"]["edit_token"]
            rejected = self.post(endpoint + "recalculate/", {"confirm": True, "expected_version": version},
                                 uuid4().hex)
            self.assertEqual(rejected.status_code, 400, rejected.content)
        orphan = ConsumptionEntry.objects.get(pk=entry["id"])
        orphan.food_item = None
        orphan.save()
        version = self.client.get(self.base + path + "?edit_state=1").json()["data"]["edit_token"]
        rejected = self.post(path + "recalculate/", {"confirm": True, "expected_version": version}, "orphan-recalc")
        self.assertEqual(rejected.status_code, 400)

    def test_confirmed_consumption_delete_replays_after_delete_and_checks_auth(self):
        entry = self.post("consumption/quick-add/", {
            "source_name": "Lunch", "consumed_at": "2026-02-01T10:00", "calories": "25"},
            "delete-create").json()["data"]
        path = f'consumption/{entry["id"]}/'
        token = self.client.get(self.base + path + "?edit_state=1").json()["data"]["edit_token"]
        for value in (None, False, "true", 1):
            body = {"expected_version": token}
            if value is not None:
                body["confirm"] = value
            denied = self.delete(path, body, uuid4().hex)
            self.assertEqual(denied.status_code, 400, denied.content)
        self.assertTrue(ConsumptionEntry.objects.filter(pk=entry["id"]).exists())
        body = {"confirm": True, "expected_version": token}
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.owner)
        csrf = browser.get("/api/v1/csrf/").json()["token"]
        first = self.delete(path, body, "delete-entry", client=browser, HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(first.status_code, 200, first.content)
        self.assertFalse(ConsumptionEntry.objects.filter(pk=entry["id"]).exists())
        denied = self.delete(path, body, "delete-entry", client=browser)
        self.assertEqual(denied.status_code, 403)
        replay = self.delete(path, body, "delete-entry", client=browser, HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(first.content, replay.content)
        other = Client(enforce_csrf_checks=True)
        other.force_login(self.other)
        other.cookies["csrftoken"] = browser.cookies["csrftoken"].value
        denied = self.delete(path, body, "delete-entry", client=other, HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(self.delete(path, body, "delete-new").status_code, 404)
        conflict = self.delete(path, {**body, "confirm": False}, "delete-entry")
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["error"]["code"], "idempotency_conflict")

    def test_recalculation_replay_requires_owner_and_csrf(self):
        entry = self.post("consumption/", {
            "food_item": self.food.pk, "quantity": "50", "unit": "g",
            "consumed_at": "2026-02-01T10:00"}, "recalc-auth-entry").json()["data"]
        path = f'consumption/{entry["id"]}/'
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.owner)
        csrf = browser.get("/api/v1/csrf/").json()["token"]
        token = browser.get(self.base + path + "?edit_state=1").json()["data"]["edit_token"]
        body = {"confirm": True, "expected_version": token}
        first = self.post(path + "recalculate/", body, "recalc-auth", client=browser, HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(first.status_code, 200, first.content)
        denied = self.post(path + "recalculate/", body, "recalc-auth", client=browser)
        self.assertEqual(denied.status_code, 403)
        replay = self.post(path + "recalculate/", body, "recalc-auth", client=browser, HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(replay.content, first.content)
        other = Client(enforce_csrf_checks=True)
        other.force_login(self.other)
        other.cookies["csrftoken"] = browser.cookies["csrftoken"].value
        denied = self.post(path + "recalculate/", body, "recalc-auth", client=other, HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(denied.status_code, 403)
        anonymous = self.post(path + "recalculate/", body, "recalc-auth", client=Client())
        self.assertIn(anonymous.status_code, (401, 403))

    def test_metadata_replay_and_recalculation_rollback(self):
        entry = self.post("consumption/", {
            "food_item": self.food.pk, "quantity": "50", "unit": "g",
            "consumed_at": "2026-02-01T10:00"}, "metadata-setup").json()["data"]
        path = f'consumption/{entry["id"]}/'
        url = self.base + path
        token = self.client.get(url + "?edit_state=1").json()["data"]["edit_token"]
        body = {"meal_category": "snack", "expected_version": token}
        first = self.client.patch(url, body, content_type="application/json", HTTP_IDEMPOTENCY_KEY="metadata-replay")
        self.assertEqual(first.status_code, 200, first.content)
        ConsumptionEntry.objects.filter(pk=entry["id"]).update(meal_category="lunch")
        replay = self.client.patch(url, body, content_type="application/json", HTTP_IDEMPOTENCY_KEY="metadata-replay")
        self.assertEqual(first.content, replay.content)
        self.assertEqual(ConsumptionEntry.objects.get(pk=entry["id"]).meal_category, "lunch")
        stale = self.client.patch(url, body, content_type="application/json", HTTP_IDEMPOTENCY_KEY="metadata-new")
        self.assertEqual(stale.status_code, 409)

        token = self.client.get(url + "?edit_state=1").json()["data"]["edit_token"]
        self.food.calories_per_100 = "400.00"
        self.food.save()
        recalc = {"confirm": True, "expected_version": token}
        before_records = APIIdempotencyRecord.objects.count()
        original_save = ConsumptionEntry.save

        def save_then_fail(instance, *args, **kwargs):
            original_save(instance, *args, **kwargs)
            raise DjangoValidationError("Synthetic failure after snapshot save.")

        with patch.object(ConsumptionEntry, "save", save_then_fail):
            failed = self.post(path + "recalculate/", recalc, "recalc-rollback")
        self.assertEqual(failed.status_code, 400, failed.content)
        self.assertEqual(ConsumptionEntry.objects.get(pk=entry["id"]).calories, Decimal("100.00"))
        self.assertEqual(APIIdempotencyRecord.objects.count(), before_records)
        succeeded = self.post(path + "recalculate/", recalc, "recalc-rollback")
        self.assertEqual(succeeded.status_code, 200, succeeded.content)
        self.assertEqual(ConsumptionEntry.objects.get(pk=entry["id"]).calories, Decimal("200.00"))

    def test_delete_rollback_stale_guard_and_recipe_batch_snapshots(self):
        recipe = self.post("recipes/", {"name": "Recipe"}, "delete-recipe-setup").json()["data"]
        other_recipe = self.post("recipes/", {"name": "Other"}, "delete-other-recipe").json()["data"]
        ingredient = self.post(f'recipes/{recipe["id"]}/ingredients/', {
            "food_item": self.food.pk, "quantity": "100", "unit": "g"},
            "delete-ingredient-setup").json()["data"]
        batch = self.post("batches/", {
            "name": "Batch", "recipe": recipe["id"], "cooked_at": "2026-02-01T10:00",
            "yield_quantity": "200", "yield_unit": "g",
            "ingredients": [{"food_item": self.food.pk, "quantity": "100", "unit": "g"}]},
            "delete-batch-setup").json()["data"]
        path = f'recipes/{recipe["id"]}/ingredients/{ingredient["id"]}/'
        token = self.client.get(self.base + path + "?edit_state=1").json()["data"]["edit_token"]
        self.assertEqual(self.delete(path, {"confirm": "true", "expected_version": token}, "delete-invalid").status_code, 400)
        self.assertEqual(self.delete(path, {"confirm": True}, "delete-no-version").status_code, 400)
        wrong_parent = f'recipes/{other_recipe["id"]}/ingredients/{ingredient["id"]}/'
        self.assertEqual(self.delete(wrong_parent, {"confirm": True, "expected_version": token},
                                     "delete-wrong-parent").status_code, 404)
        RecipeIngredient.objects.filter(pk=ingredient["id"]).update(quantity=Decimal("101"))
        stale = self.delete(path, {"confirm": True, "expected_version": token}, "delete-stale")
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["error"]["code"], "stale_version")
        token = self.client.get(self.base + path + "?edit_state=1").json()["data"]["edit_token"]
        body = {"confirm": True, "expected_version": token}
        original_delete = RecipeIngredient.delete
        before_records = APIIdempotencyRecord.objects.count()

        def delete_then_fail(instance, *args, **kwargs):
            original_delete(instance, *args, **kwargs)
            raise DjangoValidationError("Synthetic failure after deletion.")

        with patch.object(RecipeIngredient, "delete", delete_then_fail):
            failed = self.delete(path, body, "ingredient-delete")
        self.assertEqual(failed.status_code, 400, failed.content)
        self.assertTrue(RecipeIngredient.objects.filter(pk=ingredient["id"]).exists())
        self.assertEqual(APIIdempotencyRecord.objects.count(), before_records)
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.owner)
        csrf = browser.get("/api/v1/csrf/").json()["token"]
        first = self.delete(path, body, "ingredient-delete", client=browser, HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(self.delete(path, body, "ingredient-delete", client=browser).status_code, 403)
        replay = self.delete(path, body, "ingredient-delete", client=browser, HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(replay.content, first.content)
        other = Client(enforce_csrf_checks=True)
        other.force_login(self.other)
        other.cookies["csrftoken"] = browser.cookies["csrftoken"].value
        self.assertEqual(self.delete(path, body, "ingredient-delete", client=other, HTTP_X_CSRFTOKEN=csrf).status_code, 403)
        self.assertEqual(self.delete(path, body, "ingredient-new").status_code, 404)
        self.assertEqual(BatchIngredient.objects.get(batch_id=batch["id"]).calories, Decimal("200.00"))
        self.assertEqual(MealPrepBatch.objects.get(pk=batch["id"]).recipe_id, recipe["id"])

    def test_consumption_delete_rolls_back_after_database_deletion(self):
        entry = self.post("consumption/quick-add/", {
            "source_name": "Lunch", "consumed_at": "2026-02-01T10:00", "calories": "25"},
            "delete-rollback-setup").json()["data"]
        path = f'consumption/{entry["id"]}/'
        token = self.client.get(self.base + path + "?edit_state=1").json()["data"]["edit_token"]
        body = {"confirm": True, "expected_version": token}
        before_records = APIIdempotencyRecord.objects.count()
        original_delete = ConsumptionEntry.delete

        def delete_then_fail(instance, *args, **kwargs):
            original_delete(instance, *args, **kwargs)
            raise DjangoValidationError("Synthetic failure after deletion.")

        with patch.object(ConsumptionEntry, "delete", delete_then_fail):
            failed = self.delete(path, body, "consumption-delete-rollback")
        self.assertEqual(failed.status_code, 400, failed.content)
        self.assertTrue(ConsumptionEntry.objects.filter(pk=entry["id"]).exists())
        self.assertEqual(APIIdempotencyRecord.objects.count(), before_records)
        succeeded = self.delete(path, body, "consumption-delete-rollback")
        self.assertEqual(succeeded.status_code, 200, succeeded.content)
        self.assertFalse(ConsumptionEntry.objects.filter(pk=entry["id"]).exists())

    def test_quick_add_fenced_updates_replay_and_delete(self):
        created = self.post("consumption/quick-add/", {
            "source_name": "Lunch", "consumed_at": "2026-02-01T10:00",
            "calories": "25", "estimated_cost": "2.50", "currency": "EUR",
        }, "quick-edit-setup")
        self.assertEqual(created.status_code, 201, created.content)
        path = f'consumption/{created.json()["data"]["id"]}/'
        url = self.base + path
        token = self.client.get(url + "?edit_state=1").json()["data"]["edit_token"]
        body = {"calories": "50", "expected_version": token}
        first = self.client.patch(url, body, content_type="application/json",
                                  HTTP_IDEMPOTENCY_KEY="quick-edit-first")
        self.assertEqual(first.status_code, 200, first.content)
        stale = self.client.patch(url, {"protein": "4", "expected_version": token},
                                  content_type="application/json", HTTP_IDEMPOTENCY_KEY="quick-edit-stale")
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["error"]["code"], "stale_version")
        fresh = first.json()["data"]["edit_token"]
        later = self.client.patch(url, {"protein": "4", "expected_version": fresh},
                                  content_type="application/json", HTTP_IDEMPOTENCY_KEY="quick-edit-later")
        self.assertEqual(later.status_code, 200, later.content)
        replay = self.client.patch(url, body, content_type="application/json",
                                   HTTP_IDEMPOTENCY_KEY="quick-edit-first")
        self.assertEqual(replay.content, first.content)
        obj = ConsumptionEntry.objects.get(pk=created.json()["data"]["id"])
        self.assertEqual(obj.calories, Decimal("50.00"))
        self.assertEqual(obj.protein, Decimal("4.00"))
        conflict = self.client.patch(url, {"calories": "51", "expected_version": token},
                                     content_type="application/json", HTTP_IDEMPOTENCY_KEY="quick-edit-first")
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["error"]["code"], "idempotency_conflict")
        delete_token = self.client.get(url + "?edit_state=1").json()["data"]["edit_token"]
        ConsumptionEntry.objects.filter(pk=obj.pk).update(cost_source="Changed provenance")
        stale_delete = self.delete(path, {"confirm": True, "expected_version": delete_token},
                                   "quick-edit-stale-delete")
        self.assertEqual(stale_delete.status_code, 409)
        self.assertEqual(stale_delete.json()["error"]["code"], "stale_version")
        stale_patch = self.client.patch(url, {"fat": "1", "expected_version": delete_token},
                                        content_type="application/json", HTTP_IDEMPOTENCY_KEY="quick-provenance-stale")
        self.assertEqual(stale_patch.status_code, 409)
        delete_token = self.client.get(url + "?edit_state=1").json()["data"]["edit_token"]
        deleted = self.delete(path, {"confirm": True, "expected_version": delete_token}, "quick-edit-delete")
        self.assertEqual(deleted.status_code, 200, deleted.content)

    def test_quick_add_update_rollback_and_auth(self):
        created = self.post("consumption/quick-add/", {
            "source_name": "Lunch", "consumed_at": "2026-02-01T10:00", "calories": "25",
        }, "quick-rollback-setup")
        path = f'consumption/{created.json()["data"]["id"]}/'
        url = self.base + path
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.owner)
        csrf = browser.get("/api/v1/csrf/").json()["token"]
        token = browser.get(url + "?edit_state=1").json()["data"]["edit_token"]
        body = {"calories": "30", "expected_version": token}
        denied = browser.patch(url, body, content_type="application/json", HTTP_IDEMPOTENCY_KEY="quick-rollback")
        self.assertEqual(denied.status_code, 403)
        before_records = APIIdempotencyRecord.objects.count()
        original_save = ConsumptionEntry.save

        def save_then_fail(instance, *args, **kwargs):
            original_save(instance, *args, **kwargs)
            raise DjangoValidationError("Synthetic failure after Quick Add save.")

        with patch.object(ConsumptionEntry, "save", save_then_fail):
            failed = browser.patch(url, body, content_type="application/json",
                                   HTTP_IDEMPOTENCY_KEY="quick-rollback", HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(failed.status_code, 400, failed.content)
        self.assertEqual(ConsumptionEntry.objects.get(pk=created.json()["data"]["id"]).calories, Decimal("25.00"))
        self.assertEqual(APIIdempotencyRecord.objects.count(), before_records)
        succeeded = browser.patch(url, body, content_type="application/json",
                                  HTTP_IDEMPOTENCY_KEY="quick-rollback", HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(succeeded.status_code, 200, succeeded.content)
        denied_replay = browser.patch(url, body, content_type="application/json",
                                      HTTP_IDEMPOTENCY_KEY="quick-rollback")
        self.assertEqual(denied_replay.status_code, 403)
        replay = browser.patch(url, body, content_type="application/json",
                               HTTP_IDEMPOTENCY_KEY="quick-rollback", HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(replay.content, succeeded.content)
        other = Client(enforce_csrf_checks=True)
        other.force_login(self.other)
        other.cookies["csrftoken"] = browser.cookies["csrftoken"].value
        denied_other = other.patch(url, body, content_type="application/json",
                                   HTTP_IDEMPOTENCY_KEY="quick-rollback", HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(denied_other.status_code, 403)
